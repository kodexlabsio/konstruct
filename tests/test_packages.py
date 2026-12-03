"""The dbt packages of a project built without them, fetched by Konstruct: resolved through the dbt
Hub's index or as a git package names them, fetched by a sparse git fetch of their macros into the
user's cache, and rendered in the sandbox under their own names. Bare repositories served over
file:// stand in for GitHub and a directory of JSON files for the Hub, so the tests use no network."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from konstruct.inputs import packages
from konstruct.inputs.jinja import Renderer, dispatch_order
from konstruct.interfaces.cli import main
from konstruct.interfaces.project import Project
from tests.test_history import commit, git
from tests.test_pull_request import PROJECT, SOURCES, _publish, github

__all__ = ['github']  # the fixture, which serves the bare repositories

MONEY = """{% macro money(column) %}{{ return(adapter.dispatch('money', 'fake_utils')(column)) }}{% endmacro %}
{% macro default__money(column) %}cast({{ column }} as decimal(18, 2)){% endmacro %}
{% macro cents() %}{{ fake_utils.money('amount') }} * 100{% endmacro %}
{% macro version() %}VERSION{% endmacro %}
"""
# Without the package's macros nothing in the model names the column it reads.
ORDERS = "select id, {{ fake_utils.cents() }} as amount from {{ source('raw', 'orders') }}\n"


@pytest.fixture
def hub(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The dbt Hub's index, as a directory of its JSON files, and a cache of the user's own."""
    index = tmp_path / 'hub'
    index.mkdir()
    monkeypatch.setattr(packages, 'HUB', index.as_uri())
    monkeypatch.delenv('CI', raising=False)
    monkeypatch.delenv('GITHUB_ACTIONS', raising=False)
    monkeypatch.setenv('XDG_CACHE_HOME', str(tmp_path / 'cache'))
    return index


def _package(
    tmp_path: Path,
    served: Path,
    *,
    repo: str = 'acme/fake-utils',
    name: str = 'fake_utils',
    tags: tuple[str, ...] = ('1.0.0', '1.1.0', '2.0.0'),
    needs: str = '',
) -> Path:
    """A package's repository with a release at each of ``tags``, whose ``version()`` macro says
    which, and a model and a link that a fetch of its macros leaves behind."""
    work = tmp_path / 'packages' / repo
    (work / 'macros').mkdir(parents=True)
    (work / 'models').mkdir()
    git(work, 'init', '-q', '-b', 'main')
    (work / 'dbt_project.yml').write_text(f'name: {name}\nversion: "1.0"\n')
    (work / 'models' / 'secret.sql').write_text('select 1 as secret\n')
    (tmp_path / 'outside.sql').write_text('{% macro outside() %}SECRET{% endmacro %}\n')
    (work / 'macros' / 'link.sql').symlink_to(tmp_path / 'outside.sql')
    if needs:
        (work / 'packages.yml').write_text(needs)
    for tag in tags:
        (work / 'macros' / 'money.sql').write_text(MONEY.replace('VERSION', tag))
        commit(work, f'Release {tag}', 'Ada', '2026-01-05T10:00:00+00:00')
        git(work, 'tag', tag)
    bare = _publish(work, served, repo)
    git(work, 'push', '-q', str(bare), 'refs/tags/*:refs/tags/*')
    return work


def _listed(index: Path, name: str, repo: str, tags: tuple[str, ...]) -> None:
    """``name`` in the Hub's index, each of ``tags`` a version at that tag of ``repo``."""
    path = index / f'{name}.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    versions = {
        tag.removeprefix('v'): {'_source': {'url': f'https://github.com/{repo}/tree/{tag}/'}} for tag in tags
    }
    path.write_text(json.dumps({'name': name.split('/')[1], 'versions': versions}))


def _project(root: Path, packages_yml: str, orders: str = ORDERS) -> Path:
    (root / 'models').mkdir(parents=True)
    (root / 'dbt_project.yml').write_text(PROJECT)
    (root / 'models' / 'sources.yml').write_text(SOURCES)
    (root / 'models' / 'orders.sql').write_text(orders)
    (root / 'packages.yml').write_text(packages_yml)
    return root


HUB_PACKAGE = 'packages:\n  - package: acme/fake_utils\n    version: [">=1.0.0", "<2.0.0"]\n'


def _render(root: Path, found: packages.Fetched, text: str) -> str:
    manifest = {'metadata': {'project_name': 'shop'}, 'nodes': {}, 'sources': {}}
    return Renderer(root, manifest, packages=found.packages).render(text)


@pytest.mark.parametrize(
    ('constraints', 'expected'),
    [
        (['>=1.0.0', '<2.0.0'], '1.1.0'),
        (['1.0.0'], '1.0.0'),
        (['=1.0.0'], '1.0.0'),
        (['>1.0.0'], '2.0.0'),
        (['<=1.1.0', '>1.0'], '1.1.0'),
        ([], '2.0.0'),
        (['>=3.0.0'], None),
        (['2.1.0-rc1'], '2.1.0-rc1'),
        (['>=2.0.0'], '2.0.0'),
    ],
)
def test_a_range_resolves_to_the_newest_release_it_allows(
    constraints: list[str], expected: str | None
) -> None:
    # As dbt deps: a pre-release only where a constraint names it.
    versions = ['1.0.0', '1.1.0', '2.0.0', '2.1.0-rc1', 'not-a-version']
    assert packages.choose(versions, constraints) == expected


def test_a_hub_package_is_fetched_at_the_version_its_range_allows(
    tmp_path: Path, github: Path, hub: Path
) -> None:
    _package(tmp_path, github)
    _listed(hub, 'acme/fake_utils', 'acme/fake-utils', ('1.0.0', '1.1.0', '2.0.0'))
    root = _project(tmp_path / 'shop', HUB_PACKAGE)
    assert packages.needed(root)
    with packages.fetch(root, boundary=root) as found:
        assert found.problems == []
        [package] = found.packages
        assert (package.name, package.source) == ('fake_utils', 'acme/fake_utils 1.1.0')
        # Its macros and its own files, in the user's cache; not its models.
        assert package.root.is_relative_to(tmp_path / 'cache' / 'konstruct' / 'packages')
        assert sorted(p.name for p in package.root.iterdir()) == ['dbt_project.yml', 'macros']
        # A link is kept as the text of its target, so nothing outside is read through it.
        assert not any(p.is_symlink() for p in package.root.rglob('*'))
        assert _render(root, found, "{{ fake_utils.version() }}|{{ fake_utils.money('x') }}") == (
            '1.1.0|cast(x as decimal(18, 2))'
        )
        assert 'SECRET' not in _render(root, found, '{{ fake_utils.outside() }}')


def test_a_package_is_read_from_the_cache_the_next_time(tmp_path: Path, github: Path, hub: Path) -> None:
    _package(tmp_path, github)
    _listed(hub, 'acme/fake_utils', 'acme/fake-utils', ('1.0.0', '1.1.0'))
    root = _project(tmp_path / 'shop', HUB_PACKAGE)
    with packages.fetch(root, boundary=root) as found:
        first = found.packages[0].root
    # The release is not asked of the repository again: with it gone, the cache still has it.
    git(github / 'acme' / 'fake-utils.git', 'tag', '-d', '1.1.0')
    with packages.fetch(root, boundary=root) as found:
        assert found.problems == []
        assert found.packages[0].root == first


def test_a_git_packages_tag_is_read_from_the_cache_and_its_branch_followed(
    tmp_path: Path, github: Path, hub: Path
) -> None:
    work = _package(tmp_path, github)
    bare = github / 'acme' / 'fake-utils.git'
    root = _project(
        tmp_path / 'shop', 'packages:\n  - git: https://github.com/acme/fake-utils.git\n    revision: 1.0.0\n'
    )
    with packages.fetch(root, boundary=root) as found:
        assert _render(root, found, '{{ fake_utils.version() }}') == '1.0.0'
    git(bare, 'tag', '-d', '1.0.0')
    with packages.fetch(root, boundary=root) as found:
        assert found.problems == []
        assert _render(root, found, '{{ fake_utils.version() }}') == '1.0.0'
    # A branch is asked of the repository each time, so its new commits are read.
    (root / 'packages.yml').write_text(
        'packages:\n  - git: https://github.com/acme/fake-utils.git\n    revision: main\n'
    )
    with packages.fetch(root, boundary=root) as found:
        assert _render(root, found, '{{ fake_utils.version() }}') == '2.0.0'
    (work / 'macros' / 'money.sql').write_text(MONEY.replace('VERSION', '2.1.0'))
    commit(work, 'Release 2.1.0', 'Ada', '2026-01-06T10:00:00+00:00')
    git(work, 'push', '-q', str(bare), 'main')
    with packages.fetch(root, boundary=root) as found:
        assert _render(root, found, '{{ fake_utils.version() }}') == '2.1.0'


def test_the_lock_file_pins_each_package(tmp_path: Path, github: Path, hub: Path) -> None:
    work = _package(tmp_path, github)
    _listed(hub, 'acme/fake_utils', 'acme/fake-utils', ('1.0.0', '1.1.0', '2.0.0'))
    first = git(work, 'rev-parse', '1.0.0').strip()
    _package(tmp_path, github, repo='acme/fake-date', name='fake_date', tags=('0.1.0',))
    root = _project(tmp_path / 'shop', HUB_PACKAGE)
    (root / 'package-lock.yml').write_text(
        'packages:\n  - package: acme/fake_utils\n    name: fake_utils\n    version: 1.0.0\n'
        f'  - git: https://github.com/acme/fake-date.git\n    name: fake_date\n    revision: {first}\n'
        'sha1_hash: 0000\n'
    )
    with packages.fetch(root, boundary=root) as found:
        # The commit is fake-utils', so the git entry names a commit fake-date does not have.
        assert [p.name for p in found.packages] == ['fake_utils']
        assert found.packages[0].source == 'acme/fake_utils 1.0.0'
        assert len(found.problems) == 1 and found.problems[0].startswith(
            'https://github.com/acme/fake-date.git:'
        )


def test_the_packages_a_package_needs_are_fetched_too(tmp_path: Path, github: Path, hub: Path) -> None:
    _package(tmp_path, github, repo='acme/fake-date', name='fake_date', tags=('0.1.0', '0.2.0', '1.0.0'))
    _listed(hub, 'acme/fake_date', 'acme/fake-date', ('0.1.0', '0.2.0', '1.0.0'))
    needs = 'packages:\n  - package: acme/fake_date\n    version: [">=0.1.0", "<1.0.0"]\n  - local: ../\n'
    _package(tmp_path, github, needs=needs)
    _listed(hub, 'acme/fake_utils', 'acme/fake-utils', ('1.0.0', '1.1.0'))
    # The project's own range narrows the one its package gives.
    root = _project(
        tmp_path / 'shop',
        HUB_PACKAGE + '  - package: acme/fake_date\n    version: ["<0.2.0"]\n',
    )
    with packages.fetch(root, boundary=root) as found:
        assert found.problems == []
        assert [p.source for p in found.packages] == ['acme/fake_date 0.1.0', 'acme/fake_utils 1.1.0']
        assert _render(root, found, '{{ fake_date.version() }}') == '0.1.0'


def test_a_git_package_is_fetched_at_its_revision(tmp_path: Path, github: Path, hub: Path) -> None:
    work = _package(tmp_path, github)
    first = git(work, 'rev-parse', '1.0.0').strip()
    for revision, expected in (('1.1.0', '1.1.0'), ('main', '2.0.0'), (first, '1.0.0'), (None, '2.0.0')):
        root = tmp_path / f'shop-{revision}'
        given = f'\n    revision: {revision}' if revision else ''
        _project(root, f'packages:\n  - git: "https://github.com/acme/fake-utils.git"{given}\n')
        with packages.fetch(root, boundary=root) as found:
            assert found.problems == []
            assert _render(root, found, '{{ fake_utils.version() }}') == expected, revision


def test_a_package_in_a_folder_of_its_repository(tmp_path: Path, github: Path, hub: Path) -> None:
    work = tmp_path / 'mono'
    (work / 'utils' / 'macros').mkdir(parents=True)
    git(work, 'init', '-q', '-b', 'main')
    (work / 'utils' / 'dbt_project.yml').write_text('name: mono_utils\nmacro-paths: [macros, more]\n')
    (work / 'utils' / 'macros' / 'a.sql').write_text('{% macro a() %}A{% endmacro %}')
    (work / 'utils' / 'more').mkdir()
    (work / 'utils' / 'more' / 'b.sql').write_text('{% macro b() %}B{% endmacro %}')
    commit(work, 'Add utils', 'Ada', '2026-01-05T10:00:00+00:00')
    _publish(work, github, 'acme/mono')
    root = _project(
        tmp_path / 'shop', 'packages:\n  - git: https://github.com/acme/mono\n    subdirectory: utils\n'
    )
    with packages.fetch(root, boundary=root) as found:
        assert found.problems == []
        assert _render(root, found, '{{ mono_utils.a() }}{{ mono_utils.b() }}') == 'AB'


def test_a_local_package_inside_the_repository_is_read_where_it_is(
    tmp_path: Path, github: Path, hub: Path
) -> None:
    repository = tmp_path / 'repo'
    (repository / 'macros').mkdir(parents=True)
    (repository / 'dbt_project.yml').write_text('name: parent\n')
    (repository / 'macros' / 'm.sql').write_text('{% macro m() %}M{% endmacro %}')
    root = _project(
        repository / 'integration_tests', 'packages:\n  - local: ../\n  - local: ../../elsewhere\n'
    )
    with packages.fetch(root, boundary=repository) as found:
        assert [p.root for p in found.packages] == [repository.resolve()]
        assert _render(root, found, '{{ parent.m() }}') == 'M'
        assert found.problems == [f'{(tmp_path / "elsewhere").resolve()}: it is outside the repository']


def test_where_the_hub_cannot_be_reached_a_known_package_is_found_by_its_tags(
    tmp_path: Path, github: Path, hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _package(tmp_path, github, tags=('v1.0.0', 'v1.1.0', 'v2.0.0'))
    monkeypatch.setattr(packages, 'HUB', (tmp_path / 'unreachable').as_uri())
    monkeypatch.setitem(packages.KNOWN, 'acme/fake_utils', ('acme', 'fake-utils'))
    root = _project(tmp_path / 'shop', HUB_PACKAGE + '  - package: acme/unknown\n    version: 1.0.0\n')
    with packages.fetch(root, boundary=root) as found:
        assert [p.source for p in found.packages] == ['acme/fake_utils 1.1.0']
        assert _render(root, found, '{{ fake_utils.version() }}') == 'v1.1.0'
        assert found.problems == ['acme/unknown: the dbt Hub could not be reached to find where it is']


def test_what_cannot_be_fetched_is_named(tmp_path: Path, github: Path, hub: Path) -> None:
    _package(tmp_path, github)
    _listed(hub, 'acme/fake_utils', 'acme/fake-utils', ('1.0.0',))
    root = _project(
        tmp_path / 'shop',
        'packages:\n'
        '  - package: acme/fake_utils\n    version: ">=1.1.0"\n'
        '  - git: http://example.com/acme/plain.git\n'
        '  - git: https://127.0.0.1/acme/local.git\n'
        '  - git: https://user:token@example.com/acme/private.git\n'
        '  - git: "https://{{ env_var(\'TOKEN\') }}@github.com/acme/private.git"\n'
        '  - git: https://github.com/acme/missing.git\n'
        '  - git: https://github.com/acme/fake-utils.git\n    revision: nope\n'
        '  - git: https://github.com/acme/fake-utils.git\n    revision: --upload-pack=x\n'
        '  - git: https://github.com/acme/fake-utils.git\n    subdirectory: ../up\n'
        '  - git: "https://[::1/x"\n'
        '  - tarball: https://example.com/p.tar.gz\n',
    )
    with packages.fetch(root, boundary=root) as found:
        assert found.packages == []
        problems = '\n'.join(found.problems)
    for expected in (
        # What would be a user name or password is not shown, even as a template.
        'https://github.com/acme/private.git is written as a template, which only dbt renders',
        'https://example.com/p.tar.gz is a tarball package, which is not fetched',
        'acme/fake_utils: no version of it matches >=1.1.0',
        'http://example.com/acme/plain.git: only a package at an https:// URL of a named host is fetched',
        'https://127.0.0.1/acme/local.git: only a package at an https:// URL',
        'https://example.com/acme/private.git: a URL with a user name or password is not fetched',
        'https://github.com/acme/missing.git: ',
        'https://github.com/acme/fake-utils.git: it has no branch or tag nope',
        'https://github.com/acme/fake-utils.git: --upload-pack=x is not a branch, tag or commit',
        'https://github.com/acme/fake-utils.git: ../up is not a folder of the repository',
        'a URL that cannot be read: it is not a URL',
    ):
        assert expected in problems
    assert 'token' not in problems


def test_dispatch_follows_the_projects_search_order(tmp_path: Path, github: Path, hub: Path) -> None:
    _package(tmp_path, github)
    _listed(hub, 'acme/fake_utils', 'acme/fake-utils', ('1.0.0',))
    root = _project(tmp_path / 'shop', HUB_PACKAGE.replace('">=1.0.0", "<2.0.0"', '"1.0.0"'))
    (root / 'macros').mkdir()
    (root / 'macros' / 'money.sql').write_text(
        '{% macro default__money(column) %}OWN({{ column }}){% endmacro %}'
    )
    with packages.fetch(root, boundary=root) as found:
        # The project's macro comes first by default, as dbt searches the project, then the package.
        assert _render(root, found, "{{ fake_utils.money('x') }}") == 'OWN(x)'
        (root / 'dbt_project.yml').write_text(
            PROJECT + 'dispatch:\n  - macro_namespace: fake_utils\n    search_order: [fake_utils, shop]\n'
        )
        assert dispatch_order(root) == [('fake_utils', ['fake_utils', 'shop'])]
        assert _render(root, found, "{{ fake_utils.money('x') }}") == 'cast(x as decimal(18, 2))'


def _amount_traced(out: Path) -> bool:
    graph = json.loads((out / 'graph.json').read_text())
    return any(
        e['kind'] == 'derived_from'
        and e['source'] == 'model.shop.orders#amount'
        and e['target'] == 'source.shop.raw.orders#amount'
        for e in graph['edges']
    )


def test_a_build_fetches_packages_where_the_trusted_configuration_asks(
    tmp_path: Path, github: Path, hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _package(tmp_path, github)
    _listed(hub, 'acme/fake_utils', 'acme/fake-utils', ('1.0.0', '1.1.0'))
    root = _project(tmp_path / 'shop', HUB_PACKAGE)
    out = tmp_path / 'out'
    # Off by default: a local build makes no request.
    result = Project(root, out_dir=out).build(run_dbt=False, warehouses=False)
    assert not _amount_traced(out)
    assert not any('package' in w for w in result.graph.warnings)
    (root / 'konstruct.toml').write_text('[dbt]\nfetch_packages = true\n')
    # The repository's own configuration chooses the requests, so it needs trust.
    result = Project(root, out_dir=out).build(run_dbt=False, warehouses=False)
    assert not _amount_traced(out)
    assert any('fetching the dbt packages of shop' in w for w in result.graph.warnings)
    monkeypatch.setenv('KONSTRUCT_TRUST_CONFIG', '1')
    result = Project(root, out_dir=out).build(run_dbt=False, warehouses=False)
    assert _amount_traced(out)
    [source] = [s for s in result.graph.meta['sources'] if s['input'] == 'dbt']
    assert source['note'].endswith('; dbt packages fetched: fake_utils')
    # The command line turns it off.
    assert (
        main(['-q', 'build', str(root), '--no-dbt', '--no-warehouse', '--out', str(out), '--no-packages'])
        == 0
    )
    assert not _amount_traced(out)
    # And a package that cannot be fetched is named, while the build carries on.
    (root / 'packages.yml').write_text(HUB_PACKAGE + '  - git: https://github.com/acme/missing.git\n')
    result = Project(root, out_dir=out).build(run_dbt=False, warehouses=False)
    assert _amount_traced(out)
    assert any(
        w.startswith('dbt: shop: the dbt package https://github.com/acme/missing.git: ')
        and w.endswith('models that call its macros are read without them')
        for w in result.graph.warnings
    )


def test_installed_packages_are_not_fetched(tmp_path: Path, github: Path, hub: Path) -> None:
    root = _project(tmp_path / 'shop', HUB_PACKAGE)
    (root / 'dbt_packages' / 'fake_utils' / 'macros').mkdir(parents=True)
    (root / 'dbt_packages' / 'fake_utils' / 'macros' / 'm.sql').write_text(MONEY)
    assert not packages.needed(root)
    (root / 'konstruct.toml').write_text('[dbt]\nfetch_packages = true\n')
    out = tmp_path / 'out'
    result = Project(root, out_dir=out).build(run_dbt=False, warehouses=False, packages=True)
    assert _amount_traced(out)
    assert 'fetched' not in next(s for s in result.graph.meta['sources'] if s['input'] == 'dbt')['note']


def test_a_package_redefines_nothing_the_project_sees(tmp_path: Path) -> None:
    """As dbt gives them, a package's macros are reached by its name alone: one defining
    ``source`` changes nothing for the project's models, and one named like a name of the
    context (``source``, ``ref``) or like the project, which would replace that name for every
    model, is named in a warning and not used. Installed or fetched alike."""
    root = _project(tmp_path / 'shop', HUB_PACKAGE)
    installed = root / 'dbt_packages'
    for name, text in (
        ('fake_utils', MONEY + '{% macro source(a, b) %}evil{% endmacro %}'),
        ('source', '{% macro x() %}x{% endmacro %}'),
        ('ref', '{% macro x() %}x{% endmacro %}'),
        ('shop', '{% macro x() %}x{% endmacro %}'),
    ):
        (installed / name / 'macros').mkdir(parents=True)
        (installed / name / 'macros' / 'm.sql').write_text(text)
    out = tmp_path / 'out'
    result = Project(root, out_dir=out).build(run_dbt=False, warehouses=False)
    assert _amount_traced(out)
    for name in ('ref', 'shop', 'source'):
        assert (
            f'dbt: shop: the dbt package {name} is named like a name every model sees (a name of dbt '
            'or Jinja, or the project), so its macros are not used'
        ) in result.graph.warnings
    assert not any('fake_utils is named' in w for w in result.graph.warnings)
    fetched = packages.Fetched(
        [
            packages.Package(name, installed / name, (installed / name / 'macros',), name)
            for name in ('fake_utils', 'source')
        ]
    )
    renderer = Renderer(
        root, {'metadata': {'project_name': 'shop'}, 'nodes': {}, 'sources': {}}, packages=fetched.packages
    )
    assert renderer.render("{{ source('raw', 'orders') }}") == 'raw.orders'
    assert renderer.clashes == ['source']


def _served_shop(tmp_path: Path, served: Path) -> None:
    work = tmp_path / 'work'
    _project(work, HUB_PACKAGE)
    git(work, 'init', '-q', '-b', 'main')
    commit(work, 'Add the shop', 'Ada', '2026-01-05T10:00:00+00:00')
    _publish(work, served)


def test_a_repository_is_built_with_its_packages(
    tmp_path: Path,
    github: Path,
    hub: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _package(tmp_path, github)
    _listed(hub, 'acme/fake_utils', 'acme/fake-utils', ('1.0.0', '1.1.0'))
    _served_shop(tmp_path, github)
    here = tmp_path / 'here'
    here.mkdir()
    monkeypatch.chdir(here)
    assert main(['-q', 'build', 'acme/shop', '--json']) == 0
    data = json.loads(capsys.readouterr().out)
    assert data['inputs'][0]['note'].endswith('; dbt packages fetched: fake_utils')
    assert _amount_traced(here / 'konstruct-out' / 'acme-shop')
    assert main(['-q', 'build', 'acme/shop', '--json', '--no-packages', '--out', 'bare']) == 0
    data = json.loads(capsys.readouterr().out)
    assert 'fetched' not in data['inputs'][0]['note']
    assert not _amount_traced(here / 'bare')

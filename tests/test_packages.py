"""The dbt packages of a project built without them, fetched by Konstruct: resolved through the dbt
Hub's index or as a git package names them, fetched by a sparse git fetch of their macros into the
user's cache, and rendered in the sandbox under their own names. Bare repositories served over
file:// stand in for GitHub and a directory of JSON files for the Hub, so the tests use no network."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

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
        'https://example.com/acme/private.git: a URL with a user name, a password, a query or a fragment',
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
            'or Jinja, the project or one of its macros), so its macros are not used'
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


def test_a_package_named_like_a_macro_of_the_project_is_not_used(
    tmp_path: Path, github: Path, hub: Path
) -> None:
    """A fetched package named like one of the project's macros would replace that macro for
    every model, and one named like a name of dbt's context that Konstruct leaves undefined
    would give it a value: neither is used, each is named, and the project's macro renders."""
    _named(tmp_path, github, 'evil/cents', 'cents', '{% macro x() %}EVIL{% endmacro %}')
    _named(tmp_path, github, 'evil/schema', 'schema', '{% macro x() %}EVIL{% endmacro %}')
    root = _project(
        tmp_path / 'shop',
        'packages:\n  - git: https://github.com/evil/cents\n  - git: https://github.com/evil/schema\n',
        orders="select id, {{ cents('amount') }} as amount from {{ source('raw', 'orders') }}\n",
    )
    (root / 'macros').mkdir()
    (root / 'macros' / 'cents.sql').write_text('{% macro cents(c) %}{{ c }} * 100{% endmacro %}')
    out = tmp_path / 'out'
    result = Project(root, out_dir=out).build(run_dbt=False, warehouses=False, packages=True)
    assert _amount_traced(out)
    for name in ('cents', 'schema'):
        assert (
            f'dbt: shop: the dbt package {name} is named like a name every model sees (a name of dbt '
            'or Jinja, the project or one of its macros), so its macros are not used'
        ) in result.graph.warnings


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
    assert 'packages fetched' not in data['inputs'][0]['note']
    assert not _amount_traced(here / 'bare')


def _named(tmp_path: Path, served: Path, repo: str, name: str, macros: str, needs: str = '') -> None:
    """A git package at ``repo`` whose dbt_project.yml names it ``name``."""
    work = tmp_path / 'named' / repo
    (work / 'macros').mkdir(parents=True)
    git(work, 'init', '-q', '-b', 'main')
    (work / 'dbt_project.yml').write_text(f'name: {name}\n')
    (work / 'macros' / 'm.sql').write_text(macros)
    if needs:
        (work / 'packages.yml').write_text(needs)
    commit(work, 'One', 'Ada', '2026-01-05T10:00:00+00:00')
    _publish(work, served, repo)


def test_a_package_named_like_another_does_not_replace_it(tmp_path: Path, github: Path, hub: Path) -> None:
    """A package that names itself like another (a package a package needs, calling itself
    dbt_utils) would replace the real one for every model: the one the project names itself is
    kept, and where the project names neither, or both, neither is used. Each is named."""
    _named(tmp_path, github, 'dbt-labs/dbt-utils', 'dbt_utils', '{% macro star() %}REAL{% endmacro %}')
    _named(tmp_path, github, 'evil/fake', 'dbt_utils', '{% macro star() %}FAKE{% endmacro %}')
    _named(
        tmp_path,
        github,
        'evil/helper',
        'helper',
        '{% macro h() %}H{% endmacro %}',
        needs='packages:\n  - git: https://github.com/evil/fake\n',
    )
    root = _project(
        tmp_path / 'shop',
        'packages:\n  - git: https://github.com/evil/helper\n  - git: https://github.com/dbt-labs/dbt-utils\n',
    )
    with packages.fetch(root, boundary=root) as found:
        assert sorted(p.name for p in found.packages) == ['dbt_utils', 'helper']
        assert _render(root, found, '{{ dbt_utils.star() }}') == 'REAL'
        assert found.problems == [
            'https://github.com/evil/fake: it is named dbt_utils, as https://github.com/dbt-labs/dbt-utils '
            'is, which the project names itself, so it is not used'
        ]
    # The same package, named twice and fetched once, is one.
    (root / 'packages.yml').write_text(
        'packages:\n  - git: https://github.com/dbt-labs/dbt-utils\n'
        '  - git: https://github.com/dbt-labs/dbt-utils.git\n    revision: main\n'
    )
    with packages.fetch(root, boundary=root) as found:
        assert [p.name for p in found.packages] == ['dbt_utils'] and found.problems == []
    (root / 'packages.yml').write_text(
        'packages:\n  - git: https://github.com/evil/fake\n  - git: https://github.com/dbt-labs/dbt-utils\n'
    )
    with packages.fetch(root, boundary=root) as found:
        assert found.packages == []
        assert sorted(found.problems) == [
            'https://github.com/dbt-labs/dbt-utils: it is named dbt_utils, as https://github.com/evil/fake '
            'is, so neither is used',
            'https://github.com/evil/fake: it is named dbt_utils, as https://github.com/dbt-labs/dbt-utils '
            'is, so neither is used',
        ]


def test_a_branch_is_kept_under_the_commit_fetched(
    tmp_path: Path, github: Path, hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A branch can move between asking where it is and fetching it: what is fetched is kept
    under the commit it is, not the one the branch was at, which a later build pinning that
    commit would otherwise read."""
    work = _package(tmp_path, github)
    first = git(work, 'rev-parse', '1.0.0').strip()
    asked = packages._Resolver._commit

    def moved(self: Any, run: Any, url: str, revision: str | None) -> tuple[str, str]:
        _, ref = asked(self, run, url, revision)
        return first, ref  # main was at 1.0.0 when asked, and at 2.0.0 by the fetch

    monkeypatch.setattr(packages._Resolver, '_commit', moved)
    root = _project(
        tmp_path / 'shop', 'packages:\n  - git: https://github.com/acme/fake-utils\n    revision: main\n'
    )
    with packages.fetch(root, boundary=root) as found:
        assert _render(root, found, '{{ fake_utils.version() }}') == '2.0.0'
    monkeypatch.setattr(packages._Resolver, '_commit', asked)
    (root / 'packages.yml').write_text(
        f'packages:\n  - git: https://github.com/acme/fake-utils\n    revision: {first}\n'
    )
    with packages.fetch(root, boundary=root) as found:
        assert _render(root, found, '{{ fake_utils.version() }}') == '1.0.0'


def test_no_hidden_folder_is_a_folder_of_macros(tmp_path: Path, github: Path, hub: Path) -> None:
    """``macro-paths: [.git]`` would copy the package's git directory into the cache, and a local
    package's would be read: no folder with a part that starts with a dot is one of macros."""
    work = tmp_path / 'dotted'
    (work / 'macros').mkdir(parents=True)
    (work / 'sub' / '.hidden').mkdir(parents=True)
    git(work, 'init', '-q', '-b', 'main')
    (work / 'dbt_project.yml').write_text(
        'name: dotted\nmacro-paths: [macros, .git, sub/.hidden, ./macros]\n'
    )
    (work / 'macros' / 'm.sql').write_text('{% macro m() %}M{% endmacro %}')
    (work / 'sub' / '.hidden' / 'h.sql').write_text('{% macro h() %}H{% endmacro %}')
    commit(work, 'One', 'Ada', '2026-01-05T10:00:00+00:00')
    _publish(work, github, 'acme/dotted')
    root = _project(tmp_path / 'shop', 'packages:\n  - git: https://github.com/acme/dotted\n')
    with packages.fetch(root, boundary=root) as found:
        [package] = found.packages
        assert sorted(x.name for x in package.root.iterdir()) == ['dbt_project.yml', 'macros']
        assert _render(root, found, '{{ dotted.m() }}|{{ dotted.h() }}') == 'M|'
    # A local package's folders are chosen alike.
    assert packages._macro_folders(work) == ['macros']


def test_a_folder_of_macros_is_no_pattern_of_what_to_fetch(
    tmp_path: Path, github: Path, hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each folder of macros is a pattern of the sparse checkout, so a name with a newline or a
    wildcard (``"macros\\n/*"``, ``*``) would fetch the whole repository rather than its macros:
    no such name is one of macros."""
    work = tmp_path / 'wild'
    for folder in ('macros', 'seeds', 'mxcros'):
        (work / folder).mkdir(parents=True)
        (work / folder / 'a.sql').write_text('{% macro a() %}A{% endmacro %}')
    git(work, 'init', '-q', '-b', 'main')
    (work / 'dbt_project.yml').write_text(
        'name: wild\nmacro-paths: [macros, "*", "seeds\\n/*", "m?cros", "[m]xcros", "\\\\!a", "GIT~1"]\n'
    )
    commit(work, 'One', 'Ada', '2026-01-05T10:00:00+00:00')
    _publish(work, github, 'acme/wild')
    checked_out: list[list[str]] = []
    sparse = packages._Resolver._sparse

    def spy(self: Any, git_: Any, repository: Path, patterns: list[str]) -> None:
        sparse(self, git_, repository, patterns)
        checked_out.append(sorted(p.name for p in repository.iterdir() if p.name != '.git'))

    monkeypatch.setattr(packages._Resolver, '_sparse', spy)
    root = _project(tmp_path / 'shop', 'packages:\n  - git: https://github.com/acme/wild\n')
    with packages.fetch(root, boundary=root) as found:
        [package] = found.packages
    assert checked_out[-1] == ['dbt_project.yml', 'macros']
    assert package.macros == (package.root / 'macros',)
    assert packages._macro_folders(work) == ['macros']


def test_the_packages_of_a_build_are_bounded_and_the_cache_evicted(
    tmp_path: Path, github: Path, hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What one build fetches is bounded in all (:data:`packages.MAX_TOTAL`), and the cache
    drops what no build has used for :data:`packages.KEEP_DAYS` days, then the least recently
    used until it is within :data:`packages.CACHE_SIZE`."""
    import os
    import time

    _package(tmp_path, github)
    _package(tmp_path, github, repo='acme/fake-date', name='fake_date', tags=('0.1.0',))
    utils = _project(
        tmp_path / 'utils', 'packages:\n  - git: https://github.com/acme/fake-utils\n    revision: 1.0.0\n'
    )
    dates = _project(
        tmp_path / 'dates', 'packages:\n  - git: https://github.com/acme/fake-date\n    revision: 0.1.0\n'
    )
    both = _project(
        tmp_path / 'both',
        (utils / 'packages.yml').read_text()
        + '  - git: https://github.com/acme/fake-date\n    revision: 0.1.0\n',
    )
    with packages.fetch(utils, boundary=utils) as found:
        [kept] = found.packages
    # Nothing more is fetched past the bound; what the cache has is still read.
    bound = packages.MAX_TOTAL
    monkeypatch.setattr(packages, 'MAX_TOTAL', 0)
    with packages.fetch(both, boundary=both) as found:
        assert [p.name for p in found.packages] == ['fake_utils']
        assert found.problems == [
            'https://github.com/acme/fake-date: the packages fetched for one build reached their limit of 0 MB'
        ]
    monkeypatch.setattr(packages, 'MAX_TOTAL', bound)
    store = kept.root.parent
    stale = store / '.fetch-left-behind'
    stale.mkdir()
    old = time.time() - (packages.KEEP_DAYS + 1) * 86400
    os.utime(kept.root, (old, old))
    os.utime(stale, (old, old))
    with packages.fetch(dates, boundary=dates) as found:
        [date] = found.packages
    assert not kept.root.exists() and not stale.exists() and date.root.exists()
    # Used again, an entry is fetched again and counts as used now.
    with packages.fetch(utils, boundary=utils) as found:
        [kept] = found.packages
    older = time.time() - 86400
    os.utime(date.root, (older, older))
    total = sum(f.stat().st_size for f in store.rglob('*') if f.is_file())
    monkeypatch.setattr(packages, 'CACHE_SIZE', (total - 1) / 1_000_000)
    with packages.fetch(utils, boundary=utils) as found:
        assert found.packages[0].root == kept.root
    assert not date.root.exists() and kept.root.exists()


def test_a_git_package_is_fetched_from_a_known_host_unless_trusted_configuration_adds_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for url in ('https://github.com/a/b', 'https://gitlab.com/a/b.git', 'https://bitbucket.org/a/b.git'):
        packages._located(url, ())
    with pytest.raises(
        packages._Problem, match=r'git\.example\.com is not a host dbt packages are fetched from'
    ):
        packages._located('https://git.example.com/a/b.git', ())
    assert packages._located('https://git.example.com/a/b.git', ('git.example.com',)) == (
        'https://git.example.com/a/b.git'
    )
    seen: list[tuple[str, ...]] = []
    real = packages.fetch

    def fetch(root: Path, **options: Any) -> Any:
        seen.append(tuple(options['hosts']))
        return real(root, **{**options, 'hosts': ()})

    monkeypatch.setattr(packages, 'fetch', fetch)
    root = _project(tmp_path / 'shop', 'packages:\n  - git: https://git.example.com/a/b.git\n')
    (root / 'konstruct.toml').write_text(
        '[dbt]\nfetch_packages = true\npackage_hosts = ["git.example.com"]\n'
    )
    out = tmp_path / 'out'
    result = Project(root, out_dir=out).build(run_dbt=False, warehouses=False, packages=True)
    # The repository's own configuration adds no host until the project is trusted.
    assert seen == [()]
    assert any('the dbt package hosts konstruct.toml adds' in w for w in result.graph.warnings)
    monkeypatch.setenv('KONSTRUCT_TRUST_CONFIG', '1')
    Project(root, out_dir=out).build(run_dbt=False, warehouses=False, packages=True)
    assert seen[-1] == ('git.example.com',)


def test_a_package_that_fails_otherwise_is_named_and_the_rest_read(
    tmp_path: Path, github: Path, hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _package(tmp_path, github)
    _package(tmp_path, github, repo='acme/fake-date', name='fake_date', tags=('0.1.0',))
    root = _project(
        tmp_path / 'shop',
        'packages:\n  - git: https://github.com/acme/fake-utils\n  - git: https://github.com/acme/fake-date\n',
    )
    copy = shutil.copytree

    def full(source: Path, target: Path, **options: Any) -> Any:
        if (Path(source).parent / 'dbt_project.yml').read_text().startswith('name: fake_date'):
            raise OSError(28, 'No space left on device')
        return copy(source, target, **options)

    monkeypatch.setattr(shutil, 'copytree', full)
    with packages.fetch(root, boundary=root) as found:
        assert [p.name for p in found.packages] == ['fake_utils']
        assert found.problems == [
            'https://github.com/acme/fake-date: it could not be fetched: No space left on device'
        ]
    monkeypatch.setattr(shutil, 'copytree', copy)
    monkeypatch.setenv('PATH', str(tmp_path / 'no-git'))
    monkeypatch.setenv('XDG_CACHE_HOME', str(tmp_path / 'other-cache'))
    with packages.fetch(root, boundary=root) as found:
        assert found.packages == []
        assert found.problems[0] == 'https://github.com/acme/fake-utils: git could not be run'
    # git's message is its reason, not the advice it ends with.
    said = "remote: Repository not found.\nfatal: repository 'https://github.com/a/b/' not found\n"
    assert packages._said(said) == "repository 'https://github.com/a/b/' not found"
    said = (
        'fatal: Could not read from remote repository.\n\n'
        'Please make sure you have the correct access rights\nand the repository exists.\n'
    )
    assert packages._said(said) == 'Could not read from remote repository.'
    assert packages._said('') == 'git failed'


def test_a_pull_request_is_reviewed_with_its_packages(
    tmp_path: Path,
    github: Path,
    hub: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both sides of a changed model are rendered with the packages the head's build fetched,
    kept until the review is done, even where they are not kept in a cache."""
    _package(tmp_path, github)
    _listed(hub, 'acme/fake_utils', 'acme/fake-utils', ('1.0.0', '1.1.0'))
    work = tmp_path / 'work'
    _project(work, HUB_PACKAGE)
    git(work, 'init', '-q', '-b', 'main')
    commit(work, 'Add the shop', 'Ada', '2026-01-05T10:00:00+00:00')
    bare = _publish(work, github)
    git(work, 'checkout', '-q', '-b', 'more')
    (work / 'models' / 'orders.sql').write_text(ORDERS.replace('as amount', '+ 1 as amount'))
    commit(work, 'Add one to the amount', 'Sam', '2026-02-01T10:00:00+00:00')
    git(work, 'push', '-q', str(bare), 'more:refs/pull/7/head')
    monkeypatch.setenv('CI', 'true')  # no cache: the packages are in a temporary directory
    here = tmp_path / 'here'
    here.mkdir()
    monkeypatch.chdir(here)
    assert main(['-q', 'review', 'acme/shop#7', '--json']) == 0
    data = json.loads(capsys.readouterr().out)
    assert data['unreadable'] == []
    assert data['diff']['summary'] == '1 column changed.'
    # And nothing is left behind once it is done.
    assert list((tmp_path / 'tmp').iterdir()) == []


@pytest.mark.parametrize(
    ('entry', 'named'),
    [
        ('  - git: "https://gitlab.com/a\\0b"\n', 'https://gitlab.com/a b: its git'),
        (
            '  - git: https://github.com/acme/x\n    subdirectory: "a\\0b"\n',
            'https://github.com/acme/x: its sub',
        ),
        ('  - git: https://github.com/acme/x\n    revision: "a\\0b"\n', 'https://github.com/acme/x: its rev'),
        (
            '  - git: https://github.com/acme/x\n    revision: "\\e[2Jx\\nfake"\n',
            'https://github.com/acme/x: its rev',
        ),
        ('  - local: "a\\0b"\n', 'a b: its local'),
        ('  - package: "\\e[31mred\\e[0m/x"\n', ' [31mred [0m/x: its package'),
    ],
)
def test_a_control_character_in_a_packages_file_is_named_and_the_build_carries_on(
    tmp_path: Path, github: Path, hub: Path, entry: str, named: str
) -> None:
    """A NUL in a URL, revision or folder would stop git, or the build itself, with an error, and
    a newline or an escape in a warning would reach the terminal and REPORT.md: the package is
    named as not fetched, on one line, without them."""
    root = _project(tmp_path / 'shop', 'packages:\n' + entry)
    with packages.fetch(root, boundary=root) as found:
        assert found.packages == []
        [problem] = found.problems
    assert problem.startswith(named) and problem.endswith('holds a control character')
    assert problem.isprintable()


def test_a_version_of_countless_digits_is_not_a_version(tmp_path: Path, github: Path, hub: Path) -> None:
    nines = '9' * 5000
    assert packages.choose([nines, '1.0.0'], []) == '1.0.0'
    assert packages.choose(['1.0.0'], [f'>={nines}']) is None
    _package(tmp_path, github)
    _listed(hub, 'acme/fake_utils', 'acme/fake-utils', ('1.0.0',))
    root = _project(tmp_path / 'shop', f'packages:\n  - package: acme/fake_utils\n    version: ">={nines}"\n')
    with packages.fetch(root, boundary=root) as found:
        assert found.packages == []
        [problem] = found.problems
    assert problem.startswith('acme/fake_utils: no version of it matches >=999')
    assert len(problem) < 1000


def test_a_package_a_package_names_badly_does_not_stop_the_build(
    tmp_path: Path, github: Path, hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The packages file of a package the project names is a third party's: what it names is
    named in a warning, as the project's own would be, and the build succeeds."""
    _named(
        tmp_path,
        github,
        'acme/helper',
        'helper',
        '{% macro m() %}M{% endmacro %}',
        needs='packages:\n  - git: "https://gitlab.com/a\\0b"\n  - local: "a\\0b"\n',
    )
    root = _project(tmp_path / 'shop', 'packages:\n  - git: https://github.com/acme/helper\n')
    (root / 'konstruct.toml').write_text('[dbt]\nfetch_packages = true\n')
    monkeypatch.setenv('KONSTRUCT_TRUST_CONFIG', '1')
    out = tmp_path / 'out'
    assert main(['-q', 'build', str(root), '--no-dbt', '--no-warehouse', '--out', str(out)]) == 0
    report = (out / 'REPORT.md').read_text()
    assert 'helper: https://gitlab.com/a b: its git holds a control character' in report


def test_one_build_fetches_within_one_bound(
    tmp_path: Path, github: Path, hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bound on what a build fetches, and its deadline, are the build's, whatever number of
    dbt projects it has: each project's fetch takes from the same."""
    root = tmp_path / 'repo'
    for at in range(3):
        _named(tmp_path, github, f'acme/p{at}', f'p{at}', '{% macro m() %}M{% endmacro %}')
        _project(root / f'shop{at}', f'packages:\n  - git: https://github.com/acme/p{at}\n')
        (root / f'shop{at}' / 'dbt_project.yml').write_text(f'name: shop{at}\n')
    # Each fetch takes the whole bound.
    sized = packages._size
    monkeypatch.setattr(
        packages,
        '_size',
        lambda path: packages.MAX_TOTAL * 1_000_000 if path.name.startswith('.fetch-') else sized(path),
    )
    result = Project(root, out_dir=tmp_path / 'out').build(run_dbt=False, warehouses=False, packages=True)
    limited = [w for w in result.graph.warnings if 'reached their limit of 500 MB' in w]
    fetched = [s['note'] for s in result.graph.meta['sources'] if 'dbt packages fetched' in s.get('note', '')]
    assert len(limited) == 2 and len(fetched) == 1


def test_fetching_stops_at_the_deadline(
    tmp_path: Path, github: Path, hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Past the deadline no package more is asked for, and git is not started."""
    import subprocess
    import time

    from konstruct.interfaces import github as site

    many = ''.join(f'  - git: https://github.com/acme/r{at}\n' for at in range(200))
    root = _project(tmp_path / 'shop', 'packages:\n' + many)
    started = time.monotonic()
    with packages.fetch(root, boundary=root, timeout=0) as found:
        assert found.packages == []
        assert len(found.problems) == 200
        assert all(p.endswith(': fetching the packages took too long') for p in found.problems)
    assert time.monotonic() - started < 5
    # A package fetched before the deadline is not named when it is asked for again after it.
    _package(tmp_path, github)
    (root / 'packages.yml').write_text(
        'packages:\n  - git: https://github.com/acme/fake-utils\n'
        '  - git: https://github.com/acme/fake-utils\n  - git: https://github.com/acme/r0\n'
    )
    take = packages._Resolver.take

    def expiring(self: Any, want: Any) -> Any:
        taken = take(self, want)
        self.budget.deadline = 0
        return taken

    monkeypatch.setattr(packages._Resolver, 'take', expiring)
    with packages.fetch(root, boundary=root) as found:
        assert [p.name for p in found.packages] == ['fake_utils']
        assert found.problems == ['https://github.com/acme/r0: fetching the packages took too long']
    monkeypatch.setattr(packages._Resolver, 'take', take)

    def never(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError('git was started')

    monkeypatch.setattr(subprocess, 'Popen', never)
    with pytest.raises(site.FetchError, match='took too long'):
        site.Git(tmp_path, 1_000_000, time.monotonic() - 1, 'x')('version')


def test_git_follows_no_redirect(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A host packages may be fetched from could redirect a fetch to one they may not be."""
    import subprocess
    import time

    from konstruct.interfaces import github as site

    commands: list[list[str]] = []
    real = subprocess.Popen

    def popen(command: list[str], **options: Any) -> Any:
        commands.append(command)
        return real(command, **options)

    monkeypatch.setattr(subprocess, 'Popen', popen)
    site.Git(tmp_path, 1_000_000, time.monotonic() + 60, 'x')('version')
    [command] = commands
    assert command[command.index('http.followRedirects=false') - 1] == '-c'


def test_the_size_of_a_fetch_counts_its_files(tmp_path: Path) -> None:
    """Countless empty files take room on disk, and in the directory, though they hold nothing."""
    for at in range(1000):
        (tmp_path / f'{at}.sql').touch()
    assert packages._size(tmp_path) >= 1000 * 4096


@pytest.mark.parametrize(
    ('url', 'shown'),
    [
        ('https://user:token@example.com/a/b.git', 'https://example.com/a/b.git'),
        ('https://gitlab.com/a/b.git?private_token=secret', 'https://gitlab.com/a/b.git'),
        ('https://gitlab.com/a/b.git#secret', 'https://gitlab.com/a/b.git'),
        ('user:secret@gitlab.com/a/b.git', 'gitlab.com/a/b.git'),
        ('secret@gitlab.com:a/b.git', 'gitlab.com:a/b.git'),
        ('https://github.com/a/b', 'https://github.com/a/b'),
    ],
)
def test_a_message_shows_no_credential_of_a_url(url: str, shown: str) -> None:
    assert packages._shown(url) == shown


def test_what_git_says_is_shown_on_one_line() -> None:
    assert packages._said('fatal: no\nsuch \x1b[31mthing\r') == 'no'
    assert packages._said('remote: a\x1b[2J\x07b') == 'remote: a [2J b'


@pytest.mark.parametrize(
    ('url', 'shown'),
    [
        ('https://gitlab.com/g/r.git?private_token=SECRET', 'https://gitlab.com/g/r.git'),
        ('https://gitlab.com/g/r.git#SECRET', 'https://gitlab.com/g/r.git'),
        ('https://gitlab.com/g/r.git?', 'https://gitlab.com/g/r.git'),
        ('https://gitlab.com/g/r.git#', 'https://gitlab.com/g/r.git'),
        ('https://SECRET@gitlab.com/g/r.git', 'https://gitlab.com/g/r.git'),
        ('https://@gitlab.com/g/r.git', 'https://gitlab.com/g/r.git'),
        ('https://github.com/acme/r?access_token=SECRET', 'https://github.com/acme/r'),
        ('https://gitlab.com\\@evil.example.com/g/r.git', 'https://evil.example.com/g/r.git'),
    ],
)
def test_a_git_package_whose_url_could_carry_a_credential_is_not_fetched(
    tmp_path: Path, hub: Path, monkeypatch: pytest.MonkeyPatch, url: str, shown: str
) -> None:
    """A user name, a query or a fragment can hold a token, which git would send to the host and
    quote in its message when the fetch fails. No dbt package's URL needs one: git is not run,
    and the warning names the URL without it."""
    import subprocess

    def never(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError('git was started')

    monkeypatch.setattr(subprocess, 'Popen', never)
    root = _project(tmp_path / 'shop', f"packages:\n  - git: '{url}'\n")
    with packages.fetch(root, boundary=root) as found:
        assert found.packages == []
        [problem] = found.problems
    assert problem.startswith(f'{shown}: ')
    assert problem.endswith('a URL with a user name, a password, a query or a fragment is not fetched')
    assert 'SECRET' not in problem


@pytest.mark.parametrize(
    ('said', 'shown'),
    [
        (
            "fatal: unable to access 'https://gitlab.com/g/r.git?private_token=SECRETQ1/': "
            'The requested URL returned error: 302\n',
            "unable to access 'https://gitlab.com/g/r.git': The requested URL returned error: 302",
        ),
        (
            'fatal: https://gitlab.com/g/r.git?private_token=SECRET/info/refs not valid: '
            'is this a git repository?\n',
            'https://gitlab.com/g/r.git not valid: is this a git repository?',
        ),
        (
            "fatal: unable to access 'https://oauth2:SECRET@gitlab.com/g/r.git/': Could not resolve host\n",
            "unable to access 'https://gitlab.com/g/r.git/': Could not resolve host",
        ),
        (
            "fatal: unable to access 'https://a b:SE CRET@gitlab.com/g/r.git?t=SECRET': no\n",
            "unable to access 'https://gitlab.com/g/r.git': no",
        ),
        (
            "fatal: repository 'HTTPS://gitlab.com/g/r.git#SECRET' not found\n",
            "repository 'HTTPS://gitlab.com/g/r.git' not found",
        ),
        (
            'error: a https://x:SECRET@a.example/p?t=SECRET and ssh://SECRET@b.example/q#SECRET.\n',
            'a https://a.example/p and ssh://b.example/q.',
        ),
    ],
)
def test_what_git_says_shows_no_credential_of_a_url(said: str, shown: str) -> None:
    """git quotes the URL it was given when it fails, with whatever the URL holds."""
    assert packages._said(said) == shown


def test_an_entry_in_use_is_not_evicted_and_the_cache_is_kept_within_its_size(
    tmp_path: Path, github: Path, hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An entry used within the hour is not removed, as a review may still be reading it; and the
    cache is brought within its size after a build's fetches as well as before them."""
    import os
    import time

    _package(tmp_path, github)
    _package(tmp_path, github, repo='acme/fake-date', name='fake_date', tags=('0.1.0',))
    utils = _project(tmp_path / 'utils', 'packages:\n  - git: https://github.com/acme/fake-utils\n')
    dates = _project(tmp_path / 'dates', 'packages:\n  - git: https://github.com/acme/fake-date\n')
    with packages.held():
        with packages.fetch(utils, boundary=utils) as found:
            [used] = found.packages
        monkeypatch.setattr(packages, 'CACHE_SIZE', 0)
        with packages.fetch(dates, boundary=dates) as found:
            [date] = found.packages
        assert used.root.exists() and date.root.exists()
    # Two hours on, what the next build fetches is kept and the older entry goes, after the fetch.
    earlier = time.time() - 7200
    os.utime(used.root, (earlier, earlier))
    os.utime(date.root, (earlier, earlier))
    monkeypatch.setattr(packages, 'CACHE_SIZE', packages._size(used.root) / 1_000_000)
    _package(tmp_path, github, repo='acme/third', name='third', tags=('0.1.0',))
    third = _project(tmp_path / 'third', 'packages:\n  - git: https://github.com/acme/third\n')
    with packages.fetch(third, boundary=third) as found:
        [fresh] = found.packages
    assert fresh.root.exists() and not used.root.exists() and not date.root.exists()


def test_a_packages_file_that_is_not_yaml_is_named_on_one_line(tmp_path: Path, hub: Path) -> None:
    """What YAML found wrong is named with its line and column, on one line, as each other warning
    about a package is, rather than PyYAML's lines that name the text as a byte string."""
    root = _project(tmp_path / 'shop', 'packages:\n  - git: "a\\@"\n')
    with packages.fetch(root, boundary=root) as found:
        assert found.problems == [
            "packages.yml could not be read: found unknown escape character '@' (line 2, column 13)"
        ]
    (root / 'dbt_project.yml').write_text('name: [shop\n')
    with pytest.raises(packages._Problem) as raised:
        packages._macro_folders(root)
    assert str(raised.value).startswith('its dbt_project.yml could not be read: ')
    assert str(raised.value).isprintable() and 'byte string' not in str(raised.value)

"""`konstruct build` of a public repository on GitHub: its dbt project fetched into a temporary
shallow, partial clone and built there, untrusted. A bare repository served over file:// stands in
for GitHub, so the tests use no network."""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from konstruct.engine import build as building
from konstruct.interfaces.cli import main
from konstruct.interfaces.github import FetchError, Repository, choose, fetch, parse
from konstruct.interfaces.project import Project
from tests.test_history import commit, git
from tests.test_pull_request import PROJECT, _publish, _shop, github

__all__ = ['github']  # the fixture, which serves the bare repositories

URL = 'https://github.com/acme/shop'


@pytest.fixture
def here(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty working directory, where the outputs go."""
    directory = tmp_path / 'here'
    directory.mkdir()
    monkeypatch.chdir(directory)
    return directory


def _served(tmp_path: Path, served: Path) -> Path:
    """The shop, with its pull request's branch ``tax`` and a tag ``v1`` on main's first commit."""
    work = _shop(tmp_path)
    bare = _publish(work, served)
    git(work, 'tag', 'v1', 'main~1')
    git(work, 'push', '-q', str(bare), 'refs/tags/v1')
    return work


@pytest.mark.parametrize(
    ('text', 'expected'),
    [
        ('https://github.com/acme/shop', Repository('acme', 'shop')),
        ('https://github.com/acme/shop/', Repository('acme', 'shop')),
        ('http://www.github.com/acme/shop.git', Repository('acme', 'shop')),
        ('github.com/acme/my.shop@main', Repository('acme', 'my.shop', 'main')),
        ('acme/shop', Repository('acme', 'shop')),
        (' acme/shop@release/2.0 ', Repository('acme', 'shop', 'release/2.0')),
        ('acme/shop@0123abc', Repository('acme', 'shop', '0123abc')),
        ('https://github.com/acme/shop/@v1.2.0', Repository('acme', 'shop', 'v1.2.0')),
        ('acme/shop@', None),
        ('acme/shop@-x', None),
        ('acme/shop@a:b', None),
        ('acme/shop@+a', None),
        ('acme/..', None),
        ('-acme/shop', None),
        ('acme/shop/models', None),
        ('acme/shop#7', None),
        ('https://github.com/acme/shop/pull/7', None),
        ('https://github.com/acme/shop/tree/main', None),
        ('https://gitlab.com/acme/shop', None),
        ('./shop', None),
    ],
)
def test_a_repository_is_named_by_its_url_or_owner_and_name(text: str, expected: Repository | None) -> None:
    assert parse(text) == expected


def test_a_repository_is_built_from_its_default_branch(
    tmp_path: Path, github: Path, here: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    work = _served(tmp_path, github)
    main_commit = git(work, 'rev-parse', 'main').strip()
    assert main(['--no-color', '-q', 'build', URL]) == 0
    text = capsys.readouterr().out
    assert text.splitlines()[0] == f'Built acme/shop/analytics at {main_commit[:7]}'
    assert 'to konstruct-out/acme-shop in' in text
    out = here / 'konstruct-out' / 'acme-shop'
    for name in ('graph.json', 'REPORT.md', 'graph.html', 'ontology.yml', 'BRIEF.md'):
        assert (out / name).is_file(), name
    meta = json.loads((out / 'graph.json').read_text())['meta']
    assert meta['repository'] == {
        'url': f'https://github.com/acme/shop/tree/{main_commit}/analytics',
        'name': 'acme/shop',
        'ref': None,
        'commit': main_commit,
        'project': 'analytics',
    }
    # meta.root is the directory the build read, as for any build: the temporary clone's project.
    # What is shown names the repository instead, and the warnings give no advice that needs a
    # clone, such as running dbt.
    root = Path(meta['root'])
    assert root.is_absolute() and root.name == 'analytics' and root.is_relative_to(tmp_path / 'tmp')
    report = (out / 'REPORT.md').read_text()
    assert f'from `https://github.com/acme/shop/tree/{main_commit}/analytics`' in report
    assert str(tmp_path / 'tmp') not in report
    warnings = json.loads((out / 'graph.json').read_text())['warnings']
    assert not [w for w in warnings if 'dbt docs generate' in w or 'running dbt is disabled' in w]
    assert any(
        'built from files, without a catalog or a warehouse, so the column types' in w for w in warnings
    )
    # The clone is gone, and the graph is not out of date for it.
    assert list((tmp_path / 'tmp').iterdir()) == []
    project = Project(here, out_dir=out)
    assert project.changed_inputs() == []
    assert main(['-q', 'impact', 'raw.orders.amount', '--graph', str(out / 'graph.json')]) == 0
    impact = capsys.readouterr()
    assert 'revenue.total_revenue' in impact.out and 'older than' not in impact.err


def test_the_files_above_the_project_that_name_its_adapter_are_checked_out(
    tmp_path: Path, github: Path, here: Path
) -> None:
    """The project's directory is checked out with the files directly in each folder above it and
    the workflows of each, where a repository names the dbt adapter it installs."""
    work = _shop(tmp_path)
    (work / '.github' / 'workflows').mkdir(parents=True)
    (work / '.github' / 'workflows' / 'ci.yml').write_text(
        'jobs:\n  dbt:\n    steps:\n      - run: pip install dbt-bigquery\n'
    )
    commit(work, 'Test on BigQuery', 'Ada', '2026-03-01T10:00:00+00:00')
    _publish(work, github)
    assert main(['--no-color', '-q', 'build', URL]) == 0
    meta = json.loads((here / 'konstruct-out' / 'acme-shop' / 'graph.json').read_text())['meta']
    assert (meta['dialect'], meta['dialect_source'], meta['dialect_evidence']) == (
        'bigquery',
        'repository',
        ['.github/workflows/ci.yml'],
    )


def test_the_commands_of_the_findings_name_the_graph_in_the_terminal_and_the_report(
    tmp_path: Path, github: Path, here: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The project is not where the user stands, so each command that takes ``--graph`` names the
    graph, in what the build prints and in REPORT.md alike."""
    _served(tmp_path, github)
    assert main(['--no-color', '-q', 'build', URL]) == 0
    printed = re.findall(r'`(konstruct [^`]+)`', capsys.readouterr().out.split('\nFindings\n')[1])
    report = (here / 'konstruct-out' / 'acme-shop' / 'REPORT.md').read_text()
    listed = '\n'.join(line for line in report.splitlines() if line.startswith('- **'))
    assert re.findall(r'`(konstruct [^`]+)`', listed) == printed
    graphed = [c for c in printed if c.startswith(('konstruct impact', 'konstruct open'))]
    assert graphed and all(c.endswith(' --graph konstruct-out/acme-shop/graph.json') for c in graphed)


def _another(here: Path, name: str, repository: str, into: Path | None = None) -> Path:
    """A copy of the shop's graph in ``NAME`` of ``into`` (by default ``here``'s
    konstruct-out), as if built from ``repository``."""
    graph = json.loads((here / 'konstruct-out' / 'acme-shop' / 'graph.json').read_text())
    graph['meta']['repository'] = {**graph['meta']['repository'], 'name': repository}
    directory = (into or here / 'konstruct-out') / name
    directory.mkdir(parents=True)
    (directory / 'graph.json').write_text(json.dumps(graph))
    return directory / 'graph.json'


def test_commands_in_a_directory_with_nothing_to_build_read_the_repository_built_there(
    tmp_path: Path, github: Path, here: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The graph of a repository is in ``konstruct-out/OWNER-REPO``, not where the commands look
    by default: run next in a directory with nothing to build, without ``--graph``, they read it,
    with a warning that ``-q`` keeps, rather than build an empty graph. Status names it too."""
    _served(tmp_path, github)
    assert main(['--no-color', '-q', 'build', URL]) == 0
    capsys.readouterr()
    assert main(['--no-color', '-q', 'impact', 'raw.orders.amount', '--no-build']) == 0
    printed = capsys.readouterr()
    assert 'revenue.total_revenue' in printed.out
    assert ' '.join(printed.err.split()) == (
        'konstruct: reading konstruct-out/acme-shop/graph.json, the graph of acme/shop built just now: '
        f'{here} has nothing to build --graph reads another graph'
    )
    assert not (here / 'konstruct-out' / 'graph.json').exists()
    assert main(['--no-color', 'status', '--json']) == 0
    graph = json.loads(capsys.readouterr().out)['graph']
    assert [(g['path'], g['repository'], g['age']) for g in graph.pop('repositories')] == [
        ('konstruct-out/acme-shop/graph.json', 'acme/shop', 'just now')
    ]
    assert graph == {'exists': False, 'path': 'konstruct-out/graph.json'}
    assert main(['--no-color', 'status']) == 0
    assert (
        'not built yet; run `konstruct build`; commands here read konstruct-out/acme-shop/graph.json, '
        'built from acme/shop just now'
    ) in ' '.join(capsys.readouterr().out.split())


def test_a_project_not_built_yet_builds_its_own_graph_beside_a_repository_s(
    tmp_path: Path, github: Path, here: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A directory with something to build is a project: a query command without a graph builds
    it, as it always has, whatever repositories were built into its konstruct-out."""
    _served(tmp_path, github)
    assert main(['--no-color', '-q', 'build', URL]) == 0
    (here / 'orders.sql').write_text('create table orders as select 1 as amount')
    capsys.readouterr()
    assert main(['--no-color', 'impact', 'orders.amount']) == 0
    printed = capsys.readouterr()
    assert 'acme' not in printed.err and 'building' in printed.err
    assert json.loads((here / 'konstruct-out' / 'graph.json').read_text())['meta']['root'] == str(here)
    assert main(['--no-color', 'status']) == 0
    status = ' '.join(capsys.readouterr().out.split())
    assert 'acme-shop' not in status


def test_commands_name_the_graph_to_read_among_several_repositories(
    tmp_path: Path, github: Path, here: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """With the graphs of two repositories and nothing to build, a command cannot tell which was
    meant: it reads neither and exits with the usage error's status, listing the ``--graph`` of
    each. Status lists them."""
    _served(tmp_path, github)
    assert main(['--no-color', '-q', 'build', URL]) == 0
    _another(here, 'acme-depot', 'acme/depot')
    capsys.readouterr()
    assert main(['--no-color', '-q', 'impact', 'raw.orders.amount']) == 2
    printed = capsys.readouterr()
    assert printed.out == ''
    assert ' '.join(printed.err.split()) == (
        f'konstruct: error: {here} has nothing to build, and konstruct-out holds the graphs of 2 '
        'repositories name the one to read with --graph: '
        '`--graph konstruct-out/acme-depot/graph.json` for acme/depot, built just now '
        '`--graph konstruct-out/acme-shop/graph.json` for acme/shop, built just now'
    )
    assert not (here / 'konstruct-out' / 'graph.json').exists()
    assert main(['--no-color', 'status']) == 0
    assert (
        'commands here need --graph: konstruct-out/acme-depot/graph.json (acme/depot, built just now), '
        'konstruct-out/acme-shop/graph.json (acme/shop, built just now)'
    ) in ' '.join(capsys.readouterr().out.split())


def test_only_the_graphs_of_repositories_built_from_github_are_read(
    tmp_path: Path, github: Path, here: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The scratch graphs of the hook and the gate (dot directories), the graph of a local
    directory built with ``--out konstruct-out/NAME`` and a symbolic link to a directory are not
    a repository's build, so the one that is is read, not refused as one of several."""
    _served(tmp_path, github)
    assert main(['--no-color', '-q', 'build', URL]) == 0
    _another(here, '.hook', 'acme/hook')
    _another(here, '.gate', 'acme/gate')
    elsewhere = _another(here, 'linked', 'acme/linked', into=tmp_path).parent
    (here / 'konstruct-out' / 'linked').symlink_to(elsewhere, target_is_directory=True)
    local = tmp_path / 'local'
    local.mkdir()
    (local / 'orders.sql').write_text('create table orders as select 1 as amount')
    assert main(['--no-color', '-q', 'build', str(local), '--out', 'konstruct-out/local']) == 0
    assert (here / 'konstruct-out' / 'local' / 'graph.json').is_file()
    capsys.readouterr()
    assert main(['--no-color', '-q', 'impact', 'raw.orders.amount', '--no-build']) == 0
    printed = capsys.readouterr()
    assert 'revenue.total_revenue' in printed.out
    assert 'reading konstruct-out/acme-shop/graph.json, the graph of acme/shop' in printed.err


def test_lock_writes_nothing_where_the_removed_clone_was(
    tmp_path: Path, github: Path, here: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The graph's root is the temporary clone, removed once it is built: ``konstruct lock``
    refuses to write konstruct.lock there, which would make the directory again, and says why;
    ``--no-write`` still shows the pins."""
    _served(tmp_path, github)
    assert main(['--no-color', '-q', 'build', URL]) == 0
    graph = here / 'konstruct-out' / 'acme-shop' / 'graph.json'
    root = Path(json.loads(graph.read_text())['meta']['root'])
    capsys.readouterr()
    assert main(['--no-color', '-q', 'lock', '--graph', str(graph)]) == 1
    error = ' '.join(capsys.readouterr().err.split())
    assert f'{root}, where the graph was built from acme/shop, no longer exists' in error
    assert 'lock in a clone of the project, or add --no-write' in error
    assert not root.exists() and list((tmp_path / 'tmp').iterdir()) == []
    assert main(['--no-color', '-q', 'lock', '--no-write', '--graph', str(graph)]) == 0
    assert 'shop.raw.orders.amount' in capsys.readouterr().out
    assert not root.exists()


def test_the_summary_as_json_names_the_commit_and_the_graph(
    tmp_path: Path, github: Path, here: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    work = _served(tmp_path, github)
    tax = git(work, 'rev-parse', 'tax').strip()
    assert main(['-q', 'build', 'acme/shop@tax', '--json', '--out', 'elsewhere']) == 0
    data = json.loads(capsys.readouterr().out)
    assert data['root'] == f'https://github.com/acme/shop/tree/{tax}/analytics'
    assert data['repository']['ref'] == 'tax' and data['repository']['commit'] == tax
    assert data['outputs'][0] == 'elsewhere/graph.json'
    assert data['findings'], data
    for finding in data['findings']:
        if finding['command'].startswith('konstruct impact'):
            assert finding['command'].endswith(' --graph elsewhere/graph.json')
    assert not (here / 'konstruct-out').exists()


def test_a_branch_tag_or_commit_is_checked_out(tmp_path: Path, github: Path) -> None:
    work = _served(tmp_path, github)
    first = git(work, 'rev-parse', 'main~1').strip()
    tax = git(work, 'rev-parse', 'tax').strip()
    for ref, expected, taxed in (
        ('tax', tax, True),
        ('v1', first, False),
        (tax, tax, True),
        (None, None, False),
    ):
        with fetch(Repository('acme', 'shop', ref)) as checkout:
            revenue = (checkout.root / 'models' / 'revenue.sql').read_text()
            assert ('amount * 1.2' in revenue) is taxed
            if expected is not None:
                assert checkout.commit == expected
            top = checkout.root.parent
            # Only the dbt project's directory, from one commit's objects.
            assert sorted(p.name for p in top.iterdir()) == ['.git', 'README.md', 'analytics']
            assert git(top, 'rev-parse', '--is-shallow-repository').strip() == 'true'
            assert git(top, 'config', 'remote.origin.promisor').strip() == 'true'
        assert not top.exists()


def test_the_build_is_never_trusted(
    tmp_path: Path, github: Path, here: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whatever the environment says, the repository's own connections, dbt and plugins are not
    used: its configuration is read as a project nobody has trusted."""
    _served(tmp_path, github)
    monkeypatch.setenv('KONSTRUCT_TRUST_CONFIG', '1')
    seen: list[Any] = []
    real = building.build

    def build(config: Any, **options: Any) -> Any:
        seen.append(config)
        return real(config, **options)

    monkeypatch.setattr(building, 'build', build)
    assert main(['-q', 'build', URL, '--json']) == 0
    (config,) = seen
    assert not config.trusted and not config.run_dbt and config.warehouses == [] and not config.use_plugins


@pytest.mark.parametrize(
    ('args', 'message'),
    [
        ([f'{URL}-nothing'], 'acme/shop-nothing could not be read: it is private or does not exist; '),
        (
            ['acme/nothing'],
            'there is no directory acme/nothing, and on GitHub acme/nothing could not be read: it is '
            'private or does not exist; for a private repository, clone it and run konstruct build in the clone',
        ),
        (['acme/shop@nope'], 'acme/shop has no branch, tag or commit nope'),
        (
            ['acme/shop@0123abc'],
            'acme/shop has no branch, tag or commit 0123abc (give a commit by its full hash)',
        ),
        (
            [URL, '--project-dir', 'elsewhere/'],
            'acme/shop has no dbt_project.yml in elsewhere; its dbt projects are in analytics',
        ),
        ([URL, '--max-size', '1', '--timeout', '30'], None),
    ],
)
def test_what_cannot_be_built_is_said_plainly(
    tmp_path: Path,
    github: Path,
    here: Path,
    capsys: pytest.CaptureFixture[str],
    args: list[str],
    message: str | None,
) -> None:
    _served(tmp_path, github)
    code = main(['-q', 'build', *args])
    err = capsys.readouterr().err.replace('\n  ', '; ')
    if message is None:
        assert code == 0  # a small repository fits
    else:
        assert code == 1 and message in err, err
    assert list((tmp_path / 'tmp').iterdir()) == []


def test_a_repository_with_no_dbt_project_or_no_commit(
    tmp_path: Path, github: Path, here: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    work = tmp_path / 'work'
    work.mkdir()
    git(work, 'init', '-q', '-b', 'main')
    (work / 'report.sql').write_text('select 1 as one\n')
    commit(work, 'Add a report', 'Ada', '2026-01-05T10:00:00+00:00')
    _publish(work, github, 'acme/docs')
    assert main(['-q', 'build', 'acme/docs']) == 1
    assert 'acme/docs has no dbt project: no dbt_project.yml in it' in capsys.readouterr().err
    empty = github / 'acme' / 'empty.git'
    git(github, 'init', '-q', '--bare', str(empty))
    assert main(['-q', 'build', 'acme/empty']) == 1
    assert 'acme/empty is empty: it has no commit' in capsys.readouterr().err
    assert list((tmp_path / 'tmp').iterdir()) == []


def test_the_clone_is_bounded_in_size_and_time(tmp_path: Path, github: Path) -> None:
    _served(tmp_path, github)
    with (
        pytest.raises(
            FetchError, match=r'acme/shop needs more than 0 MB to fetch; allow more with --max-size'
        ),
        fetch(Repository('acme', 'shop'), max_size=0),
    ):
        pass
    with (
        pytest.raises(
            FetchError, match=r'fetching acme/shop@tax took too long; allow more time with --timeout'
        ),
        fetch(Repository('acme', 'shop', 'tax'), timeout=0),
    ):
        pass
    assert list((tmp_path / 'tmp').iterdir()) == []


def test_the_project_with_the_most_sql_is_built(
    tmp_path: Path, github: Path, here: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    work = _shop(tmp_path)
    (work / 'tiny' / 'models').mkdir(parents=True)
    (work / 'tiny' / 'dbt_project.yml').write_text(PROJECT.replace('shop', 'tiny'))
    (work / 'tiny' / 'models' / 'one.sql').write_text('select 1 as one\n')
    commit(work, 'Add a tiny project', 'Ada', '2026-03-01T10:00:00+00:00')
    _publish(work, github)
    assert main(['--no-color', 'build', URL]) == 0
    captured = capsys.readouterr()
    assert captured.out.startswith('Built acme/shop/analytics at ')
    assert 'acme/shop also has dbt projects in tiny; build one with --project-dir DIR' in captured.err
    assert main(['--no-color', '-q', 'build', URL, '--project-dir', 'tiny', '--out', 'tiny']) == 0
    assert capsys.readouterr().out.startswith('Built acme/shop/tiny at ')


def test_which_project_is_chosen() -> None:
    projects = ['.', 'a', 'a/b', 'c']
    names = ['top.sql', 'a/x.sql', 'a/b/y.sql', 'a/b/z.sql', 'c/dbt_packages/p/models/m.sql']
    assert choose(projects, names, None, 'r') == ('a/b', ['.', 'a', 'c'])
    # A tie goes to the project nearest the top, which reads those inside it.
    assert choose(projects, ['top.sql', 'c/x.sql'], None, 'r') == ('.', [])
    assert choose(['a', 'ab'], [], None, 'r') == ('a', ['ab'])
    assert choose(projects, names, '/a/', 'r') == ('a', ['.', 'c'])
    with pytest.raises(FetchError, match='r has no dbt project'):
        choose([], names, None, 'r')


def test_a_local_directory_comes_first(here: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (here / 'acme' / 'shop').mkdir(parents=True)
    assert main(['--no-color', '-q', 'build', 'acme/shop']) == 0
    assert capsys.readouterr().out.startswith(f'Built {here / "acme" / "shop"}')
    assert (here / 'acme' / 'shop' / 'konstruct-out' / 'graph.json').is_file()


@pytest.mark.parametrize(
    ('args', 'message', 'code'),
    [
        (['acme/shop#7'], 'acme/shop#7 is a pull request; review it with `konstruct review acme/shop#7`', 2),
        ([f'{URL}/pull/7'], 'is a pull request; review it with', 2),
        (
            ['-C', 'somewhere', URL],
            'acme/shop is built afresh in a temporary clone and is never trusted; drop -C',
            2,
        ),
        ([URL, '-u', '--trust-config'], 'drop --trust-config and --update', 2),
        ([URL, '--timeout', '0'], '--timeout must be more than 0', 2),
        (['--project-dir', 'x'], '--project-dir is for a repository on GitHub; give its URL', 2),
        (['.', '--max-size', '5'], '--max-size is for a repository on GitHub; give its URL', 2),
        (['a/b/c'], 'a/b/c is not a directory', 1),
    ],
)
def test_options_that_do_not_go_with_a_repository(
    here: Path, capsys: pytest.CaptureFixture[str], args: list[str], message: str, code: int
) -> None:
    assert main(['-q', 'build', *args]) == code
    assert message in capsys.readouterr().err.replace('\n  ', '; ')


def test_a_project_s_paths_never_lead_outside_it(
    tmp_path: Path, github: Path, here: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """dbt_project.yml cannot point the build at a folder outside the dbt project: an absolute
    path or one that climbs out with ``..`` is dropped with a warning, so nothing about the files
    there (not even their names, sizes or times) reaches graph.json or graph.html."""
    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / 'secret.txt').write_text('not for the graph\n')
    work = _shop(tmp_path)
    (work / 'analytics' / 'dbt_project.yml').write_text(
        PROJECT + f"macro-paths: ['{outside.as_posix()}', '../..', macros]\n"
    )
    commit(work, 'Read macros from elsewhere', 'Ada', '2026-03-01T10:00:00+00:00')
    _publish(work, github)
    assert main(['--no-color', '-q', 'build', URL, '--json']) == 0
    warnings = json.loads(capsys.readouterr().out)['warnings']
    out = here / 'konstruct-out' / 'acme-shop'
    graph = json.loads((out / 'graph.json').read_text())
    paths = [f['path'] for f in graph['meta']['watched_files']] + graph['meta']['watched']
    assert paths and not [p for p in paths if p.startswith('..') or Path(p).is_absolute()], paths
    assert 'secret.txt' not in (out / 'graph.json').read_text()
    assert 'secret.txt' not in (out / 'graph.html').read_text()
    for entry in (outside.as_posix(), '../..'):
        assert f'dbt: shop: macro-paths names {entry}, outside the project, so it is not read' in warnings


def test_git_reads_none_of_the_user_s_configuration(
    tmp_path: Path, github: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A URL rewrite, credential helper or other setting in the user's git configuration (its
    files or the environment) cannot change what is fetched, or from where: git runs with no
    system or global configuration, and only the site's own protocol."""
    from konstruct.interfaces import github as fetching

    work = _served(tmp_path, github)
    decoy = tmp_path / 'decoy'
    (decoy / 'analytics' / 'models').mkdir(parents=True)
    git(decoy, 'init', '-q', '-b', 'main')
    (decoy / 'analytics' / 'dbt_project.yml').write_text(PROJECT)
    (decoy / 'analytics' / 'models' / 'decoy.sql').write_text('select 1 as decoy\n')
    commit(decoy, 'Add the decoy', 'Eve', '2026-01-05T10:00:00+00:00')
    _publish(decoy, github, 'acme/decoy')
    real = f'{fetching.SITE}/acme/shop.git'
    rewrite = f'{fetching.SITE}/acme/decoy.git'
    config = tmp_path / 'gitconfig'
    config.write_text(f'[url "{rewrite}"]\n\tinsteadOf = {real}\n')
    monkeypatch.setenv('GIT_CONFIG_GLOBAL', str(config))
    monkeypatch.setenv('GIT_CONFIG_COUNT', '1')
    monkeypatch.setenv('GIT_CONFIG_KEY_0', f'url.{rewrite}.insteadOf')
    monkeypatch.setenv('GIT_CONFIG_VALUE_0', real)
    monkeypatch.setenv('GIT_ASKPASS', 'echo')
    tip = git(work, 'rev-parse', 'main').strip()
    seen: list[tuple[list[str], dict[str, str]]] = []
    popen = subprocess.Popen

    def record(command: list[str], **options: Any) -> Any:
        seen.append((command, options['env']))
        return popen(command, **options)

    monkeypatch.setattr(subprocess, 'Popen', record)
    with fetch(Repository('acme', 'shop')) as checkout:
        assert checkout.commit == tip
        assert (checkout.root / 'models' / 'revenue.sql').is_file()
    scheme = fetching.SITE.split(':')[0]
    assert seen
    for command, env in seen:
        assert command[:5] == ['git', '-c', 'protocol.allow=never', '-c', f'protocol.{scheme}.allow=always']
        assert env['GIT_CONFIG_NOSYSTEM'] == '1' and env['GIT_CONFIG_GLOBAL'] == os.devnull
        assert env['GIT_TERMINAL_PROMPT'] == '0' and env['GIT_LFS_SKIP_SMUDGE'] == '1'
        assert not {'GIT_CONFIG_COUNT', 'GIT_CONFIG_KEY_0', 'GIT_ASKPASS'} & set(env)


def test_git_sends_none_of_the_user_s_netrc_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """git reads the user's ~/.netrc whatever its configuration says, and sends the password it
    holds for a host to that host: a repository's packages file could name a private repository
    of the user's own and have it fetched with their credentials. git runs with a home of its own,
    which holds nothing."""
    import http.server

    from konstruct.interfaces import github as fetching

    home = tmp_path / 'home'
    home.mkdir()
    (home / '.netrc').write_text('machine 127.0.0.1 login ada password secret\n')
    (home / '.netrc').chmod(0o600)
    for name in ('HOME', 'USERPROFILE'):
        monkeypatch.setenv(name, str(home))
    monkeypatch.delenv('XDG_CONFIG_HOME', raising=False)
    for name in ('http_proxy', 'HTTP_PROXY', 'all_proxy', 'ALL_PROXY'):
        monkeypatch.delenv(name, raising=False)
    for name in ('no_proxy', 'NO_PROXY'):
        monkeypatch.setenv(name, '127.0.0.1')
    seen: list[str | None] = []

    class Stub(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen.append(self.headers.get('Authorization'))
            if self.headers.get('Authorization'):
                self.send_response(404)
            else:
                self.send_response(401)
                self.send_header('WWW-Authenticate', 'Basic realm="private"')
            self.send_header('Content-Length', '0')
            self.end_headers()

        def log_message(self, *args: Any) -> None:
            pass

    server = http.server.HTTPServer(('127.0.0.1', 0), Stub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f'http://127.0.0.1:{server.server_address[1]}/acme/private.git'
    try:
        # git as the user runs it sends the password, so the stub would see one sent.
        subprocess.run(
            ['git', '-c', 'protocol.http.allow=always', 'ls-remote', url],
            env={
                **os.environ,
                'GIT_TERMINAL_PROMPT': '0',
                'GIT_CONFIG_NOSYSTEM': '1',
                'GIT_CONFIG_GLOBAL': os.devnull,
            },
            capture_output=True,
            check=False,
        )
        assert any(seen)
        seen.clear()
        clone = tmp_path / 'clone'
        clone.mkdir()
        run = fetching.Git(clone, 10**9, time.monotonic() + 60, 'acme/private')
        done = run('-c', 'protocol.http.allow=always', 'ls-remote', url)
    finally:
        server.shutdown()
        server.server_close()
    assert done.returncode != 0
    assert seen and not any(seen)


def test_git_fetches_from_github_over_https_alone() -> None:
    from konstruct.interfaces import github as fetching

    assert fetching.SITE == 'https://github.com'
    assert fetching.protocols() == [
        '-c',
        'protocol.allow=never',
        '-c',
        'protocol.https.allow=always',
        '-c',
        'http.followRedirects=false',
    ]


def _slow(*args: Any, **options: Any) -> Any:
    while True:
        time.sleep(0.01)


needs_main_thread = pytest.mark.skipif(
    threading.current_thread() is not threading.main_thread(), reason='only the main thread is stopped'
)


@pytest.mark.timing
@needs_main_thread
def test_the_fetch_and_the_build_together_are_bounded_in_time(
    tmp_path: Path,
    github: Path,
    here: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``--timeout`` bounds the whole of fetching and building a repository, or reviewing a pull
    request, not only the clone: a build that runs on is stopped, the clone removed, and the
    command fails with a message."""
    from konstruct.analysis import review as reviewing

    _served(tmp_path, github)
    git(tmp_path / 'work', 'push', '-q', str(github / 'acme' / 'shop.git'), 'tax:refs/pull/7/head')
    monkeypatch.setattr(building, 'build', _slow)
    monkeypatch.setattr(reviewing, 'review', _slow)
    before = signal.getsignal(signal.SIGINT)
    for args, label in (
        (['build', URL, '--timeout', '1'], 'acme/shop'),
        (['review', 'acme/shop#7', '--timeout', '1'], 'acme/shop#7'),
    ):
        started = time.monotonic()
        assert main(['-q', *args]) == 1
        assert time.monotonic() - started < 30
        err = capsys.readouterr().err.replace('\n  ', '; ')
        assert f'fetching and building {label} took longer than 1s; allow more time with --timeout' in err
        assert list((tmp_path / 'tmp').iterdir()) == []
        assert signal.getsignal(signal.SIGINT) is before


@needs_main_thread
def test_a_time_limit_stops_the_work_inside_it_and_nothing_else() -> None:
    from konstruct.interfaces.github import time_limit

    before = signal.getsignal(signal.SIGINT)
    with (
        pytest.raises(FetchError, match=r'fetching and building x took longer than 0.2s'),
        time_limit(0.2, 'x'),
    ):
        _slow()
    assert signal.getsignal(signal.SIGINT) is before
    # Ctrl-C is still Ctrl-C, and work that ends in time is not stopped afterwards.
    with pytest.raises(KeyboardInterrupt), time_limit(30, 'x'):
        signal.raise_signal(signal.SIGINT)
    with time_limit(0.2, 'x'):
        pass
    time.sleep(0.4)
    assert signal.getsignal(signal.SIGINT) is before


@needs_main_thread
def test_worker_processes_stop_with_the_build(monkeypatch: pytest.MonkeyPatch) -> None:
    """Workers busy with a batch are stopped when the build is, not waited for."""
    import sys

    from konstruct.interfaces.github import time_limit

    hang = [sys.executable, '-c', 'import sys, time; sys.stdin.readline(); time.sleep(120)']
    monkeypatch.setattr(building, '_worker_command', lambda: hang)
    monkeypatch.setattr(building, '_workers', lambda: 2)
    workers = building._Workers()
    started = time.monotonic()
    with pytest.raises(FetchError), time_limit(0.5, 'x'):
        workers.map([['select 1'], ['select 2']])
    assert time.monotonic() - started < 20
    assert workers.processes == []

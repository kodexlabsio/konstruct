"""`konstruct review` of a pull request on GitHub: the pull request's commits fetched into a
temporary partial clone and reviewed there. A bare repository served over file:// stands in for
GitHub, with the pull request's head at ``refs/pull/N/head`` as GitHub keeps it, and the REST API
is replaced, so the tests use no network."""

from __future__ import annotations

import json
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from konstruct.interfaces import pull_request
from konstruct.interfaces.cli import main
from konstruct.interfaces.github import FetchError
from konstruct.interfaces.pull_request import PullRequest, choose, fetch, parse
from tests.test_history import commit, git

PROJECT = """name: shop
version: '1.0'
profile: shop
model-paths: [models]
"""
SOURCES = """version: 2
sources:
  - name: raw
    tables:
      - name: orders
        columns:
          - name: id
          - name: customer_id
          - name: amount
          - name: status
"""
ORDERS = "select id, customer_id, amount from {{ source('raw', 'orders') }} where status = 'paid'\n"
REVENUE = "select customer_id, sum(amount) as total_revenue from {{ ref('orders') }} group by customer_id\n"
PULL = 'https://github.com/acme/shop/pull/7'


def _offline(path: str) -> Any:
    raise urllib.error.URLError('no network in the tests')


@pytest.fixture
def github(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The directory GitHub's repositories are served from, with no API, and a temporary directory
    of its own, so what a review leaves behind can be seen."""
    served = tmp_path / 'github'
    served.mkdir()
    monkeypatch.setattr('konstruct.interfaces.github.SITE', served.as_uri())
    monkeypatch.setattr(pull_request, '_api', _offline)
    scratch = tmp_path / 'tmp'
    scratch.mkdir()
    monkeypatch.setattr(tempfile, 'tempdir', str(scratch))
    return served


def _publish(work: Path, served: Path, name: str = 'acme/shop') -> Path:
    """``work`` pushed to a bare repository at ``served/name.git``, which serves partial clones."""
    bare = served / f'{name}.git'
    bare.parent.mkdir(parents=True, exist_ok=True)
    git(work.parent, 'init', '-q', '--bare', '-b', 'main', str(bare))
    git(bare, 'config', 'uploadpack.allowFilter', 'true')
    git(bare, 'config', 'uploadpack.allowAnySHA1InWant', 'true')
    git(work, 'push', '-q', str(bare), 'refs/heads/*:refs/heads/*')
    return bare


def _shop(tmp_path: Path, *, merged: bool = False) -> Path:
    """A repository with a dbt project in ``analytics/`` and pull request 7, which changes the
    formula of total revenue, branched from main before main moved on."""
    work = tmp_path / 'work'
    project = work / 'analytics'
    (project / 'models').mkdir(parents=True)
    git(work, 'init', '-q', '-b', 'main')
    (work / 'README.md').write_text('The shop.\n')
    (project / 'dbt_project.yml').write_text(PROJECT)
    (project / 'models' / 'sources.yml').write_text(SOURCES)
    (project / 'models' / 'orders.sql').write_text(ORDERS)
    (project / 'models' / 'revenue.sql').write_text(REVENUE)
    commit(work, 'Add the shop', 'Ada', '2026-01-05T10:00:00+00:00')
    git(work, 'checkout', '-q', '-b', 'tax')
    (project / 'models' / 'revenue.sql').write_text(REVENUE.replace('sum(amount)', 'sum(amount * 1.2)'))
    commit(work, 'Add tax to revenue', 'Sam', '2026-02-01T10:00:00+00:00')
    git(work, 'checkout', '-q', 'main')
    (work / 'README.md').write_text('The shop, with a longer description.\n')
    commit(work, 'Describe the shop', 'Ada', '2026-02-02T10:00:00+00:00')
    if merged:
        git(
            work,
            'merge',
            '-q',
            '--no-ff',
            '--no-edit',
            'tax',
            author='Ada',
            committed='2026-02-03T10:00:00+00:00',
        )
    return work


def _served(tmp_path: Path, served: Path, *, merged: bool = False) -> tuple[Path, str]:
    work = _shop(tmp_path, merged=merged)
    bare = _publish(work, served)
    git(work, 'push', '-q', str(bare), 'tax:refs/pull/7/head')
    fork = git(work, 'merge-base', 'main~1' if merged else 'main', 'tax').strip()
    return bare, fork


@pytest.mark.parametrize(
    ('text', 'expected'),
    [
        ('https://github.com/acme/shop/pull/7', PullRequest('acme', 'shop', 7)),
        ('https://github.com/acme/shop/pull/7/files', PullRequest('acme', 'shop', 7)),
        ('https://www.github.com/acme/shop.git/pull/12?diff=split#top', PullRequest('acme', 'shop', 12)),
        ('github.com/acme/my.shop/pull/3', PullRequest('acme', 'my.shop', 3)),
        ('http://github.com/a-b/shop_1/pulls/3', PullRequest('a-b', 'shop_1', 3)),
        ('acme/shop#7', PullRequest('acme', 'shop', 7)),
        (' acme/shop#7 ', PullRequest('acme', 'shop', 7)),
        ('acme/shop', None),
        ('acme/shop#', None),
        ('acme/shop#0', None),
        ('acme/..#4', None),
        ('-acme/shop#4', None),
        ('https://gitlab.com/acme/shop/pull/7', None),
        ('https://github.com/acme/shop/issues/7', None),
        ('https://github.com/acme/shop/pull/7x', None),
        ('../shop#7', None),
    ],
)
def test_a_pull_request_is_named_by_its_url_or_owner_repo_and_number(
    text: str, expected: PullRequest | None
) -> None:
    assert parse(text) == expected


def test_a_pull_request_is_reviewed_from_its_own_commits(
    tmp_path: Path, github: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, fork = _served(tmp_path, github)
    assert main(['--no-color', '-q', 'review', PULL]) == 0
    text = capsys.readouterr().out
    assert text.splitlines()[0] == (
        'Konstruct: Total revenue: is now the sum of ([amount] times 1.2), not the sum of [amount]'
    )
    assert main(['-q', 'review', 'acme/shop#7', '--json']) == 0
    data = json.loads(capsys.readouterr().out)
    # Compared with where the pull request left main, not with main as it is now.
    assert data['base'] == fork
    assert [c['name'].lower() for c in data['changes']] == ['total revenue by customer (revenue)']
    assert list((tmp_path / 'tmp').iterdir()) == []


def test_a_pull_request_is_read_without_the_users_dbt_settings(
    tmp_path: Path, github: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The user's ``~/.dbt/profiles.yml`` chooses neither the dialect nor the adapter a fetched
    pull request is built, rendered and compared with, at the head or the base."""
    from konstruct.engine import build as engine
    from konstruct.inputs import dialect

    _served(tmp_path, github)
    (tmp_path / 'home' / '.dbt').mkdir(parents=True)
    (tmp_path / 'home' / '.dbt' / 'profiles.yml').write_text(
        'shop:\n  target: mine\n  outputs:\n    mine: {type: bigquery}\n'
    )
    monkeypatch.setenv('HOME', str(tmp_path / 'home'))
    monkeypatch.delenv('DBT_PROFILES_DIR', raising=False)
    monkeypatch.delenv('DBT_TARGET', raising=False)
    seen: list[tuple[bool, str | None]] = []
    real = dialect.profile_type

    def spy(project: Any, target: str | None) -> str | None:
        kind = real(project, target)
        seen.append((project.user_settings, kind))
        return kind

    monkeypatch.setattr(dialect, 'profile_type', spy)
    monkeypatch.setattr(engine, 'profile_type', spy)
    assert main(['-q', 'review', PULL, '--json']) == 0
    capsys.readouterr()
    assert seen
    assert not [kind for _, kind in seen if kind == 'bigquery']
    assert not [flag for flag, _ in seen if flag]


def test_a_merged_pull_request_is_compared_with_main_as_it_was(
    tmp_path: Path, github: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, fork = _served(tmp_path, github, merged=True)
    assert main(['-q', 'review', PULL, '--json']) == 0
    data = json.loads(capsys.readouterr().out)
    assert data['base'] == fork and data['changes']


def test_a_pull_request_merged_through_another_branch_is_compared_with_main_as_it_was(
    tmp_path: Path, github: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The pull request merged into a staging branch, which merged into main later: its head is in
    main's history, but not on main's first-parent line, where the change entered main."""
    work = _shop(tmp_path)
    git(work, 'checkout', '-q', '-b', 'staging', 'tax')
    (work / 'CHANGELOG.md').write_text('Tax.\n')
    commit(work, 'Note the tax', 'Sam', '2026-02-03T10:00:00+00:00')
    git(work, 'checkout', '-q', 'main')
    git(
        work,
        'merge',
        '-q',
        '--no-ff',
        '--no-edit',
        'staging',
        author='Ada',
        committed='2026-02-04T10:00:00+00:00',
    )
    bare = _publish(work, github)
    git(work, 'push', '-q', str(bare), 'tax:refs/pull/7/head')
    fork = git(work, 'merge-base', 'main^1', 'tax').strip()
    assert main(['-q', 'review', PULL, '--json']) == 0
    data = json.loads(capsys.readouterr().out)
    assert data['base'] == fork and data['changes']


def _unmerged(work: Path) -> None:
    pass


def _merge_commit(work: Path) -> None:
    git(work, 'merge', '-q', '--no-ff', '--no-edit', 'feat')
    _step(work, 'README.md', 'After the merge.\n')


def _squash(work: Path) -> None:
    git(work, 'merge', '-q', '--squash', 'feat')
    git(work, 'commit', '-q', '-m', 'Squash')


def _rebase(work: Path) -> None:
    git(work, 'cherry-pick', 'feat')


def _staging(work: Path) -> None:
    git(work, 'checkout', '-q', '-b', 'staging', 'main')
    git(work, 'merge', '-q', '--no-ff', '--no-edit', 'feat')
    git(work, 'checkout', '-q', 'main')
    _step(work, 'README.md', 'Main moved on.\n')
    git(work, 'merge', '-q', '--no-ff', '--no-edit', 'staging')


def _reverted(work: Path) -> None:
    _merge_commit(work)
    git(work, 'revert', '-m', '1', '--no-edit', 'HEAD^')


def _fast_forward(work: Path) -> None:
    git(work, 'reset', '-q', '--hard', 'HEAD^')
    git(work, 'merge', '-q', '--ff-only', 'feat')
    _step(work, 'README.md', 'After the merge.\n')


def _reverse_merge(work: Path) -> None:
    """main merged into the pull request's branch, and that branch pushed as main."""
    git(work, 'checkout', '-q', '-b', 'synced', 'feat')
    git(work, 'merge', '-q', '--no-ff', '--no-edit', 'main')
    git(work, 'branch', '-q', '-f', 'main', 'synced')
    git(work, 'checkout', '-q', 'main')
    _step(work, 'README.md', 'After the merge.\n')


def _step(work: Path, path: str, text: str) -> str:
    (work / path).write_text(text)
    git(work, 'add', '-A')
    git(work, 'commit', '-q', '-m', f'Change {path}')
    return git(work, 'rev-parse', 'HEAD').strip()


@pytest.mark.parametrize(
    ('merge', 'api'),
    [
        (_unmerged, False),
        (_merge_commit, False),
        (_squash, False),
        (_rebase, False),
        (_staging, False),
        (_reverted, False),
        (_fast_forward, True),
        (_reverse_merge, True),
    ],
)
def test_the_base_is_where_the_pull_request_left_main_however_it_merged(
    tmp_path: Path, github: Path, monkeypatch: pytest.MonkeyPatch, merge: Any, api: bool
) -> None:
    """The pull request branched from c0, and main moved on to c1 before it merged. The base is c0
    whichever way it merged; a head on main's own first-parent line gives no sign of where the pull
    request began, so only the API's base can say."""
    work = tmp_path / 'work'
    (work / 'models').mkdir(parents=True)
    git(work, 'init', '-q', '-b', 'main')
    (work / 'dbt_project.yml').write_text(PROJECT)
    (work / 'models' / 'a.sql').write_text('select 1 as x\n')
    commit(work, 'c0', 'Ada', '2026-01-05T10:00:00+00:00')
    c0 = git(work, 'rev-parse', 'HEAD').strip()
    git(work, 'checkout', '-q', '-b', 'feat')
    _step(work, 'models/a.sql', 'select 2 as x\n')
    git(work, 'checkout', '-q', 'main')
    _step(work, 'README.md', 'c1\n')
    merge(work)
    bare = _publish(work, github)
    git(work, 'push', '-q', str(bare), 'feat:refs/pull/7/head')
    pull = PullRequest('acme', 'shop', 7)
    if api:
        with (
            pytest.raises(FetchError, match="cannot be told from git; review it with GitHub's API"),
            fetch(pull),
        ):
            pass
        monkeypatch.setattr(pull_request, '_api', lambda path: {'base': {'ref': 'main', 'sha': c0}})
    with fetch(pull) as fetched:
        assert fetched.base == c0


def test_a_base_the_api_cannot_vouch_for_is_refused(
    tmp_path: Path, github: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A base after the head, as main's tip is once a fast-forward merge has gone on: the review
    says it cannot tell the base rather than compare the head with itself."""
    work = tmp_path / 'work'
    (work / 'models').mkdir(parents=True)
    git(work, 'init', '-q', '-b', 'main')
    (work / 'dbt_project.yml').write_text(PROJECT)
    (work / 'models' / 'a.sql').write_text('select 1 as x\n')
    commit(work, 'c0', 'Ada', '2026-01-05T10:00:00+00:00')
    git(work, 'checkout', '-q', '-b', 'feat')
    _step(work, 'models/a.sql', 'select 2 as x\n')
    git(work, 'checkout', '-q', 'main')
    git(work, 'merge', '-q', '--ff-only', 'feat')
    tip = _step(work, 'README.md', 'After the merge.\n')
    bare = _publish(work, github)
    git(work, 'push', '-q', str(bare), 'feat:refs/pull/7/head')
    monkeypatch.setattr(pull_request, '_api', lambda path: {'base': {'ref': 'main', 'sha': tip}})
    with (
        pytest.raises(FetchError, match='its head is on the first-parent line of main'),
        fetch(PullRequest('acme', 'shop', 7)),
    ):
        pass


def test_without_the_api_the_default_branch_is_said_to_be_the_base_branch(
    tmp_path: Path, github: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _served(tmp_path, github)
    assert main(['-q', 'review', PULL, '--json']) == 0
    assert (
        "GitHub's API did not name the base branch of acme/shop#7, so it is compared with the default "
        'branch, main'
    ) in capsys.readouterr().err.replace('\n  ', ' ')


@pytest.mark.parametrize(
    ('path', 'before', 'after', 'model', 'was'),
    [
        (
            'macros/with_tax.sql',
            '{% macro with_tax(x) %}{{ x }}{% endmacro %}\n',
            '{% macro with_tax(x) %}{{ x }} * 1.2{% endmacro %}\n',
            REVENUE.replace('sum(amount)', "sum({{ with_tax('amount') }})"),
            '[amount]',
        ),
        (
            'dbt_project.yml',
            PROJECT + 'vars:\n  tax: 1\n',
            PROJECT + 'vars:\n  tax: 1.2\n',
            REVENUE.replace('sum(amount)', "sum(amount * {{ var('tax') }})"),
            '([amount] times 1)',
        ),
    ],
)
def test_a_pull_request_that_changes_only_a_macro_or_a_var_is_reviewed(
    tmp_path: Path,
    github: Path,
    capsys: pytest.CaptureFixture[str],
    path: str,
    before: str,
    after: str,
    model: str,
    was: str,
) -> None:
    """A macro the models call, or a var they read, changes their numbers without a model file
    changing: the models are rendered at both sides and compared."""
    work = tmp_path / 'work'
    project = work / 'analytics'
    (project / 'models').mkdir(parents=True)
    (project / 'macros').mkdir()
    git(work, 'init', '-q', '-b', 'main')
    (project / 'dbt_project.yml').write_text(PROJECT)
    (project / 'models' / 'sources.yml').write_text(SOURCES)
    (project / 'models' / 'orders.sql').write_text(ORDERS)
    (project / 'models' / 'revenue.sql').write_text(model)
    (project / path).write_text(before)
    commit(work, 'Add the shop', 'Ada', '2026-01-05T10:00:00+00:00')
    git(work, 'checkout', '-q', '-b', 'tax')
    (project / path).write_text(after)
    commit(work, 'Add tax to revenue', 'Sam', '2026-02-01T10:00:00+00:00')
    bare = _publish(work, github)
    git(work, 'push', '-q', str(bare), 'tax:refs/pull/7/head')
    assert main(['--no-color', '-q', 'review', PULL]) == 0
    assert capsys.readouterr().out.splitlines()[0] == (
        f'Konstruct: Total revenue: is now the sum of ([amount] times 1.2), not the sum of {was}'
    )


@pytest.mark.parametrize(
    'after',
    [
        '{% macro with_tax(x) %}{{ x }}{% endmacro %}\n{% macro unused(x) %}{{ x }} * 2{% endmacro %}\n',
        '{# Tax, once there is any. #}\n{% macro with_tax(x) %}{{ x }}{% endmacro %}\n',
        '{% macro with_tax(column) %}{{ return(column) }}{% endmacro %}\n',
    ],
)
def test_a_macro_change_that_changes_no_model_is_quiet(
    tmp_path: Path, github: Path, capsys: pytest.CaptureFixture[str], after: str
) -> None:
    """A macro added beside the one the models call, a comment, or the same text given by return:
    every model renders as before, so no number changes meaning."""
    work = tmp_path / 'work'
    project = work / 'analytics'
    (project / 'models').mkdir(parents=True)
    (project / 'macros').mkdir()
    git(work, 'init', '-q', '-b', 'main')
    (project / 'dbt_project.yml').write_text(PROJECT)
    (project / 'models' / 'sources.yml').write_text(SOURCES)
    (project / 'models' / 'orders.sql').write_text(ORDERS)
    (project / 'models' / 'revenue.sql').write_text(
        REVENUE.replace('sum(amount)', "sum({{ with_tax('amount') }})")
    )
    (project / 'macros' / 'with_tax.sql').write_text('{% macro with_tax(x) %}{{ x }}{% endmacro %}\n')
    commit(work, 'Add the shop', 'Ada', '2026-01-05T10:00:00+00:00')
    git(work, 'checkout', '-q', '-b', 'tax')
    (project / 'macros' / 'with_tax.sql').write_text(after)
    commit(work, 'Change the macro', 'Sam', '2026-02-01T10:00:00+00:00')
    bare = _publish(work, github)
    git(work, 'push', '-q', str(bare), 'tax:refs/pull/7/head')
    assert main(['--no-color', '-q', 'review', PULL]) == 0
    assert capsys.readouterr().out.splitlines()[0] == 'Konstruct: no business number changes meaning.'


def test_the_base_branch_comes_from_the_api(
    tmp_path: Path, github: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A pull request into a branch other than the default one is compared with that branch."""
    work = _shop(tmp_path)
    git(work, 'branch', 'develop', 'main~1')
    bare = _publish(work, github)
    git(work, 'push', '-q', str(bare), 'tax:refs/pull/7/head')
    develop = git(work, 'rev-parse', 'develop').strip()
    asked: list[str] = []

    def api(path: str) -> Any:
        asked.append(path)
        return {'base': {'ref': 'develop', 'sha': develop}}

    monkeypatch.setattr(pull_request, '_api', api)
    assert main(['-q', 'review', PULL, '--json']) == 0
    assert asked == ['/repos/acme/shop/pulls/7']
    assert json.loads(capsys.readouterr().out)['base'] == develop


@pytest.mark.parametrize(
    ('ref', 'sha'),
    [
        ('main', '--upload-pack=touch {marker};git-upload-pack'),
        ('--upload-pack=touch {marker};git-upload-pack', '--upload-pack=touch {marker};git-upload-pack'),
        ('main', 'main'),
    ],
)
def test_the_api_cannot_pass_options_to_git(
    tmp_path: Path,
    github: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    ref: str,
    sha: str,
) -> None:
    """The base's commit is used only as a full hash, and its branch only after ``origin/``, so
    an answer that is not one cannot become an option to git, here one that runs a command."""
    _, fork = _served(tmp_path, github)
    marker = tmp_path / 'ran'
    answer = {'base': {'ref': ref.format(marker=marker), 'sha': sha.format(marker=marker)}}
    monkeypatch.setattr(pull_request, '_api', lambda path: answer)
    main(['-q', 'review', PULL, '--json'])
    out = capsys.readouterr().out
    assert not marker.exists()
    if ref == 'main':
        assert json.loads(out)['base'] == fork


def test_the_api_is_asked_with_the_token(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Any] = []

    class Response:
        def __enter__(self) -> Response:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def read(self, *args: object) -> bytes:
            return b'{"base": {"ref": "main", "sha": "%s"}}' % (b'a' * 40)

    def urlopen(request: Any, timeout: float) -> Response:
        seen.append(request)
        return Response()

    monkeypatch.setattr(urllib.request, 'urlopen', urlopen)
    monkeypatch.setenv('GITHUB_TOKEN', 'secret')
    assert pull_request._base_branch(PullRequest('acme', 'shop', 7)) == ('main', 'a' * 40)
    (request,) = seen
    assert request.full_url == 'https://api.github.com/repos/acme/shop/pulls/7'
    assert request.get_header('Authorization') == 'Bearer secret'
    monkeypatch.delenv('GITHUB_TOKEN')
    assert pull_request._base_branch(PullRequest('acme', 'shop', 7)) == ('main', 'a' * 40)
    assert seen[1].get_header('Authorization') is None


def test_only_the_dbt_project_is_checked_out(tmp_path: Path, github: Path) -> None:
    _served(tmp_path, github)
    with fetch(PullRequest('acme', 'shop', 7)) as fetched:
        assert fetched.project == 'analytics' and fetched.root.name == 'analytics'
        top = fetched.root.parent
        assert sorted(p.name for p in top.iterdir()) == ['.git', 'README.md', 'analytics']
        assert 'sum(amount * 1.2)' in (fetched.root / 'models' / 'revenue.sql').read_text()
        assert git(top, 'config', 'remote.origin.promisor').strip() == 'true'
    assert not top.exists()


@pytest.mark.parametrize(
    ('args', 'message'),
    [
        (['acme/nothing#7'], 'acme/nothing could not be read: it is private or does not exist'),
        (['acme/shop#8'], 'acme/shop has no pull request 8'),
        ([PULL, '--project-dir', 'elsewhere'], 'acme/shop#7 has no dbt_project.yml in elsewhere'),
        # The review takes about 0.5 s, and up to twice that with every core busy, as with
        # pytest-xdist: the time it is given leaves room for that.
        ([PULL, '--max-size', '1', '--timeout', '5'], None),
    ],
)
def test_what_cannot_be_reviewed_is_said_plainly(
    tmp_path: Path,
    github: Path,
    capsys: pytest.CaptureFixture[str],
    args: list[str],
    message: str | None,
) -> None:
    _served(tmp_path, github)
    code = main(['-q', 'review', *args])
    err = capsys.readouterr().err.replace('\n  ', '; ')
    if message is None:
        assert code == 0  # a small repository fits
    else:
        assert code == 1 and message in err, err
    assert list((tmp_path / 'tmp').iterdir()) == []


def test_the_clone_is_bounded_in_size_and_time(tmp_path: Path, github: Path) -> None:
    _served(tmp_path, github)
    pull = PullRequest('acme', 'shop', 7)
    with (
        pytest.raises(FetchError, match=r'needs more than 0 MB to fetch; allow more with --max-size'),
        fetch(pull, max_size=0),
    ):
        pass
    with (
        pytest.raises(FetchError, match=r'took too long; allow more time with --timeout'),
        fetch(pull, timeout=0),
    ):
        pass
    assert list((tmp_path / 'tmp').iterdir()) == []


def test_a_pull_request_with_no_sql_or_no_dbt_project(
    tmp_path: Path, github: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    work = tmp_path / 'work'
    work.mkdir()
    git(work, 'init', '-q', '-b', 'main')
    (work / 'report.sql').write_text('select 1 as one\n')
    commit(work, 'Add a report', 'Ada', '2026-01-05T10:00:00+00:00')
    git(work, 'checkout', '-q', '-b', 'words')
    (work / 'README.md').write_text('Words.\n')
    commit(work, 'Add words', 'Sam', '2026-02-01T10:00:00+00:00')
    git(work, 'checkout', '-q', '-b', 'sql', 'main')
    (work / 'report.sql').write_text('select 2 as one\n')
    commit(work, 'Change the report', 'Sam', '2026-02-01T10:00:00+00:00')
    bare = _publish(work, github, 'acme/docs')
    git(work, 'push', '-q', str(bare), 'words:refs/pull/1/head', 'sql:refs/pull/2/head')
    assert main(['-q', 'review', 'acme/docs#2']) == 1
    assert 'acme/docs#2 has no dbt project: no dbt_project.yml at its head' in capsys.readouterr().err
    (work / 'dbt_project.yml').write_text(PROJECT)
    commit(work, 'Make it a dbt project', 'Sam', '2026-02-02T10:00:00+00:00')
    git(work, 'push', '-q', '-f', str(bare), 'sql:refs/pull/2/head')
    git(work, 'checkout', '-q', 'main')
    (work / 'dbt_project.yml').write_text(PROJECT)
    commit(work, 'Make it a dbt project', 'Sam', '2026-02-02T10:00:00+00:00')
    git(work, 'checkout', '-q', '-B', 'words', 'main')
    (work / 'README.md').write_text('Words.\n')
    commit(work, 'Add words', 'Sam', '2026-02-03T10:00:00+00:00')
    git(work, 'push', '-q', '-f', str(bare), 'main:main', 'words:refs/pull/1/head')
    assert main(['-q', 'review', 'acme/docs#1']) == 1
    assert (
        'acme/docs#1 changes no SQL file or dbt_project.yml, so no business number can change meaning'
        in capsys.readouterr().err
    )


def test_the_project_whose_sql_changes_most_is_reviewed() -> None:
    pull = PullRequest('acme', 'shop', 7)
    projects = ['.', 'a', 'a/b', 'c']
    changed = ['a/b/models/x.sql', 'a/b/models/y.sql', 'c/models/z.sql', 'docs/readme.md']
    assert choose(projects, changed, None, pull) == ('a/b', ['c'])
    assert choose(projects, changed, 'c/', pull) == ('c', ['a/b'])
    assert choose(projects, ['top.sql'], None, pull) == ('.', [])
    assert choose(['a'], ['a/dbt_packages/p/models/x.sql', 'a/models/m.sql'], None, pull) == ('a', [])
    with pytest.raises(FetchError, match='changes no SQL file of the dbt project in a'):
        choose(projects, changed, 'a', pull)
    with pytest.raises(FetchError, match='changes no SQL file of a dbt project; its dbt projects are in a'):
        choose(['a'], ['b/x.sql'], None, pull)


@pytest.mark.parametrize(
    ('args', 'message'),
    [
        (
            ['not a pull request'],
            'is not a pull request; give https://github.com/OWNER/REPO/pull/N or OWNER/REPO#N',
        ),
        (
            [PULL, '--base', 'main'],
            'acme/shop#7 names its own repository, base and head, and is never trusted',
        ),
        ([PULL, '--head', 'x', '--trust-config'], 'drop --head and --trust-config'),
        (['-C', 'somewhere', PULL], 'drop -C'),
        ([PULL, '--max-size', '0'], '--max-size must be more than 0'),
        (['--project-dir', 'x'], '--project-dir is for a pull request on GitHub; give its URL'),
        (['--timeout', '5'], '--timeout is for a pull request on GitHub; give its URL'),
    ],
)
def test_options_that_do_not_go_with_a_pull_request(
    capsys: pytest.CaptureFixture[str], args: list[str], message: str
) -> None:
    assert main(['-q', 'review', *args]) == 2
    assert message in capsys.readouterr().err.replace('\n  ', '; ')

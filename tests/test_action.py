"""The GitHub Action's own steps, run as the runner runs them with ``konstruct`` and ``gh`` stood in
for: what the meaning review runs on, which warehouses it refuses, and the one comment per pull
request, posted only when there is something to say and updated in place on each push."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]

pytestmark = pytest.mark.skipif(shutil.which('bash') is None or shutil.which('jq') is None, reason='needs jq')


def _step(name: str) -> dict[str, Any]:
    action = yaml.safe_load((ROOT / 'action.yml').read_text(encoding='utf-8'))
    step: dict[str, Any] = next(s for s in action['runs']['steps'] if s.get('name') == name)
    return step


FAKE_KONSTRUCT = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$LOG"
json=""
while [ $# -gt 0 ]; do
  if [ "$1" = "--json-file" ]; then json="$2"; fi
  shift
done
printf '%s' "$REVIEW_JSON" > "$json"
echo "**Konstruct:** the review"
"""

FAKE_GH = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$LOG"
if [ "$2" = "user" ]; then
  [ -n "$LOGIN" ] || exit 1  # the workflow's own token reads no user
  printf '%s\\n' "$LOGIN"
  exit 0
fi
if [ "$2" = "--method" ]; then exit 0; fi
filter=""
while [ $# -gt 0 ]; do
  if [ "$1" = "--jq" ]; then filter="$2"; fi
  shift
done
printf '%s' "$COMMENTS" | jq -r "$filter"
"""


def _bin(tmp_path: Path) -> Path:
    directory = tmp_path / 'bin'
    directory.mkdir()
    for name, text in (('konstruct', FAKE_KONSTRUCT), ('gh', FAKE_GH)):
        (directory / name).write_text(text)
        (directory / name).chmod(0o755)
    return directory


def _run(
    step: str, tmp_path: Path, env: dict[str, str], cwd: Path | None = None
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    log = tmp_path / 'log.txt'
    temp = tmp_path / 'runner'
    temp.mkdir(exist_ok=True)
    commands = tmp_path / 'bin' if (tmp_path / 'bin').exists() else _bin(tmp_path)
    full = {
        'PATH': f'{commands}{os.pathsep}{os.environ["PATH"]}',
        'LOG': str(log),
        'RUNNER_TEMP': str(temp),
        'GITHUB_OUTPUT': str(tmp_path / 'output.txt'),
        'GITHUB_STEP_SUMMARY': str(tmp_path / 'summary.md'),
        **env,
    }
    script = _step(step)['run']
    done = subprocess.run(
        ['bash', '-e', '-o', 'pipefail', '-c', script],
        env=full,
        cwd=cwd or tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    return done, log.read_text().splitlines() if log.exists() else []


REVIEW = {
    'quiet': False,
    'changes': [
        {'name': 'Revenue', 'departs': True, 'declared': True},
        {'name': 'Orders', 'departs': False, 'declared': False},
    ],
}
REVIEW_ENV = {
    'INPUT_BASE': '',
    'BASE_REF': 'main',
    'EFFECT': 'seeds',
    'EFFECT_WAREHOUSE': '',
    'TRUSTED': 'false',
    'EVENT': 'pull_request',
    'HEAD_REPO': 'acme/data',
    'REPO': 'acme/data',
    'REVIEW_JSON': json.dumps(REVIEW),
}


def test_the_data_effect_runs_on_the_seeds_when_asked(tmp_path: Path) -> None:
    done, log = _run('Review the meaning', tmp_path, REVIEW_ENV)
    assert done.returncode == 0, done.stderr
    (call,) = log
    assert call.startswith('verify --effect --base origin/main --seeds --format markdown --json-file ')
    outputs = (tmp_path / 'output.txt').read_text()
    assert 'meaning=2\n' in outputs and 'departs=1\n' in outputs and 'declared=1\n' in outputs
    assert '**Konstruct:** the review' in (tmp_path / 'summary.md').read_text()


@pytest.mark.parametrize(
    ('effect', 'expected'),
    [
        ('none', 'review --base origin/main --format markdown'),
        ('', 'review --base origin/main --format markdown'),
        (
            'sample.duckdb',
            'verify --effect --base origin/main --warehouse {root}/sample.duckdb --format markdown',
        ),
    ],
)
def test_what_the_data_effect_runs_on(tmp_path: Path, effect: str, expected: str) -> None:
    (tmp_path / 'sample.duckdb').write_bytes(b'')
    done, log = _run('Review the meaning', tmp_path, {**REVIEW_ENV, 'EFFECT': effect})
    assert done.returncode == 0, done.stderr
    assert log[0].startswith(expected.format(root=tmp_path.resolve()))


@pytest.mark.parametrize(
    'effect',
    ['snowflake', 'postgresql://user:secret@host/db', 'missing.duckdb', 'link.duckdb', '../outside.duckdb'],
)
def test_effect_takes_only_the_seeds_or_a_sample_in_the_workspace(tmp_path: Path, effect: str) -> None:
    """A warehouse reached with secrets is never ``effect``, which has no trust check: only
    ``effect-warehouse`` names one."""
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    (tmp_path / 'outside.duckdb').write_bytes(b'')
    (workspace / 'link.duckdb').symlink_to(tmp_path / 'outside.duckdb')
    env = {**REVIEW_ENV, 'EFFECT': effect, 'GITHUB_WORKSPACE': str(workspace)}
    done, log = _run('Review the meaning', tmp_path, env, cwd=workspace)
    assert done.returncode == 1 and log == []
    assert 'effect must be seeds, none or a DuckDB file inside the workspace' in done.stdout


def test_without_a_base_the_review_runs_no_sql(tmp_path: Path) -> None:
    done, log = _run('Review the meaning', tmp_path, {**REVIEW_ENV, 'BASE_REF': ''})
    assert done.returncode == 0, done.stderr
    assert log[0].startswith('review --format markdown')


def test_a_warehouse_with_secrets_needs_the_explicit_input(tmp_path: Path) -> None:
    done, log = _run('Review the meaning', tmp_path, {**REVIEW_ENV, 'EFFECT_WAREHOUSE': 'snowflake'})
    assert done.returncode == 1 and log == []
    assert 'effect-warehouse needs trusted-warehouse: true' in done.stdout


@pytest.mark.parametrize(
    ('event', 'head'),
    [
        ('pull_request', 'someone/fork'),
        ('pull_request', ''),
        ('pull_request_target', 'acme/data'),
        ('workflow_run', ''),
        ('issue_comment', ''),
        ('repository_dispatch', ''),
    ],
)
def test_a_warehouse_with_secrets_is_never_used_for_a_fork(tmp_path: Path, event: str, head: str) -> None:
    env = {
        **REVIEW_ENV,
        'EFFECT_WAREHOUSE': 'snowflake',
        'TRUSTED': 'true',
        'EVENT': event,
        'HEAD_REPO': head,
    }
    done, log = _run('Review the meaning', tmp_path, env)
    assert done.returncode == 1 and log == []
    assert 'effect-warehouse is used only on push, workflow_dispatch and merge_group runs' in done.stdout


@pytest.mark.parametrize('event', ['pull_request', 'push', 'workflow_dispatch', 'merge_group'])
def test_a_trusted_branch_may_use_the_warehouse(tmp_path: Path, event: str) -> None:
    env = {**REVIEW_ENV, 'EFFECT_WAREHOUSE': 'snowflake', 'TRUSTED': 'true', 'EVENT': event}
    done, log = _run('Review the meaning', tmp_path, env)
    assert done.returncode == 0, done.stderr
    assert log[0].startswith('verify --effect --base origin/main --warehouse snowflake ')


def test_a_review_that_fails_leaves_the_column_level_review(tmp_path: Path) -> None:
    """A review that cannot run does not fail a check the column-level review passed: the comment
    says so and shows that review."""
    (tmp_path / 'bin').mkdir()
    (tmp_path / 'bin' / 'konstruct').write_text(
        '#!/usr/bin/env bash\necho "konstruct: error: no graph"\nexit 2\n'
    )
    (tmp_path / 'bin' / 'konstruct').chmod(0o755)
    (tmp_path / 'report.md').write_text('### Konstruct: 1 column added.\n')
    done, _ = _run('Review the meaning', tmp_path, {**REVIEW_ENV, 'REPORT': str(tmp_path / 'report.md')})
    assert done.returncode == 0, done.stderr
    assert '::warning::konstruct review failed (exit status 2)' in done.stdout
    comment = (tmp_path / 'runner' / 'konstruct-review.md').read_text()
    assert comment.startswith('**Konstruct could not review what this change does to business numbers**')
    assert '### Konstruct: 1 column added.' in comment
    assert json.loads((tmp_path / 'runner' / 'konstruct-review.json').read_text())['quiet'] is False
    assert 'meaning=0\n' in (tmp_path / 'output.txt').read_text()


def _comments(*found: tuple[int, str, str]) -> str:
    return json.dumps([{'id': i, 'user': {'login': who}, 'body': body} for i, who, body in found])


MARKER = '<!-- konstruct-lineage-review -->'
OURS = _comments((42, 'github-actions[bot]', f'{MARKER}\n\nold'))


def _comment(
    tmp_path: Path,
    *,
    quiet: bool,
    existing: str = '[]',
    gate: str = '',
    login: str = '',
    text: str = '### Konstruct: 1 business number changes meaning.\n',
    failed: bool = False,
    run: str = '',
) -> list[str]:
    tmp_path.mkdir(exist_ok=True)
    (tmp_path / 'review.md').write_text(text)
    (tmp_path / 'review.json').write_text(
        json.dumps({'quiet': quiet, **({'failed': True} if failed else {})})
    )
    (tmp_path / 'gate.md').write_text('**Gate failed: 1 finding.**\n')
    env = {
        'GH_TOKEN': 'token',
        'COMMENT': str(tmp_path / 'review.md'),
        'REVIEW': str(tmp_path / 'review.json'),
        'GATE': gate,
        'GATE_REPORT': str(tmp_path / 'gate.md'),
        'PR': '7',
        'REPO': 'acme/data',
        'COMMENTS': existing,
        'LOGIN': login,
        'GITHUB_SERVER_URL': 'https://github.com',
        'GITHUB_RUN_ID': run,
    }
    done, log = _run('Comment on the pull request', tmp_path, env)
    assert done.returncode == 0, done.stderr
    return log


def test_the_first_review_with_something_to_say_posts_one_comment(tmp_path: Path) -> None:
    log = _comment(tmp_path, quiet=False)
    calls = [line for line in log if line.startswith('api ')]
    assert calls[0] == 'api user --jq .login'
    assert calls[1].startswith('api repos/acme/data/issues/7/comments --paginate')
    assert calls[2].startswith('api --method POST repos/acme/data/issues/7/comments -f body=')
    assert MARKER in calls[2]


def test_a_new_push_updates_the_comment_in_place(tmp_path: Path) -> None:
    log = _comment(tmp_path, quiet=False, existing=OURS)
    assert [line.split(' -f ')[0] for line in log if '--method' in line] == [
        'api --method PATCH repos/acme/data/issues/comments/42'
    ]


def test_nothing_to_say_posts_no_comment(tmp_path: Path) -> None:
    log = _comment(tmp_path, quiet=True)
    assert not any('--method' in line for line in log)


def test_nothing_to_say_after_a_comment_updates_it(tmp_path: Path) -> None:
    log = _comment(tmp_path, quiet=True, existing=OURS)
    assert any(line.startswith('api --method PATCH repos/acme/data/issues/comments/42') for line in log)
    assert not any('Gate failed' in line for line in log)


def test_a_failed_gate_is_always_in_the_comment(tmp_path: Path) -> None:
    log = _comment(tmp_path, quiet=True, gate='failed')
    posted = '\n'.join(log)
    assert '--method POST' in posted and 'Gate failed: 1 finding.' in posted


def test_only_a_comment_this_token_wrote_is_updated(tmp_path: Path) -> None:
    """Anyone can start a comment with the marker: the one updated is this token's own, the
    first it wrote, and a comment someone else wrote is never edited."""
    found = _comments(
        (7, 'mallory', f'{MARKER}\n\nmine'),
        (8, 'konstruct-bot', f'{MARKER}\n\nours'),
        (9, 'konstruct-bot', f'{MARKER}\n\nlater'),
    )
    log = _comment(tmp_path, quiet=False, existing=found, login='konstruct-bot')
    edits = [line.split(' -f ')[0] for line in log if '--method' in line]
    assert edits == ['api --method PATCH repos/acme/data/issues/comments/8']
    log = _comment(tmp_path / 'again', quiet=False, existing=_comments((7, 'mallory', f'{MARKER}\n\nmine')))
    assert [line.split(' -f ')[0] for line in log if '--method' in line] == [
        'api --method POST repos/acme/data/issues/7/comments'
    ]


@pytest.mark.parametrize('workflow', ['action.yml', 'docs/examples/pull-request.yml'])
def test_neither_the_action_nor_the_example_runs_dbt(workflow: str) -> None:
    """A pull request's macros are its author's code: neither workflow installs or runs dbt, and
    each builds with ``--no-dbt``, so the models are read from their files by the sandbox."""
    data = yaml.safe_load((ROOT / workflow).read_text(encoding='utf-8'))
    steps = data['runs']['steps'] if 'runs' in data else data['jobs']['diff']['steps']
    commands = '\n'.join(str(s.get('run') or '') for s in steps)
    lines = [line.strip() for line in commands.splitlines()]
    assert not [line for line in lines if line.startswith('dbt ') or 'dbt-core' in line or 'dbt-' in line]
    built = data['inputs']['build-args']['default'] if 'inputs' in data else commands
    assert '--no-dbt' in built


def test_the_comment_with_the_gate_fits_a_github_comment(tmp_path: Path) -> None:
    log = _comment(tmp_path, quiet=False, gate='failed', text='x' * 60_000 + '\n')
    body = '\n'.join(log).split('--method POST', 1)[1]
    assert len(body) < 65_536 and 'Gate failed' in body
    log = _comment(tmp_path / 'long', quiet=False, gate='failed', text='y\n' * 40_000)
    body = '\n'.join(log).split('--method POST', 1)[1]
    assert len(body) < 65_536 and 'Gate failed' in body


def test_a_long_review_is_cut_short_and_points_to_the_job_summary(tmp_path: Path) -> None:
    """A reviewer reads a short comment: past about 10 KB, the review is cut at a paragraph, a
    collapsed section the cut leaves open is closed, the gate's findings still follow, and the
    last line points to the job summary, which holds the whole review."""
    paragraphs = '\n\n'.join(f'paragraph {i} ' + 'w' * 300 for i in range(100))
    text = f'### Konstruct: n\n\n<details><summary>For engineers</summary>\n\n{paragraphs}\n\n</details>\n'
    log = _comment(tmp_path, quiet=False, gate='failed', text=text, run='42')
    body = '\n'.join(log).split('--method POST', 1)[1]
    assert 9_000 < len(body) < 10_500
    head, _, note = body.rpartition('<sub>The rest is in the [job summary]')
    assert note.startswith('(https://github.com/acme/data/actions/runs/42).</sub>')
    assert head.count('<details>') == head.count('</details>') and 'Gate failed: 1 finding.' in head
    assert head.split('\n\n</details>')[0].rstrip().endswith('w' * 300)
    short = _comment(tmp_path / 'short', quiet=False, text='### Konstruct: n\n\nshort\n')
    assert 'job summary' not in '\n'.join(short)


def test_a_failed_review_shows_the_gate_once(tmp_path: Path) -> None:
    """A review that failed shows the column-level report, which holds the gate's already."""
    log = _comment(
        tmp_path, quiet=False, gate='failed', text='report\n\n**Gate failed: 1 finding.**\n', failed=True
    )
    body = '\n'.join(log).split('--method POST', 1)[1]
    assert body.count('Gate failed: 1 finding.') == 1


def test_a_review_that_exits_with_an_error_is_a_failed_review(tmp_path: Path) -> None:
    """Its JSON may be written before it fails: the exit status says whether it ran."""
    (tmp_path / 'bin').mkdir()
    (tmp_path / 'bin' / 'konstruct').write_text(
        '#!/usr/bin/env bash\nfor a; do [ "$p" = --json-file ] && echo \'{"quiet": true, "changes": []}\' > "$a"; p="$a"; done\n'
        'echo half; exit 1\n'
    )
    (tmp_path / 'bin' / 'konstruct').chmod(0o755)
    (tmp_path / 'report.md').write_text('### Konstruct: 1 column added.\n')
    done, _ = _run('Review the meaning', tmp_path, {**REVIEW_ENV, 'REPORT': str(tmp_path / 'report.md')})
    assert done.returncode == 0, done.stderr
    assert '::warning::konstruct review failed (exit status 1)' in done.stdout
    assert json.loads((tmp_path / 'runner' / 'konstruct-review.json').read_text())['failed'] is True


@pytest.mark.parametrize(('read', 'unknown'), [(True, '1'), (False, '0')])
def test_a_changed_model_something_reads_that_is_unread_at_the_head_fails_the_check(
    tmp_path: Path, read: bool, unknown: str
) -> None:
    """``fail-on-breaking`` fails on a changed model the head cannot be read at only when something
    reads it, as ``konstruct diff --fail-on-breaking`` and the gate do."""
    diff = {
        'summary': 'Row logic changed in 1 relation.',
        'breaking': [],
        'relations': [{'relation': 'leaf', 'unread': {'head': 'column lineage failed'}, 'read': read}],
    }
    done, _ = _run('Compare with the base', tmp_path, {'INPUT_BASE': 'main', 'REVIEW_JSON': json.dumps(diff)})
    assert done.returncode == 0, done.stderr
    outputs = (tmp_path / 'output.txt').read_text()
    assert 'breaking=0\n' in outputs and f'unknown={unknown}\n' in outputs
    assert "steps.diff.outputs.unknown != '0'" in _step('Fail on breaking changes')['if']


def test_a_comment_cut_short_closes_the_section_it_cuts(tmp_path: Path) -> None:
    """Past what a comment holds, the comment is cut at a line, and a collapsed section the cut
    leaves open is closed, so the note after it is not hidden inside the section."""
    text = '### Konstruct: n\n\n<details><summary>many</summary>\n\n' + 'a long line of the section\n' * 4_000
    log = _comment(tmp_path, quiet=False, gate='', text=text)
    body = '\n'.join(log).split('--method POST', 1)[1]
    head, _, note = body.rpartition('<sub>The rest is in the job summary')
    assert len(body) < 10_500 and note
    assert head.rstrip().endswith('a long line of the section\n\n</details>')
    assert head.count('<details>') == head.count('</details>')


def test_the_data_effect_is_left_out_by_default() -> None:
    """The seeds rarely hold the rows a change moves (one of 18 seeded pull requests in a study),
    so the Action reviews without a data effect unless `effect` asks for one."""
    action = yaml.safe_load((ROOT / 'action.yml').read_text(encoding='utf-8'))
    assert action['inputs']['effect']['default'] == 'none'

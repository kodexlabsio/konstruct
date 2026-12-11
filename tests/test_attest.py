"""The attest ledger: run records written by ask and crew from replayed runs, the ledger built and
signed from them, its measures against a plain computation, drift after a definition changes,
sampling, verification without the data, and the files, edits and paths it refuses."""

from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import stat
from collections.abc import Callable
from pathlib import Path
from typing import Any

import anyio
import pytest
from mcp import Client

from konstruct import Project, _core
from konstruct.analysis import attest
from konstruct.analysis.attest import AttestError
from konstruct.interfaces.ask import ask
from konstruct.interfaces.claude import Limits, Replay
from konstruct.interfaces.cli import main
from konstruct.interfaces.crew import crew_ask
from konstruct.interfaces.crew_bus import Budget
from konstruct.interfaces.mcp_server import UNTRUSTED_CONTENT, build_server

from .conftest import git_commit_all

MODEL = 'claude-opus-5-5'
CREW_SHOP = Path(__file__).parent / 'fixtures' / 'crew_shop'
KEY_A, KEY_B = '11' * 32, '22' * 32
PUBLIC_A = 'd04ab232742bb4ab3a1368bd4615e4e6d0224ab71a016baf8520a332c9778737'
"""The ed25519 public key of KEY_A (RFC 8032), computed apart from Konstruct."""
PUBLIC_B = 'a09aa5f47a6759802ff955f8dc2d2a14a5c99d23be97f864127ff9383455a4f0'
SEED = 'the audit committee, 2027'
"""A sampler's seed: its own text, at least 16 bytes."""
TODAY = dt.datetime.now(dt.UTC).date()
FROM, TO = str(TODAY - dt.timedelta(days=1)), str(TODAY + dt.timedelta(days=1))


def use(id: str, name: str, given: dict[str, Any]) -> dict[str, Any]:
    return {'type': 'tool_use', 'id': id, 'name': name, 'input': given}


def turn(*blocks: dict[str, Any], stop: str = 'tool_use') -> dict[str, Any]:
    return {
        'content': list(blocks),
        'stop_reason': stop,
        'model': MODEL,
        'usage': {'input_tokens': 1000, 'output_tokens': 100},
    }


def said(value: str) -> dict[str, Any]:
    return turn({'type': 'text', 'text': value}, stop='end_turn')


REVENUE = use(
    'a1',
    'run_metric_query',
    {'sql': 'select sum(revenue) as revenue from main.monthly_revenue', 'purpose': 'revenue in total'},
)


def investigation() -> list[dict[str, Any]]:
    """The crew's run of tests/test_crew.py: the Analyst writes one claim from a computed result and
    one with a number typed by hand; the Auditor passes the first, the guard strikes the second."""
    return [
        turn(use('l1', 'delegate', {'role': 'analyst', 'task': 'Compute revenue and explain it.'})),
        turn(REVENUE),
        said(
            '- Revenue was {{r1}} in total, read from `monthly_revenue.revenue`.\n- Revenue was 2,400 last year.'
        ),
        turn(use('v1', 'verdict', {'claim': 'c1', 'verdict': 'pass', 'reason': 'r1 is the governed metric'})),
        said('Checked.'),
        said('# Revenue\n\n[Analyst] Revenue was {{r1}} in total, by its governed definition.'),
        turn(use('v2', 'verdict', {'claim': 'c3', 'verdict': 'pass', 'reason': 'r1 states it'})),
        said('Checked.'),
    ]


@pytest.fixture(scope='session')
def crew_repository(tmp_path_factory: pytest.TempPathFactory) -> Path:
    project = tmp_path_factory.mktemp('attest') / 'crew_shop'
    shutil.copytree(CREW_SHOP, project)
    git_commit_all(project)
    return project


@pytest.fixture
def runs(crew_repository: Path, tmp_path: Path) -> Path:
    """The crew shop, built, after three replayed runs: a crew run, an ask answered from a computed
    result, and an ask whose hand-written number the guard refused twice. Each wrote its run
    record."""
    root = tmp_path / 'crew_shop'
    shutil.copytree(crew_repository, root, symlinks=True)
    project = Project(root)
    project.build(run_dbt=False, warehouses=False)
    crew = crew_ask(project, 'What was revenue?', client=Replay(investigation()), budget=Budget(rounds=0))
    assert crew.status == 'briefed'
    answered = ask(
        project,
        'What was revenue?',
        client=Replay([turn(REVENUE), said('Revenue was £{{r1 | number:2}} in total.')]),
    )
    assert answered.verified
    refused = ask(
        project,
        'What was revenue?',
        client=Replay([turn(REVENUE), said('Revenue was £2,400.'), said('Revenue was £2,400.')]),
        limits=Limits(rounds=1),
    )
    assert not refused.verified and refused.refused
    (root / 'a.key').write_text(KEY_A + '\n')
    (root / 'b.key').write_text(KEY_B + '\n')
    return root


def records(root: Path) -> list[Path]:
    return sorted((root / 'konstruct-out' / 'runs').iterdir())


def run(capsys: pytest.CaptureFixture[str], root: Path, *args: str) -> tuple[int, str, str]:
    code = main(['--no-color', 'attest', *args, '-C', str(root)])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def ran(capsys: pytest.CaptureFixture[str], root: Path, *args: str) -> dict[str, Any]:
    code, out, err = run(capsys, root, *args, '--json')
    assert code == 0, err
    data: dict[str, Any] = json.loads(out)
    return data


def signed(capsys: pytest.CaptureFixture[str], root: Path) -> Path:
    ran(capsys, root, 'build', '--from', FROM, '--to', TO, '--sign-key', str(root / 'a.key'))
    return root / 'konstruct-out' / 'attest' / 'ledger.json'


def plain(kind: str, receipt: dict[str, Any]) -> dict[str, int]:
    """A run's measures computed apart from the core, from what its receipt says: each number once
    by what it computes (the reference without its format, and whether that format is a
    percentage), each refused number once, each claim once by its id."""
    results = {r['id']: r for r in receipt.get('results') or []}

    def money(rid: str) -> bool:
        definitions = results[rid].get('definitions') or []
        return any(d.get('unit') == 'currency' or d.get('currency') for d in definitions)

    counts = dict.fromkeys(('stated', 'traced', 'refused', 'accepted', 'rejected', 'stake'), 0)
    numbers: set[tuple[str, bool]] = set()
    refused: set[str] = set()

    def number(item: dict[str, Any]) -> None:
        expression, _, shown = item['reference'].partition('|')
        identity = (expression.strip().lower(), shown.split(':')[0].strip() in ('percent', 'pct'))
        if identity in numbers:
            return
        numbers.add(identity)
        counts['stated'] += 1
        ids = item.get('results') or []
        if not ids or any(i not in results for i in ids):
            return
        counts['traced'] += 1
        if not identity[1] and any(money(i) for i in ids):
            counts['stake'] += round(abs(item['value']) * 100)

    if kind == 'ask':
        for item in receipt['numbers']:
            number(item)
        refused |= {r['text'].strip() for r in receipt['refused']}
    elif kind == 'crew':
        claims = {
            c['id']: c for c in receipt['briefing'] + [c for r in receipt['reports'] for c in r['claims']]
        }
        for claim in claims.values():
            for item in claim['numbers']:
                number(item)
            refused |= {
                r[len('[not verified: ') :].split(']')[0].strip()
                for r in claim.get('reasons') or []
                if r.startswith('[not verified: ') and '] is not a number Konstruct computed' in r
            }
            counts['accepted'] += claim['status'] == 'passed'
            counts['rejected'] += claim['status'] == 'struck'
    counts['stated'] += len(refused)
    counts['refused'] += len(refused)
    return counts


def cents(total: int) -> str:
    return f'{total // 100}.{total % 100:02d}'


# Run records


def test_each_run_writes_a_private_record_that_seals_its_receipt(runs: Path) -> None:
    found = records(runs)
    assert [p.name.split('-')[1] for p in found] == ['crew', 'ask', 'ask']
    assert stat.S_IMODE(found[0].parent.stat().st_mode) == 0o700
    for path in found:
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        data = json.loads(path.read_text())
        assert list(data) == ['format', 'format_version', 'kind', 'issued', 'open', 'sealed', 'run', 'digest']
        assert data['format'] == 'konstruct-run' and data['format_version'] == 1
    # The receipt is the one the run wrote, and each definition it cites carries its digest then.
    ask_json = json.loads((runs / 'konstruct-out' / 'ask.json').read_text())
    assert json.loads(found[-1].read_text())['run'] == ask_json
    [definition] = ask_json['results'][0]['definitions']
    assert definition['fact'].startswith('term:') and len(definition['digest']) == 64


def test_a_run_given_another_output_folder_records_itself_there(runs: Path, tmp_path: Path) -> None:
    elsewhere = tmp_path / 'elsewhere'
    elsewhere.mkdir()
    before = records(runs)
    ask(
        Project(runs),
        'What was revenue?',
        client=Replay([turn(REVENUE), said('Revenue was £{{r1 | number:2}} in total.')]),
        out=elsewhere,
    )
    assert records(runs) == before
    [record] = (elsewhere / 'runs').iterdir()
    assert json.loads(record.read_text())['run'] == json.loads((elsewhere / 'ask.json').read_text())


def test_a_secret_in_a_run_is_taken_out_of_its_record(runs: Path) -> None:
    secret = 'sk-ant-api03-abcdefghijklmnopqrstuvwxyz'
    path = ask(
        Project(runs),
        f'What was revenue? My key is {secret}',
        client=Replay([turn(REVENUE), said('Revenue was £{{r1 | number:2}} in total.')]),
    )
    assert path.verified
    record = records(runs)[-1].read_text()
    assert secret not in record and '[REDACTED]' in record
    assert json.loads(record)['kind'] == 'ask'


def test_a_record_that_cannot_be_written_does_not_stop_the_run(
    runs: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = runs / 'konstruct-out' / 'runs'
    elsewhere = tmp_path / 'elsewhere'
    shutil.move(folder, elsewhere)
    folder.symlink_to(elsewhere)
    before = sorted(elsewhere.iterdir())
    answered = ask(
        Project(runs),
        'What was revenue?',
        client=Replay([turn(REVENUE), said('Revenue was £{{r1 | number:2}} in total.')]),
    )
    assert answered.verified and (runs / 'konstruct-out' / 'ask.json').is_file()
    assert sorted(elsewhere.iterdir()) == before
    assert 'konstruct: no run record was written' in capsys.readouterr().err
    # The folder of runs is made readable by its owner alone, whatever its mode was.
    opened = tmp_path / 'open'
    (opened / 'runs').mkdir(parents=True)
    (opened / 'runs').chmod(0o755)
    receipt = json.loads((runs / 'konstruct-out' / 'ask.json').read_text())
    written = attest.record_run(opened, 'ask', receipt)
    assert written and stat.S_IMODE((opened / 'runs').stat().st_mode) == 0o700


# The ledger


def test_a_period_of_runs_is_measured_signed_and_verified(
    runs: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ledger = ran(capsys, runs, 'build', '--from', FROM, '--to', TO, '--sign-key', str(runs / 'a.key'))
    assert ledger['signed'] and ledger['public_key'] == PUBLIC_A
    assert (ledger['found'], ledger['included'], ledger['outside'], ledger['excluded']) == (3, 3, 0, [])
    # Each run's measures are those a plain computation reads from its receipt.
    expected = {}
    for path in records(runs):
        data = json.loads(path.read_text())
        expected[data['issued']] = plain(data['kind'], data['run'])
    for item in ledger['runs']:
        want = expected[item['issued']]
        assert {k: item[k] for k in want if k != 'stake'} == {k: v for k, v in want.items() if k != 'stake'}
        assert item['stake'] == cents(want['stake'])
    totals = ledger['totals']
    for name in ('stated', 'traced', 'refused', 'accepted', 'rejected'):
        assert totals[name] == sum(e[name] for e in expected.values()), name
    assert totals['stake'] == cents(sum(e['stake'] for e in expected.values()))
    # The replayed runs reach every measure: a struck claim, refusals and money at stake.
    assert totals['rejected'] >= 1 and totals['refused'] >= 2 and totals['stake'] != '0.00'
    assert (ledger['totals']['ask'], ledger['totals']['crew'], ledger['totals']['agent']) == (2, 1, 0)
    assert ledger['rates']['traced'] == f'{totals["traced"] / totals["stated"]:.4f}'
    assert (
        ledger['rates']['rejected'] == f'{totals["rejected"] / (totals["accepted"] + totals["rejected"]):.4f}'
    )
    assert ledger['drift_checked'] and ledger['drift'] == []
    assert {d['name'] for r in ledger['runs'] for d in r['definitions']} == {'Revenue'}
    written = runs / 'konstruct-out' / 'attest' / 'ledger.json'
    assert written.is_file() and ledger['file'] == str(written)
    # Anyone checks it with the public key; with the records, every leaf again.
    code, out, _ = run(capsys, runs, 'verify', str(written), '--public-key', PUBLIC_A)
    assert code == 0 and 'the ledger holds' in out
    checked = ran(
        capsys,
        runs,
        'verify',
        str(written),
        '--public-key',
        PUBLIC_A,
        '--receipts',
        str(records(runs)[0].parent),
    )
    assert checked['trusted'] and {c['name'] for c in checked['checks']} >= {
        'form',
        'count',
        'totals',
        'root',
        'created',
        'drift',
        'id',
        'signature',
        'signer',
        'receipts',
        'complete',
        'excluded',
    }
    assert all(c['ok'] for c in checked['checks'])


def test_without_a_key_the_ledger_is_measured_and_nothing_is_written(
    runs: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ledger = ran(capsys, runs, 'build', '--from', FROM, '--to', TO)
    assert not ledger['signed'] and ledger['included'] == 3
    assert not (runs / 'konstruct-out' / 'attest').exists()
    code, out, _ = run(capsys, runs, 'build', '--from', FROM, '--to', TO)
    assert code == 0 and 'Not written' in out


def test_runs_outside_the_period_are_counted_and_left_out(
    runs: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    earlier = str(TODAY - dt.timedelta(days=30))
    ledger = ran(capsys, runs, 'build', '--from', earlier, '--to', earlier)
    assert (ledger['found'], ledger['outside'], ledger['included']) == (3, 3, 0)
    assert ledger['rates'] == {'traced': None, 'refused': None, 'rejected': None}


def test_a_period_that_begins_after_the_ledger_is_made_is_refused(
    runs: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    later = str(TODAY + dt.timedelta(days=2))
    code, _, err = run(capsys, runs, 'build', '--from', later, '--to', later)
    assert code == 2 and 'after the ledger is made' in err
    with pytest.raises(TypeError):
        _core.attest_build([str(runs)], later, later, created='2027-01-01T00:00:00.000000Z')  # type: ignore[call-arg]


def test_a_tampered_or_unreadable_record_is_left_out_with_the_reason(
    runs: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    first, second, _ = records(runs)
    text = second.read_text()
    second.write_text(text.replace('"status":"verified"', '"status":"refused"', 1))
    assert second.read_text() != text
    (first.parent / 'garbage.json').write_text('{"format": "konstruct-run",')
    (first.parent / 'notes.txt').write_text('not a record')
    ledger = ran(capsys, runs, 'build', '--from', FROM, '--to', TO)
    assert (ledger['found'], ledger['included']) == (4, 2)
    reasons = {e['file']: e['reason'] for e in ledger['excluded']}
    assert reasons == {second.name: 'malformed', 'garbage.json': 'malformed'}
    code, out, _ = run(capsys, runs, 'build', '--from', FROM, '--to', TO)
    assert code == 0
    assert 'not a run record Konstruct wrote, or changed since it was written' in out
    assert all(e['sha256'] is None or len(e['sha256']) == 64 for e in ledger['excluded'])


def test_a_record_found_twice_is_counted_once(runs: Path, capsys: pytest.CaptureFixture[str]) -> None:
    first = records(runs)[0]
    shutil.copy(first, first.parent / 'copy.json')
    ledger = ran(capsys, runs, 'build', '--from', FROM, '--to', TO)
    assert (ledger['found'], ledger['included']) == (4, 3)
    [excluded] = ledger['excluded']
    assert excluded['reason'] == 'duplicate'


def _lines(path: Path) -> list[str]:
    return path.read_text().split('\n')


def _runs(lines: list[str]) -> list[int]:
    return [i for i, line in enumerate(lines) if line.lstrip().startswith('{"issued":')]


def _swap_runs(lines: list[str]) -> list[str]:
    at = _runs(lines)
    lines[at[0]], lines[at[1]] = lines[at[1]], lines[at[0]]
    return lines


def _remove_run(lines: list[str]) -> list[str]:
    del lines[_runs(lines)[0]]
    return lines


def _change_total(lines: list[str]) -> list[str]:
    at = next(i for i, line in enumerate(lines) if line.lstrip().startswith('"totals"'))
    lines[at] = lines[at].replace('"rejected": 1,', '"rejected": 0,')
    # The rates are written from the totals, so a total changed alone is not in Konstruct's form.
    lines[at + 1] = lines[at + 1].replace('"rejected": "0.3333"', '"rejected": "0.0000"')
    return lines


def _change_run(lines: list[str]) -> list[str]:
    at = _runs(lines)[0]
    lines[at] = lines[at].replace('"refused": ', '"refused": 9', 1)
    return lines


def _pretty(lines: list[str]) -> list[str]:
    return json.dumps(json.loads('\n'.join(lines)), indent=2).split('\n')


@pytest.mark.parametrize(
    ('edit', 'failed'),
    [
        (_change_total, {'totals', 'root', 'id'}),
        (_remove_run, {'count', 'root'}),
        (_swap_runs, {'count', 'root'}),
        (_change_run, {'totals', 'root'}),
        (_pretty, {'form'}),
    ],
    ids=['changed total', 'removed run', 'reordered runs', 'changed run', 'another form'],
)
def test_a_changed_ledger_does_not_hold(
    runs: Path,
    capsys: pytest.CaptureFixture[str],
    edit: Callable[[list[str]], list[str]],
    failed: set[str],
) -> None:
    ledger = signed(capsys, runs)
    ledger.write_text('\n'.join(edit(_lines(ledger))))
    code, out, err = run(capsys, runs, 'verify', str(ledger), '--public-key', PUBLIC_A, '--json')
    assert code == 1, err
    checks = {c['name']: c['ok'] for c in json.loads(out)['checks']}
    assert {name for name, ok in checks.items() if not ok} >= failed


def test_another_key_is_refused_and_an_unpinned_ledger_exits_3(
    runs: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ledger = signed(capsys, runs)
    code, out, _ = run(capsys, runs, 'verify', str(ledger), '--public-key', PUBLIC_B, '--json')
    assert code == 1
    assert {c['name'] for c in json.loads(out)['checks'] if not c['ok']} == {'signer'}
    code, out, _ = run(capsys, runs, 'verify', str(ledger))
    assert code == 3 and 'no --public-key pins who signed it' in out
    code, _, _ = run(capsys, runs, 'verify', str(ledger), '--allow-unpinned')
    assert code == 0
    # Signed by another key, the ledger itself holds, but not as the key pinned.
    ran(
        capsys,
        runs,
        'build',
        '--from',
        FROM,
        '--to',
        TO,
        '--sign-key',
        str(runs / 'b.key'),
        '-o',
        str(runs / 'b.json'),
    )
    code, out, _ = run(capsys, runs, 'verify', str(runs / 'b.json'), '--public-key', PUBLIC_A, '--json')
    assert code == 1
    assert {c['name'] for c in json.loads(out)['checks'] if not c['ok']} == {'signer'}
    code, _, _ = run(capsys, runs, 'verify', str(runs / 'b.json'), '--public-key', PUBLIC_B)
    assert code == 0


def test_a_record_missing_from_the_ledger_is_found_with_the_records(
    runs: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ledger = signed(capsys, runs)
    folder = records(runs)[0].parent
    kept = runs / 'kept'
    kept.mkdir()
    shutil.move(records(runs)[-1], kept)
    smaller = runs / 'smaller.json'
    ran(
        capsys,
        runs,
        'build',
        '--from',
        FROM,
        '--to',
        TO,
        '--sign-key',
        str(runs / 'a.key'),
        '-o',
        str(smaller),
    )
    shutil.move(next(kept.iterdir()), folder)
    # The smaller ledger holds alone; checked against every record of the period, it does not.
    code, _, _ = run(capsys, runs, 'verify', str(smaller), '--public-key', PUBLIC_A)
    assert code == 0
    code, out, _ = run(
        capsys, runs, 'verify', str(smaller), '--public-key', PUBLIC_A, '--receipts', str(folder), '--json'
    )
    assert code == 1
    assert {c['name'] for c in json.loads(out)['checks'] if not c['ok']} == {'complete'}
    code, _, _ = run(capsys, runs, 'verify', str(ledger), '--public-key', PUBLIC_A, '--receipts', str(folder))
    assert code == 0


def test_runs_that_rest_on_a_changed_definition_are_reported(
    runs: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ledger = signed(capsys, runs)
    definitions = runs / 'definitions.yml'
    definitions.write_text(
        definitions.read_text().replace(
            'Settled payments on orders that were not cancelled', 'Settled payments on every order'
        )
    )
    Project(runs).build(run_dbt=False, warehouses=False)
    built = ran(capsys, runs, 'build', '--from', FROM, '--to', TO)
    citing = [r['index'] for r in built['runs'] if r['definitions']]
    assert citing and sorted({d['run'] for d in built['drift']}) == citing
    assert {d['definition'] for d in built['drift']} == {'Revenue'}
    assert all(d['then'] != d['now'] and d['now'] for d in built['drift'])
    # The signed ledger was made before the change: it holds, and verify reports the drift now.
    checked = ran(capsys, runs, 'verify', str(ledger), '--public-key', PUBLIC_A)
    assert checked['head']['drift'] == []
    assert sorted({d['run'] for d in checked['drift_now']}) == citing
    code, out, _ = run(capsys, runs, 'verify', str(ledger), '--public-key', PUBLIC_A)
    assert code == 0 and 'Now, runs resting on a definition changed since: 2.' in out


# Samples


def test_a_sample_is_reproducible_and_checked_alone(runs: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ledger = signed(capsys, runs)
    out_a, out_b = runs / 'sample-a.json', runs / 'sample-b.json'
    for target in (out_a, out_b):
        ran(capsys, runs, 'sample', str(ledger), '--size', '4', '--seed', SEED, '-o', str(target))
    assert out_a.read_bytes() == out_b.read_bytes()
    drawn = json.loads(out_a.read_text())
    # By value, only runs with money at stake can be drawn.
    assert {item['index'] for item in drawn['items']} <= {
        i for i, r in enumerate(json.loads(ledger.read_text())['runs']) if r['stake'] != '0.00'
    }
    shutil.rmtree(records(runs)[0].parent)
    checked = ran(
        capsys, runs, 'verify', str(out_a), '--public-key', PUBLIC_A, '--seed', SEED, '--ledger', str(ledger)
    )
    assert checked['kind'] == 'sample' and checked['trusted']
    assert {'seed', 'ledger'} <= {c['name'] for c in checked['checks']}


def test_a_uniform_sample_opens_each_run_drawn(runs: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ledger = signed(capsys, runs)
    drawn = ran(capsys, runs, 'sample', str(ledger), '--size', '2', '--by', 'uniform', '--seed', SEED)
    assert drawn['selection'] == 'uniform' and len(drawn['items']) == 2 and not drawn['full']
    written = runs / 'konstruct-out' / 'attest' / 'sample.json'
    checked = ran(capsys, runs, 'verify', str(written), '--public-key', PUBLIC_A)
    assert checked['trusted'] and len(checked['runs']) == 2


@pytest.mark.parametrize(
    'edit',
    [
        lambda d: d.update(seed=d['seed'][:-2] + ('00' if d['seed'][-2:] != '00' else '01')),
        lambda d: d['items'][0].update(open=d['items'][1]['open']),
        lambda d: d['items'][0]['path'].pop(),
        lambda d: d['items'].pop(),
    ],
    ids=['another seed', 'another measured part', 'a shorter path', 'a run dropped'],
)
def test_a_changed_sample_does_not_hold(
    runs: Path, capsys: pytest.CaptureFixture[str], edit: Callable[[dict[str, Any]], Any]
) -> None:
    ledger = signed(capsys, runs)
    ran(capsys, runs, 'sample', str(ledger), '--size', '2', '--by', 'uniform', '--seed', SEED)
    written = runs / 'konstruct-out' / 'attest' / 'sample.json'
    data = json.loads(written.read_text())
    edit(data)
    written.write_text(json.dumps(data, separators=(',', ':')) + '\n')
    code, _, _ = run(capsys, runs, 'verify', str(written), '--public-key', PUBLIC_A)
    assert code == 1


def test_a_sample_is_checked_against_the_seed_and_the_ledger_it_was_drawn_from(
    runs: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ledger = signed(capsys, runs)
    other = runs / 'other.json'
    ran(
        capsys, runs, 'build', '--from', FROM, '--to', TO, '--sign-key', str(runs / 'b.key'), '-o', str(other)
    )
    ran(capsys, runs, 'sample', str(ledger), '--size', '2', '--by', 'uniform', '--seed', SEED)
    written = str(runs / 'konstruct-out' / 'attest' / 'sample.json')
    for args, failed in (
        (['--seed', 'another committee, 2027'], {'seed'}),
        (['--ledger', str(other)], {'ledger'}),
        (['--seed', SEED, '--ledger', str(ledger)], set()),
    ):
        code, out, _ = run(capsys, runs, 'verify', written, '--public-key', PUBLIC_A, '--json', *args)
        assert {c['name'] for c in json.loads(out)['checks'] if not c['ok']} == failed
        assert code == (1 if failed else 0)


def test_a_sample_needs_a_seed_of_sixteen_bytes(runs: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ledger = signed(capsys, runs)
    with pytest.raises(SystemExit) as raised:
        run(capsys, runs, 'sample', str(ledger), '--size', '2')
    assert raised.value.code == 2
    code, _, err = run(capsys, runs, 'sample', str(ledger), '--size', '2', '--seed', 'committee')
    assert code == 2 and '16' in err
    with pytest.raises(AttestError):
        Project(runs).attest_sample(ledger, 2, seed='short')


def test_a_sample_opens_the_measured_part_and_the_whole_run_only_when_asked(
    runs: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ledger = signed(capsys, runs)
    written = runs / 'konstruct-out' / 'attest' / 'sample.json'
    drawn = ran(capsys, runs, 'sample', str(ledger), '--size', '3', '--by', 'uniform', '--seed', SEED)
    assert not drawn['full'] and 'What was revenue' not in written.read_text()
    assert all(item['record'] is None for item in json.loads(written.read_text())['items'])
    assert ran(capsys, runs, 'verify', str(written), '--public-key', PUBLIC_A)['trusted']
    drawn = ran(
        capsys, runs, 'sample', str(ledger), '--size', '3', '--by', 'uniform', '--seed', SEED, '--full'
    )
    assert drawn['full'] and 'What was revenue' not in written.read_text()
    assert all(item['record'] for item in json.loads(written.read_text())['items'])
    assert ran(capsys, runs, 'verify', str(written), '--public-key', PUBLIC_A)['trusted']


# Hostile files


def test_a_link_a_device_a_pipe_and_an_oversized_record_are_left_out(
    runs: Path, capsys: pytest.CaptureFixture[str], tmp_path_factory: pytest.TempPathFactory
) -> None:
    folder = records(runs)[0].parent
    outside = tmp_path_factory.mktemp('outside')
    shutil.copy(records(runs)[0], outside / 'r.json')
    (folder / 'linked.json').symlink_to(outside / 'r.json')
    (folder / 'zero.json').symlink_to('/dev/zero')
    os.mkfifo(folder / 'pipe.json')
    with (folder / 'large.json').open('wb') as big:
        big.truncate(_core.ATTEST_MAX_RECORD_BYTES + 1)
    ledger = ran(capsys, runs, 'build', '--from', FROM, '--to', TO, '--deadline', '20')
    assert (ledger['found'], ledger['included']) == (7, 3)
    reasons = {e['file']: e['reason'] for e in ledger['excluded']}
    assert reasons == {
        'linked.json': 'link',
        'zero.json': 'link',
        'pipe.json': 'not_regular',
        'large.json': 'too_large',
    }
    # A record named directly that is a link, or a device, is refused whole.
    code, _, err = run(
        capsys, runs, 'build', '--from', FROM, '--to', TO, '--receipts', str(folder / 'zero.json')
    )
    assert code == 1 and 'is a link' in err
    with pytest.raises(AttestError):
        attest.verify('/dev/zero')


def test_a_ledger_that_is_a_link_or_too_large_is_refused(
    runs: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ledger = signed(capsys, runs)
    (runs / 'linked.json').symlink_to(ledger)
    with pytest.raises(AttestError) as refused:
        attest.verify(runs / 'linked.json', public_key=PUBLIC_A)
    assert 'link' in str(refused.value)
    code, _, err = run(capsys, runs, 'verify', str(runs / 'linked.json'), '--public-key', PUBLIC_A)
    assert code == 1 and 'link' in err
    with (runs / 'large.json').open('wb') as big:
        big.truncate(2**30 + 1)
    code, _, err = run(capsys, runs, 'verify', str(runs / 'large.json'), '--public-key', PUBLIC_A)
    assert code == 1 and 'at most 1073741824 are read' in err


def test_usage_errors_exit_2(runs: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, _, err = run(capsys, runs, 'build', '--from', '2026-13-01', '--to', TO)
    assert code == 2 and 'YYYY-MM-DD' in err
    code, _, err = run(
        capsys, runs, 'build', '--from', FROM, '--to', TO, '--sign-key', str(runs / 'none.key')
    )
    assert code == 2
    code, _, err = run(capsys, runs, 'verify', str(runs / 'none.json'), '--public-key', 'not a key')
    assert code == 2
    code, _, err = run(capsys, runs, 'build', '--from', TO, '--to', FROM)
    assert code == 2 and 'after it ends' in err


# The Python API and the MCP tools


def test_project_methods_build_verify_and_sample(runs: Path) -> None:
    project = Project(runs)
    built = project.attest_build(FROM, TO, sign_key=runs / 'a.key')
    assert built.file and built.head['included'] == 3 and 'Signed ledger written' in str(built)
    checked = project.attest_verify(built.file, public_key=PUBLIC_A)
    assert checked.trusted and 'the ledger holds' in checked.text()
    assert not hasattr(checked, 'complete')
    drawn = project.attest_sample(built.file, 2, selection='uniform', seed=SEED)
    assert len(drawn.items) == 2
    assert project.attest_verify(drawn.file, public_key=PUBLIC_A, seed=SEED, ledger=built.file).trusted


def test_the_mcp_tools_measure_and_verify_inside_the_project_only(
    runs: Path, capsys: pytest.CaptureFixture[str], tmp_path_factory: pytest.TempPathFactory
) -> None:
    ledger = signed(capsys, runs)
    outside = tmp_path_factory.mktemp('outside')
    shutil.copy(ledger, outside / 'ledger.json')
    shutil.copytree(records(runs)[0].parent, outside / 'runs')
    (runs / 'away').symlink_to(outside / 'runs')
    shutil.move(records(runs)[0], runs / 'konstruct-out' / 'moved.json')

    async def main() -> list[Any]:
        async with Client(build_server(runs)) as client:
            calls: list[tuple[str, dict[str, Any]]] = [
                ('attest_build', {'start': FROM, 'end': TO, 'receipts': [str(outside / 'runs')]}),
                ('attest_build', {'start': FROM, 'end': TO, 'receipts': ['away']}),
                ('attest_verify', {'file': str(outside / 'ledger.json')}),
                ('attest_verify', {'file': '../' + outside.name + '/ledger.json'}),
                ('attest_verify', {'file': 'konstruct-out/attest/ledger.json', 'receipts': ['away']}),
                ('attest_build', {'start': FROM, 'end': TO}),
                ('attest_verify', {'file': 'konstruct-out/attest/ledger.json', 'public_key': PUBLIC_A}),
                ('attest_build', {'start': 'yesterday', 'end': TO}),
            ]
            return [await client.call_tool(name, arguments) for name, arguments in calls]

    *refused, built, verified, wrong = anyio.run(main)
    for result in refused:
        assert result.is_error and 'outside the project' in result.content[0].text
    assert built.structured_content['included'] == 2
    assert built.structured_content['untrusted_content'] == UNTRUSTED_CONTENT
    assert not built.structured_content['signed']
    assert verified.structured_content['trusted'] is True
    assert verified.structured_content['file'] == 'konstruct-out/attest/ledger.json'
    assert wrong.is_error and UNTRUSTED_CONTENT in wrong.content[0].text
    for result in (built, verified, wrong):
        assert str(runs) not in json.dumps(result.structured_content) + result.content[0].text


def test_the_mcp_tool_reads_the_projects_runs_only_inside_it(
    runs: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    folder = runs / 'konstruct-out' / 'runs'
    outside = tmp_path_factory.mktemp('outside') / 'runs'
    shutil.move(folder, outside)
    folder.symlink_to(outside)

    async def main() -> Any:
        async with Client(build_server(runs)) as client:
            return await client.call_tool('attest_build', {'start': FROM, 'end': TO})

    result = anyio.run(main)
    assert result.is_error and 'outside the project' in result.content[0].text

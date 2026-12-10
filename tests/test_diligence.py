"""``konstruct diligence``: a subscription company's KPIs packed from its own code and warehouse,
proven and signed, then checked by the counterparty without the data, with every change a company
or a third party could make to the pack found and named; the deviations from the standard
definitions caught; the handshake against the counterparty's records end to end; and the agent's
path over a recorded conversation."""

from __future__ import annotations

import csv
import hashlib
import json
import re
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import duckdb
import pytest

from konstruct import Project
from konstruct.analysis import diligence
from konstruct.analysis.proofs import ProofError
from konstruct.interfaces.claude import Replay
from konstruct.interfaces.cli import main
from tests.diligence_company import FIXTURE, load

KEY = '07' * 32
MODEL = 'claude-opus-5-5'


def git(root: Path, *args: str) -> None:
    subprocess.run(
        [
            'git',
            '-c',
            'commit.gpgsign=false',
            '-c',
            'user.name=Test',
            '-c',
            'user.email=t@example.com',
            *args,
        ],
        cwd=root,
        check=True,
        capture_output=True,
    )


@pytest.fixture(scope='module')
def built(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    """The company's project, built once, with its signing key beside it."""
    root = tmp_path_factory.mktemp('company') / 'company'
    shutil.copytree(FIXTURE, root)
    load(root / 'company.duckdb')
    git(root, 'init', '-q')
    git(root, 'add', '-A')
    git(root, 'commit', '-q', '-m', 'init')
    Project(root).build()
    (root.parent / 'company.key').write_text(KEY)
    yield root
    shutil.rmtree(root.parent, ignore_errors=True)


@pytest.fixture(scope='module')
def packed(built: Path) -> diligence.Packed:
    return Project(built).diligence_pack(as_of='2026-09-30', count=3, sign_key=built.parent / 'company.key')


@pytest.fixture
def copy(packed: diligence.Packed, built: Path, tmp_path: Path) -> Path:
    """The counterparty's copy of the pack: what the company sent, and nothing else."""
    target = tmp_path / 'received'
    shutil.copytree(built / packed.directory, target)
    return target


def verdicts(result: diligence.Verified) -> dict[str, str]:
    return {k['key']: k['verdict'] for k in result.kpis}


def edit(path: Path, change: Any) -> None:
    data = json.loads(path.read_text())
    change(data)
    path.write_text(json.dumps(data))


def test_the_pack_holds_proofs_and_no_rows(packed: diligence.Packed, built: Path) -> None:
    pack = built / packed.directory
    assert packed.signed and packed.mapped == 7
    assert sorted(p.name for p in pack.iterdir()) == ['pack.html', 'pack.json', 'pack.md', 'proofs']
    assert not list(pack.rglob('*.kdata'))
    assert list((built / packed.private).glob('*.kdata'))
    document = json.loads((pack / 'pack.json').read_text())
    assert document['format'] == 'konstruct-diligence-pack' and document['format_version'] == 1
    arr = next(k for k in document['kpis'] if k['key'] == 'arr')
    assert arr['metric']['governed'] and arr['metric']['name'] == 'Annual recurring revenue'
    assert [f['period'] for f in arr['figures']] == ['2026-07-01', '2026-08-01', '2026-09-01']
    assert arr['binding']['charge']['values'] == {
        'recurring': 'subscription',
        'one_off': 'one_off',
        'services': 'services',
    }
    # The figure is what the company's SQL gives.
    con = duckdb.connect(str(built / 'company.duckdb'), read_only=True)
    try:
        (expected,) = con.execute(
            "select sum(amount) * 12 from raw.invoice_lines where period = date '2026-09-01'"
        ).fetchone()  # type: ignore[misc]
    finally:
        con.close()
    assert float(arr['figures'][-1]['value']) == float(expected)
    # Every figure in the page and the Markdown links to its proof, definition, deviation and lineage.
    markdown = (pack / 'pack.md').read_text()
    page = (pack / 'pack.html').read_text()
    for figure in arr['figures']:
        assert f']({figure["proof"]})' in markdown and f'href="{figure["proof"]}"' in page
    for anchor in ('arr-definition', 'arr-deviation', 'arr-lineage'):
        assert f'id="{anchor}"' in page and f'(#{anchor})' in markdown
    assert '\u2014' not in markdown + page and '\u2013' not in markdown + page


def test_the_counterparty_verifies_every_kpi_and_sees_the_deviations(copy: Path) -> None:
    result = diligence.verify(copy, accept=['nested'])
    assert result.ok, result.text()
    assert result.headline == (
        'All 7 requested KPIs are proved, 2 of them by a definition that departs from the standard one.'
    )
    assert verdicts(result) == {
        'arr': 'verified_with_deviation',
        'nrr': 'verified',
        'grr': 'verified_with_deviation',
        'logo_churn': 'verified',
        'gross_margin': 'verified',
        'revenue': 'verified',
        'revenue_concentration': 'verified',
    }
    arr = next(k for k in result.kpis if k['key'] == 'arr')
    differs = [s for s in arr['deviations']['scenarios'] if s['status'] == 'differs']
    assert [s['id'] for s in differs] == ['one_off_charge', 'services_charge']
    assert 'yours counts it (giving 12000); the standard leaves it out' in differs[0]['detail']
    grr = next(k for k in result.kpis if k['key'] == 'grr')
    assert [s['id'] for s in grr['deviations']['scenarios'] if s['status'] == 'differs'] == ['downgrade']
    # What a proof cannot recompute is failed unless the counterparty accepts it, and named when it does.
    strict = diligence.verify(copy)
    assert verdicts(strict)['revenue_concentration'] == 'failed'
    assert 'Not proved: Revenue concentration (failed).' in strict.headline
    assert result.accepted_unchecked


def test_a_changed_number_in_the_pack_breaks_its_id(copy: Path) -> None:
    edit(copy / 'pack.json', lambda d: d['kpis'][0]['figures'][-1].update(value='9999999'))
    result = diligence.verify(copy, accept=['nested'])
    assert not result.ok
    assert result.headline.startswith('The pack fails its own checks (the pack was changed after it was made')


def test_a_changed_definition_is_found(copy: Path) -> None:
    proof = next((copy / 'proofs').glob('arr-2026-09-01.kproof'))
    composed = 'SUM(company.raw.invoice_lines.amount) * 13'
    digest = hashlib.blake2b(b'konstruct-formula\0' + composed.encode(), digest_size=32).hexdigest()
    # A definition changed in step with its digest, so the proof's own structure still holds.
    edit(proof, lambda d: d['formula'].update(composed=composed, digest=f'blake2b-256:{digest}'))
    result = diligence.verify(copy, accept=['nested'])
    arr = next(k for k in result.kpis if k['key'] == 'arr')
    assert arr['verdict'] == 'failed'
    problems = ' '.join(arr['problems'])
    assert 'the definition changed: the formula the proof of 2026-09-01 states is not the one' in problems
    assert 'it was changed after it was made' in problems
    assert 'the result is $0 * 12 but the composed formula gives $0 * 13' in problems
    assert 'Not proved: Annual recurring revenue (failed).' in result.headline


def test_a_changed_row_is_found_by_the_sample(
    copy: Path, packed: diligence.Packed, built: Path, tmp_path: Path
) -> None:
    asked = diligence.verify(copy, accept=['nested'], sample=200, seed='ab' * 32)
    assert len(asked.requests) == 21
    requests = tmp_path / 'requests'
    requests.mkdir()
    for request in asked.requests:
        shutil.copy(request, requests)
    # The company cannot open from changed rows: they no longer hash to the root it committed to.
    private = tmp_path / 'private'
    shutil.copytree(built / packed.private, private)
    data = private / 'arr-2026-09-01.kdata'
    lines = data.read_text().splitlines()
    row = next(i for i, line in enumerate(lines) if '"subscription"' in line)
    lines[row] = lines[row].replace('"subscription"', '"Subscription"', 1)
    data.write_text('\n'.join(lines) + '\n')
    with pytest.raises(ProofError, match='its leaves hash to a different root'):
        Project(built).diligence_open(requests, private)
    # So it answers from its own rows, then changes one row of ARR in the answer it sends.
    Project(built).diligence_open(requests, built / packed.private)
    answer = requests / 'arr-2026-09-01.kopen'
    text = answer.read_text()
    changed = re.sub(r'("amount": *)(\d+)', lambda m: f'{m.group(1)}{int(m.group(2)) + 1}', text, count=1)
    assert changed != text
    answer.write_text(changed)
    result = diligence.verify(copy, accept=['nested'], data=requests)
    arr = next(k for k in result.kpis if k['key'] == 'arr')
    assert arr['verdict'] == 'failed'
    assert any('2026-09-01 fails its audit' in p for p in arr['problems'])
    assert verdicts(result)['nrr'] == 'verified'


def test_a_missing_kpi_and_a_missing_proof(built: Path, tmp_path: Path) -> None:
    request = tmp_path / 'request.yml'
    request.write_text(
        'kpis:\n  - ARR\n  - name: Burn multiple\n    question: How much is burned per unit of new ARR?\n'
    )
    out = tmp_path / 'pack'
    Project(built).diligence_pack(
        request=request, as_of='2026-09-30', count=2, sign_key=built.parent / 'company.key', out=out
    )
    result = diligence.verify(out)
    assert verdicts(result) == {'arr': 'verified_with_deviation', 'burn_multiple': 'missing'}
    assert result.headline == (
        '1 of 2 requested KPIs are proved, 1 of them by a definition that departs from the standard '
        'one. Not proved: Burn multiple (missing).'
    )
    (out / 'proofs' / 'arr-2026-09-01.kproof').unlink()
    gone = diligence.verify(out)
    assert any('is not in the pack' in p for p in gone.kpis[0]['problems'])


def test_an_unsigned_pack_fails_unless_allowed(built: Path, tmp_path: Path) -> None:
    out = tmp_path / 'unsigned'
    request = {'kpis': ['nrr']}
    Project(built).diligence_pack(request=request, as_of='2026-09-30', count=1, out=out)
    result = diligence.verify(out)
    assert not result.ok
    assert 'the pack is not signed, so nothing shows who made it' in result.headline
    allowed = diligence.verify(out, allow_unsigned=True)
    assert allowed.ok and allowed.checks[2]['status'] == 'skip'
    other = diligence.verify(out, public_key='ab' * 32)
    assert not other.ok


def test_the_signer_is_held_to_the_key_given(copy: Path) -> None:
    from konstruct import _core

    public = json.loads((copy / 'pack.json').read_text())['signature']['public_key']
    assert diligence.verify(copy, public_key=public, accept=['nested']).ok
    wrong = diligence.verify(copy, public_key='ab' * 32, accept=['nested'])
    assert not wrong.ok
    assert _core.diligence_verify('{}', '{}', '{}')  # a hostile pack is a report, not a crash


def test_periods() -> None:
    assert diligence.periods('2026-09-30', 'monthly', 3) == ['2026-07-01', '2026-08-01', '2026-09-01']
    assert diligence.periods('2026-08-15', 'quarterly', 2) == ['2026-03-01', '2026-06-01']
    assert diligence.periods('2026-12-31', 'quarterly', 1) == ['2026-12-01']
    with pytest.raises(diligence.DiligenceError):
        diligence.periods('2026-09-30', 'weekly')
    with pytest.raises(diligence.DiligenceError):
        diligence.periods('not a date')


def test_quarterly_packs_stocks_and_reports_flows_at_another_grain(built: Path, tmp_path: Path) -> None:
    out = tmp_path / 'quarterly'
    packed = Project(built).diligence_pack(
        request={'kpis': ['ARR', 'Gross margin']}, as_of='2026-09-30', periods='quarterly', count=2, out=out
    )
    status = {k['key']: k['status'] for k in packed.kpis}
    assert status == {'arr': 'mapped', 'gross_margin': 'missing'}
    assert [f['period'] for f in packed.kpis[0]['figures']] == ['2026-06-01', '2026-09-01']
    assert 'computed per month' in packed.kpis[1]['reason']


def test_the_customers_are_checked_against_the_counterparty_s_records(
    built: Path,
    packed: diligence.Packed,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    con = duckdb.connect(str(built / 'company.duckdb'), read_only=True)
    try:
        top = con.execute('select email, revenue from main.top_customers').fetchall()
    finally:
        con.close()
    records = tmp_path / 'ledger.csv'
    with records.open('w', newline='') as handle:
        writer = csv.writer(handle)
        writer.writerow(['email', 'paid'])
        for email, revenue in top[:8]:
            writer.writerow([email.upper(), revenue])
        for other in range(40):
            writer.writerow([f'someone{other}@elsewhere.example', 100])
    monkeypatch.chdir(tmp_path)
    company = ['-C', str(built)]
    assert (
        main(
            [
                *company,
                'diligence',
                'match',
                'offer',
                '--table',
                'main.top_customers',
                '--column',
                'email',
                '--warehouse',
                str(built / 'company.duckdb'),
                '--state',
                'company.state',
                '--pad',
                '10',
                '--min-overlap',
                '3',
                '-o',
                'offer.kh',
            ]
        )
        == 0
    )
    assert (
        main(
            [
                'diligence',
                'match',
                'answer',
                'offer.kh',
                '--file',
                str(records),
                '--column',
                'email',
                '--sum-column',
                'paid',
                '--state',
                'lender.state',
                '--min-overlap',
                '3',
                '-o',
                'answer.kh',
            ]
        )
        == 0
    )
    assert (
        main(['diligence', 'match', 'finish', 'answer.kh', '--state', 'company.state', '-o', 'receipt.kh'])
        == 0
    )
    capsys.readouterr()
    assert (
        main(
            [
                'diligence',
                'match',
                'finish',
                'receipt.kh',
                '--state',
                'lender.state',
                '--pack',
                str(built / packed.directory),
                '--json',
            ]
        )
        == 0
    )
    found = json.loads(capsys.readouterr().out)
    assert found['count'] == 8
    expected = sum(float(r) for _, r in top[:8])
    assert float(found['total']) == pytest.approx(expected)
    revenue = float(found['revenue'])
    assert found['share'] == pytest.approx(expected / revenue)
    assert found['period'] == '2026-09-01'


def test_the_command_line(built: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out = tmp_path / 'cli-pack'
    key = built.parent / 'company.key'
    assert (
        main(
            [
                '-C',
                str(built),
                'diligence',
                'pack',
                '--no-model',
                '--as-of',
                '2026-09-30',
                '--count',
                '1',
                '--sign-key',
                str(key),
                '-o',
                str(out),
                '--json',
            ]
        )
        == 0
    )
    document = json.loads(capsys.readouterr().out)
    assert document['format_version'] == 1 and document['signed']
    assert main(['diligence', 'verify', str(out)]) == 1
    printed = capsys.readouterr().out
    assert printed.startswith('6 of 7 requested KPIs are proved')
    assert main(['diligence', 'verify', str(out), '--accept', 'nested', '--json']) == 0
    assert json.loads(capsys.readouterr().out)['ok'] is True


def use(id: str, name: str, given: dict[str, Any]) -> dict[str, Any]:
    return {'type': 'tool_use', 'id': id, 'name': name, 'input': given}


def turn(*blocks: dict[str, Any], stop: str = 'tool_use') -> dict[str, Any]:
    return {
        'content': list(blocks),
        'stop_reason': stop,
        'model': MODEL,
        'usage': {'input_tokens': 1000, 'output_tokens': 100},
    }


def said(text: str) -> dict[str, Any]:
    return turn({'type': 'text', 'text': text}, stop='end_turn')


def test_the_agent_maps_computes_and_writes_a_summary_the_guard_renders(built: Path, tmp_path: Path) -> None:
    client = Replay(
        [
            turn(use('t1', 'requested_kpis', {}), use('t2', 'kpi_candidates', {'kpi': 'arr'})),
            turn(
                use(
                    't3',
                    'map_kpi',
                    {
                        'kpi': 'arr',
                        'column': 'kpi_arr.arr',
                        'period_column': 'period',
                        'note': 'the governed ARR',
                    },
                ),
                use(
                    't4',
                    'map_kpi',
                    {'kpi': 'nrr', 'column': 'kpi_retention.net_revenue_retention', 'period_column': 'nope'},
                ),
                use('t5', 'report_missing', {'kpi': 'nrr', 'reason': 'not wanted in this test'}),
            ),
            turn(use('t6', 'compute_pack', {})),
            said('ARR was 1,252,092 in 2026-09.'),
            said('ARR was {{p1.arr[2]}} in 2026-09, counting one-off charges the standard leaves out.'),
        ]
    )
    out = tmp_path / 'agent-pack'
    packed = Project(built).diligence_pack(
        request={'kpis': ['ARR', 'NRR']}, as_of='2026-09-30', count=2, out=out, model=True, client=client
    )
    assert packed.agent is not None and packed.agent['status'] == 'verified'
    assert packed.summary is not None and packed.summary.startswith('ARR was 1,252,092 in 2026-09')
    # The bad period column came back as an error; the first summary's hand-written number was refused.
    errors = [c for c in packed.agent['calls'] if c['error']]
    assert [c['tool'] for c in errors] == ['map_kpi']
    assert 'answer guard refused' in json.dumps(client.requests[-1]['messages'][-1])
    document = json.loads((out / 'pack.json').read_text())
    assert document['summary'] == packed.summary
    assert {k['key']: k['status'] for k in document['kpis']} == {'arr': 'mapped', 'nrr': 'missing'}
    assert document['kpis'][0]['mapped_by'] == 'agent' and document['kpis'][0]['note'] == 'the governed ARR'
    request = client.requests[0]
    assert request['thinking'] == {'type': 'adaptive'} and request['tool_choice'] == {'type': 'auto'}
    assert all(t.get('eager_input_streaming') for t in request['tools'])
    checked = diligence.verify(out, allow_unsigned=True)
    assert checked.headline == (
        '1 of 2 requested KPIs are proved, 1 of them by a definition that departs from the standard one. '
        'Not proved: Net revenue retention (missing).'
    )


def test_the_mcp_tools_pack_and_verify(built: Path, tmp_path: Path) -> None:
    import anyio
    from mcp import Client

    from konstruct.interfaces.mcp_server import build_server

    root = tmp_path / 'company'
    shutil.copytree(built, root)

    async def call() -> tuple[Any, Any]:
        async with Client(build_server(root)) as client:
            made = await client.call_tool('diligence_pack', {'as_of': '2026-09-30', 'count': 1})
            pack = str(root / made.structured_content['directory'])
            return made, await client.call_tool('diligence_verify', {'pack': pack})

    made, checked = anyio.run(call)
    assert not made.is_error and made.structured_content['mapped'] == 7
    assert not made.structured_content['signed']
    result = checked.structured_content
    assert not checked.is_error and result['untrusted_content']
    # Without --accept, only a person can accept the nested proof of concentration.
    assert result['headline'].startswith('6 of 7 requested KPIs are proved, 2 of them by a definition')
    assert {c['name']: c['status'] for c in result['checks']}['signature'] == 'skip'


def test_a_folder_that_is_not_a_pack_is_left_alone(built: Path, tmp_path: Path) -> None:
    out = tmp_path / 'mine'
    (out / 'proofs').mkdir(parents=True)
    (out / 'proofs' / 'keep.txt').write_text('not a pack')
    with pytest.raises(diligence.DiligenceError, match='is not an earlier pack'):
        Project(built).diligence_pack(request={'kpis': ['ARR']}, as_of='2026-09-30', count=1, out=out)
    assert (out / 'proofs' / 'keep.txt').read_text() == 'not a pack'
    with pytest.raises(diligence.DiligenceError, match='must not be inside the pack'):
        Project(built).diligence_pack(as_of='2026-09-30', count=1, out=out, private=out / 'rows')

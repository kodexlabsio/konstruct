"""``konstruct assure``: an audit of a company's statement lines that anyone can check.

The company (``tests/assure_company.py``) has planted misstatements: a fictitious invoice, a revenue
entry after the period end, a duplicate entry, a round-amount manual entry at a weekend, and a
receipt the bank holds that the cash book does not. Each must be found, the opinion must follow from
the computed figures, and each change to the audit file must fail ``assure verify`` with a reason.
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
import shutil
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from konstruct import Project, _core
from konstruct.analysis import assure, handshake, proofs
from konstruct.interfaces.claude import Replay
from konstruct.interfaces.cli import main
from tests.assure_company import FIXTURE, ORDER, load

KEY = '07' * 32
FORGER = '0b' * 32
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


def company(base: Path, plant: bool) -> tuple[Path, dict[str, Any]]:
    root = base / 'company'
    shutil.copytree(FIXTURE, root)
    held = load(root / 'company.duckdb', plant=plant)
    git(root, 'init', '-q')
    git(root, 'add', '-A')
    git(root, 'commit', '-q', '-m', 'init')
    Project(root).build()
    (base / 'audit.key').write_text(KEY)
    (base / 'forger.key').write_text(FORGER)
    return root, held


def confirm(
    root: Path, folder: Path, line: str, items: list[tuple[str, str]], table: str, key: str, amount: str
) -> assure.Confirmation:
    """The counterparty's side and the auditor's: the counterparty offers its items as ``KEY:AMOUNT``,
    the auditor answers with the ledger's, and the counterparty's receipt tells the auditor the
    matched count and total."""
    folder.mkdir(parents=True, exist_ok=True)
    records = folder / f'{line}.csv'
    with records.open('w', newline='') as handle:
        writer = csv.writer(handle)
        writer.writerow(['key'])
        for item, value in items:
            writer.writerow([f'{item}:{float(value):.2f}'])
    handshake.start(
        handshake.Source(file=str(records), column='key'),
        entity='item',
        output=folder / f'{line}.offer.kh',
        state=folder / f'{line}.counterparty.state',
        sum='amount',
        normaliser='exact',
    )
    Project(root).assure_confirm(
        folder / f'{line}.offer.kh',
        table=table,
        key=key,
        amount=amount,
        output=folder / f'{line}.answer.kh',
        state=folder / f'{line}.auditor.state',
    )
    handshake.finish(
        folder / f'{line}.answer.kh',
        state=folder / f'{line}.counterparty.state',
        receipt=folder / f'{line}.receipt.kh',
    )
    total = f'{sum(float(v) for _, v in items):.2f}'
    return assure.Confirmation(folder / f'{line}.receipt.kh', folder / f'{line}.auditor.state', total)


@pytest.fixture(scope='module')
def planted(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[Path, dict[str, Any]]]:
    base = tmp_path_factory.mktemp('planted')
    yield company(base, plant=True)
    shutil.rmtree(base, ignore_errors=True)


@pytest.fixture(scope='module')
def audited(planted: tuple[Path, dict[str, Any]]) -> assure.Assured:
    root, held = planted
    folder = root.parent / 'confirmations'
    confirmations = {
        'cash_receipts': confirm(
            root, folder, 'cash_receipts', held['bank'], 'raw.cash_receipts', 'bank_ref', 'amount'
        ),
        'receivables': confirm(
            root, folder, 'receivables', held['balances'], 'raw.ar_ledger', 'customer_id', 'open_amount'
        ),
    }
    return Project(root).assure_run(
        period='FY2026', materiality=100_000, sign_key=root.parent / 'audit.key', confirmations=confirmations
    )


@pytest.fixture
def received(audited: assure.Assured, planted: tuple[Path, dict[str, Any]], tmp_path: Path) -> Path:
    """The checker's copy: the audit directory and nothing else."""
    target = tmp_path / 'received'
    shutil.copytree(planted[0] / audited.directory, target)
    return target


def failed(result: assure.Verified) -> dict[str, str]:
    return {c['name']: c['message'] for c in result.checks if c['status'] == 'fail'}


def edit(path: Path, change: Callable[[Any], None]) -> None:
    data = json.loads(path.read_text())
    change(data)
    path.write_text(json.dumps(data, indent=2))


# The planted issues


def test_every_line_is_proved_and_the_audit_holds_no_rows(
    audited: assure.Assured, planted: tuple[Path, Any]
) -> None:
    root = planted[0]
    assert {line['key']: line['status'] for line in audited.lines} == dict.fromkeys(
        ['revenue', 'receivables', 'deferred_revenue', 'cash_receipts', 'cost_of_sales'], 'proved'
    )
    assert all(line['governed'] for line in audited.lines)
    directory = root / audited.directory
    assert (directory / 'assure.json').is_file() and (directory / 'report.md').is_file()
    assert (directory / 'report.html').is_file()
    # The committed rows stay with the company; only openings of the sampled and flagged rows leave.
    assert not list(directory.rglob('*.kdata'))
    assert list((root / audited.private).rglob('*.kdata'))
    document = json.loads((directory / 'assure.json').read_text())
    assert document['format'] == 'konstruct-assure' and document['format_version'] == 1
    assert document['signature']['algorithm'] == 'ed25519'


def test_the_fictitious_invoice_is_found_by_the_sample(audited: assure.Assured) -> None:
    assert audited.sampling is not None
    unsupported = {(i['entry'], i['reason']) for i in audited.sampling['items'] if i['book'] != i['audited']}
    assert ('JE-INV-F001', 'customer C999 is not in the customer master') in unsupported
    # It is larger than the interval, so it is counted in full rather than projected.
    assert audited.sampling['evaluation']['top_stratum'] == '61234.56'
    sample = next(f for f in audited.findings if f['procedure'] == 'sample')
    assert [i['entry'] for i in sample['items']].count('JE-INV-F001') == 1


def test_the_journal_tests_find_each_planted_entry(audited: assure.Assured) -> None:
    assert audited.journal is not None
    flagged = {f['procedure']: f for f in audited.findings}
    entries = {name: {i['entry'] for i in f.get('items', [])} for name, f in flagged.items()}
    assert entries['journal:after_period_end'] == {'JE-ADJ-9001'}
    assert entries['journal:weekend'] == {'JE-MAN-7001'}
    assert entries['journal:rare_user'] == {'JE-MAN-7001'}
    assert entries['journal:round_amount'] == {'JE-MAN-7001'}
    assert entries['journal:under_threshold'] == {'JE-ADJ-9001'}
    assert entries['journal:unsupported_revenue'] == {'JE-ADJ-9001', 'JE-MAN-7001'}
    assert entries['journal:duplicate'] == {'JE-INV-0100-D'}
    # The known misstatement: the two unsupported revenue lines and the duplicated revenue line.
    assert float(audited.journal['known_misstatement']) == pytest.approx(84330.56)


def test_the_unrecorded_receipt_and_the_unconfirmed_receivable_are_unreconciled(
    audited: assure.Assured, planted: tuple[Path, dict[str, Any]]
) -> None:
    held = planted[1]
    by_line = {r['line']: r for r in audited.reconciliations}
    cash = by_line['cash_receipts']
    assert cash['matched_count'] == len(held['bank']) - 1
    assert cash['matched_total'] == cash['ledger_total']
    assert cash['result']['unreconciled'] == '18500.00'
    receivables = by_line['receivables']
    # The fictitious customer's balance is on the ledger, and no customer confirms it.
    assert receivables['result']['ledger_only'] == '61234.56'
    assert receivables['result']['unreconciled'] == '61234.56'
    assert {f['procedure'] for f in audited.findings} >= {
        'reconciliation:cash_receipts',
        'reconciliation:receivables',
    }


def test_the_opinion_is_qualified_when_the_misstatement_exceeds_materiality(audited: assure.Assured) -> None:
    opinion = audited.opinion
    assert opinion['kind'] == 'qualified' and opinion['line'].startswith(
        'Opinion: qualified, on the statement lines Revenue,'
    )
    assert not opinion['scope']
    parts = {c['name']: float(c['amount']) for c in opinion['components']}
    assert sum(parts.values()) == pytest.approx(float(opinion['total']))
    assert float(opinion['total']) > 100_000


def test_the_report_leads_with_the_opinion_and_links_each_finding(
    audited: assure.Assured, planted: tuple[Path, Any]
) -> None:
    directory = planted[0] / audited.directory
    markdown = (directory / 'report.md').read_text()
    first = next(line for line in markdown.splitlines() if line.strip() and not line.startswith('#'))
    assert first.lstrip('*').startswith('Opinion: qualified, on')
    assert 'proofs/revenue.kproof' in markdown and 'samples/revenue.kopen' in markdown
    assert 'not a statutory audit opinion' in markdown
    page = (directory / 'report.html').read_text()
    assert 'Opinion: qualified, on' in page and '<script src=' not in page


@pytest.fixture(scope='module')
def clean(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[Path, assure.Assured]]:
    """The same company with nothing planted and exact confirmations, signed by the same key."""
    base = tmp_path_factory.mktemp('clean')
    root, held = company(base, plant=False)
    folder = base / 'confirmations'
    confirmations = {
        'cash_receipts': confirm(
            root, folder, 'cash_receipts', held['bank'], 'raw.cash_receipts', 'bank_ref', 'amount'
        ),
        'receivables': confirm(
            root, folder, 'receivables', held['balances'], 'raw.ar_ledger', 'customer_id', 'open_amount'
        ),
    }
    audit = Project(root).assure_run(
        period='FY2026', materiality=100_000, sign_key=base / 'audit.key', confirmations=confirmations
    )
    yield root / audit.directory, audit
    shutil.rmtree(base, ignore_errors=True)


def test_a_clean_company_with_exact_confirmations_gets_an_unmodified_opinion(
    clean: tuple[Path, assure.Assured],
) -> None:
    directory, audit = clean
    assert audit.opinion['kind'] == 'unmodified', audit.opinion['line']
    assert audit.opinion['line'].startswith('Opinion: unmodified, on the statement lines')
    assert all(r['result']['unreconciled'] == '0.00' for r in audit.reconciliations)
    checked = assure.verify(directory, public_key=audit.public_key)
    assert checked.ok, failed(checked)


def test_without_reconciliations_the_audit_is_incomplete(planted: tuple[Path, Any], tmp_path: Path) -> None:
    alone = Project(planted[0]).assure_run(period='FY2026', materiality=10_000_000, out=tmp_path / 'alone')
    assert alone.opinion['kind'] == 'qualified'
    assert alone.opinion['scope'] == [
        'the cash receipts were not reconciled to an independent total',
        'the receivables were not reconciled to an independent total',
    ]


# Sampling


def test_the_sample_size_is_the_textbook_formula(audited: assure.Assured) -> None:
    assert audited.sampling is not None
    plan = audited.sampling['plan']
    population = float(plan['population'])
    factor = -math.log(1 - 0.95)
    assert float(plan['factor']) == pytest.approx(factor, abs=1e-4)
    assert plan['size'] == math.ceil(population * factor / 100_000)
    assert float(plan['interval']) == pytest.approx(population / plan['size'], abs=0.01)
    # The textbook case: a book value of 500,000, tolerable 25,000 and expected 6,250 at 95%.
    textbook = json.loads(_core.assure_plan(500_000.0, 25_000.0, 6_250.0, 0.95))
    assert textbook['size'] == 100 and textbook['interval'] == '5000.00'


def test_the_projected_bound_is_right(audited: assure.Assured) -> None:
    assert audited.sampling is not None
    evaluation = audited.sampling['evaluation']
    interval = float(audited.sampling['plan']['interval'])
    # Only the fictitious invoice is unsupported and not known from the journal: counted in full.
    assert float(evaluation['projected']) == pytest.approx(61234.56)
    assert float(evaluation['basic_precision']) == pytest.approx(-math.log(0.05) * interval, abs=0.01)
    assert float(evaluation['upper_limit']) == pytest.approx(
        float(evaluation['projected'])
        + float(evaluation['basic_precision'])
        + float(evaluation['incremental'])
    )


def test_the_draw_is_reproducible_from_the_root_and_the_auditor_s_seed(
    audited: assure.Assured, planted: tuple[Path, Any]
) -> None:
    directory = planted[0] / audited.directory
    document = json.loads((directory / 'assure.json').read_text())
    sampling = document['sampling']
    proof = (directory / sampling['proof']).read_text()
    size = sampling['plan']['size']
    again = _core.assure_request(proof, size, bytes.fromhex(sampling['auditor_seed']))
    assert json.loads(again) == sampling['request']
    other = json.loads(_core.assure_request(proof, size, b'another'))
    assert other['seed'] != sampling['request']['seed']


# What a checker finds


def test_the_checker_finds_every_conclusion_holds(received: Path, audited: assure.Assured) -> None:
    result = assure.verify(received, public_key=audited.public_key)
    assert result.ok, failed(result)
    assert result.complete
    assert result.headline == f'Every conclusion holds: {audited.opinion["line"]}'
    statuses = {c['name']: c['status'] for c in result.checks}
    assert statuses == {
        **dict.fromkeys(
            [
                'structure',
                'id',
                'signature',
                'proofs',
                'journal tests',
                'sample',
                'sample size',
                'sample draw',
                'sample openings',
                'sample evidence',
                'projection',
                'reconciliations',
                'opinion',
            ],
            'pass',
        ),
        'seed': 'skip',
    }


def test_a_changed_row_fails(received: Path) -> None:
    def change(data: Any) -> None:
        values = data['units'][0]['leaf']['rows'][0]['values']
        values['amount']['v'] = f'{float(values["amount"]["v"]) + 1000:.2f}'

    edit(received / 'samples' / 'revenue.kopen', change)
    found = failed(assure.verify(received))
    assert 'does not lead to the committed root' in found['sample openings']


def test_a_changed_journal_row_fails(received: Path) -> None:
    def change(data: Any) -> None:
        data['openings'][0]['leaf']['rows'][0]['values']['posted_at']['v'] = '2026-12-30 09:00:00'

    edit(received / 'samples' / 'journal.kopen', change)
    assert 'does not lead to the committed root' in failed(assure.verify(received))['journal tests']


def test_a_changed_file_is_refused_before_anything_it_names_is_read(
    received: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    edit(received / 'assure.json', lambda d: d['sampling'].update(auditor_seed='ff'))
    read: list[Path] = []
    reader = proofs._read_text

    def counted(path: Path, limit: int, what: str) -> str:
        read.append(path)
        return reader(path, limit, what)

    monkeypatch.setattr(proofs, '_read_text', counted)
    result = assure.verify(received)
    assert set(failed(result)) == {'id', 'signature'}
    assert [c['name'] for c in result.checks] == ['structure', 'id', 'signature']
    assert read == [received / 'assure.json']


def test_a_changed_sample_seed_fails(received: Path) -> None:
    # Signed again, the request is drawn afresh from the new seed, so the openings no longer answer it.
    forge(received, lambda d: d['sampling'].update(auditor_seed='ff'))
    found = failed(pinned(received))
    assert found == {'sample openings': 'the openings answer another request than the one issued'}


def unsigned_edit(path: Path, change: Callable[[Any], None]) -> None:
    """An edit kept with a fresh id and no signature, as a file nobody signed: the checks behind
    the id are reached without recomputing what assembling derives."""
    document = json.loads(path.read_text())
    change(document)
    document.pop('signature', None)
    bare = {k: v for k, v in document.items() if k != 'id'}
    canonical = _core.assure_canonical(json.dumps(bare)).encode()
    document['id'] = hashlib.blake2b(b'konstruct-assure-id\0' + canonical, digest_size=32).hexdigest()
    path.write_text(json.dumps(document))


def test_a_changed_projection_fails(received: Path) -> None:
    # Assembling recomputes the projection, so this edit is kept unsigned instead.
    unsigned_edit(
        received / 'assure.json', lambda d: d['sampling']['evaluation'].update(upper_limit='1000.00')
    )
    found = failed(assure.verify(received, allow_unsigned=True))
    assert 'the projection is not what the sample' in found['projection']
    assert 'opinion' in found


def test_a_forged_signature_fails(received: Path) -> None:
    def forge(data: Any) -> None:
        signature = data['signature']['signature']
        data['signature']['signature'] = ('1' if signature[0] == '0' else '0') + signature[1:]

    edit(received / 'assure.json', forge)
    assert failed(assure.verify(received)) == {'signature': 'the signature does not match the file'}


def test_a_signature_by_another_key_fails_against_the_auditor_s(
    planted: tuple[Path, Any], audited: assure.Assured, tmp_path: Path
) -> None:
    forged = Project(planted[0]).assure_run(
        period='FY2026',
        materiality=100_000,
        sign_key=planted[0].parent / 'forger.key',
        out=tmp_path / 'forged',
    )
    result = assure.verify(tmp_path / 'forged', public_key=audited.public_key)
    assert not result.ok and 'signature' in failed(result)
    assert forged.public_key != audited.public_key


def test_an_unsigned_audit_fails_unless_allowed(planted: tuple[Path, Any], tmp_path: Path) -> None:
    Project(planted[0]).assure_run(period='FY2026', materiality=100_000, out=tmp_path / 'unsigned')
    assert 'signature' in failed(assure.verify(tmp_path / 'unsigned'))
    assert assure.verify(tmp_path / 'unsigned', allow_unsigned=True).ok


def test_a_changed_reconciliation_receipt_fails(received: Path) -> None:
    receipt = received / 'confirmations' / 'cash_receipts.kh'
    receipt.write_text(receipt.read_text() + ' ')
    assert 'reconciliations' in failed(assure.verify(received))


# Forgeries: the company edits the audit's inputs and assembles and signs it again with its key, so
# the id, the signature and every derived figure are self-consistent. Each must fail on what it
# changed, with the reason.


def forge(directory: Path, change: Callable[[Any], None], key: str = KEY) -> None:
    document = json.loads((directory / 'assure.json').read_text())
    change(document)
    files = {
        str(p.relative_to(directory)): p.read_text()
        for p in directory.rglob('*')
        if p.is_file() and p.name not in ('assure.json', 'report.md', 'report.html')
    }
    text = _core.assure_assemble(json.dumps(document), json.dumps(files), bytes.fromhex(key))
    (directory / 'assure.json').write_text(text)


def pinned(directory: Path) -> assure.Verified:
    """The check of a reader who holds the auditor's key."""
    public = json.loads((directory / 'assure.json').read_text())['signature']['public_key']
    return assure.verify(directory, public_key=public)


def unsupported(document: Any) -> list[dict[str, Any]]:
    return [i for i in document['sampling']['items'] if i['book'] != i['audited'] and not i['known']]


def test_a_forgery_with_no_change_holds(received: Path) -> None:
    forge(received, lambda d: None)
    result = pinned(received)
    assert result.ok, failed(result)


def test_a_forged_sample_that_repeats_a_slot_fails(received: Path) -> None:
    def change(document: Any) -> None:
        items = document['sampling']['items']
        assert unsupported(document)
        for at, item in enumerate(items):
            if item['book'] != item['audited'] and not item['known']:
                items[at] = dict(items[0])

    forge(received, change)
    document = json.loads((received / 'assure.json').read_text())
    assert not unsupported(document) and document['sampling']['evaluation']['projected'] == '0.00'
    found = failed(pinned(received))
    assert 'each slot from 0' in found['sample evidence']


def test_a_forged_known_misstatement_fails(received: Path) -> None:
    def change(document: Any) -> None:
        for item in unsupported(document):
            item['known'] = True
            document['journal']['result']['known_lines'].append([item['entry'], item['line']])

    forge(received, change)
    found = failed(pinned(received))
    assert 'known lines are not the misstatements the journal tests flag' in found['journal tests']
    assert 'counted as known' in found['sample evidence']


def transplant(received: Path, other: Path, names: dict[str, str]) -> None:
    for source, target in names.items():
        shutil.copyfile(other / source, received / target)


def test_a_sample_drawn_from_another_population_fails(received: Path, clean: tuple[Path, Any]) -> None:
    other = clean[0]
    transplant(
        received,
        other,
        {
            'proofs/revenue.kproof': 'proofs/other.kproof',
            'samples/revenue.kopen': 'samples/other.kopen',
            'samples/customers.kopen': 'samples/other_customers.kopen',
            'proofs/customer_master.kproof': 'proofs/other_customers.kproof',
        },
    )
    sampling = json.loads((other / 'assure.json').read_text())['sampling']
    sampling['proof'] = 'proofs/other.kproof'
    sampling['openings'] = 'samples/other.kopen'
    sampling['evidence']['proof'] = 'proofs/other_customers.kproof'
    sampling['evidence']['openings'] = 'samples/other_customers.kopen'
    forge(received, lambda d: d.update(sampling=sampling))
    found = failed(pinned(received))
    assert "is not the revenue line's proof" in found['sample']


def test_a_sample_of_another_line_fails(received: Path) -> None:
    forge(received, lambda d: d['sampling'].update(line='cost of sales'))
    assert 'the sample is of revenue' in failed(pinned(received))['sample']


def test_a_journal_from_another_commitment_fails(received: Path, clean: tuple[Path, Any]) -> None:
    other = clean[0]
    transplant(
        received,
        other,
        {
            'proofs/journal.kproof': 'proofs/other_journal.kproof',
            'samples/journal.kopen': 'samples/other.kopen',
        },
    )
    journal = json.loads((other / 'assure.json').read_text())['journal']
    journal['proof'] = 'proofs/other_journal.kproof'
    journal['openings'] = 'samples/other.kopen'

    def change(document: Any) -> None:
        document['journal'] = journal
        for item in document['sampling']['items']:
            item['known'] = False

    forge(received, change)
    found = failed(pinned(received))
    assert "is not the journal's proof in the evidence" in found['journal tests']


def test_a_line_that_lost_its_proof_fails(received: Path) -> None:
    def change(document: Any) -> None:
        line = next(x for x in document['lines'] if x['key'] == 'deferred_revenue')
        del line['proof'], line['figure']

    forge(received, change)
    assert 'Deferred revenue: proved, but no proof is named' in failed(pinned(received))['proofs']


def test_a_line_dropped_from_the_request_fails(received: Path) -> None:
    def change(document: Any) -> None:
        document['lines'] = [x for x in document['lines'] if x['key'] != 'deferred_revenue']

    forge(received, change)
    assert 'deferred_revenue was asked for and is not in the audit' in failed(pinned(received))['proofs']


def test_a_reconciliation_without_its_line_fails(received: Path) -> None:
    def change(document: Any) -> None:
        rec = next(r for r in document['reconciliations'] if r['line'] == 'receivables')
        rec['line'] = None
        del rec['ledger_total']

    forge(received, change)
    assert 'names no statement line' in failed(pinned(received))['reconciliations']


def test_a_confidence_below_one_half_fails(received: Path) -> None:
    def change(document: Any) -> None:
        population = float(document['sampling']['plan']['population'])
        size = document['sampling']['plan']['size']
        # The same size, so the same draw and openings, at a confidence run refuses.
        document['confidence'] = 0.3
        document['materiality'] = f'{population * -math.log(0.7) / (size - 0.5):.2f}'

    size = json.loads((received / 'assure.json').read_text())['sampling']['plan']['size']
    forge(received, change)
    assert json.loads((received / 'assure.json').read_text())['sampling']['plan']['size'] == size
    found = failed(pinned(received))
    assert 'confidence of at least 0.5' in found['structure']


def test_a_flag_count_that_is_not_its_list_fails(received: Path) -> None:
    def change(document: Any) -> None:
        test = next(t for t in document['journal']['result']['tests'] if t['name'] == 'weekend')
        test['count'] = 0

    forge(received, change)
    assert 'weekend: a count of 0 for 2 flagged line(s)' in failed(pinned(received))['journal tests']


def test_an_unknown_journal_test_fails(received: Path) -> None:
    def change(document: Any) -> None:
        tests = document['journal']['result']['tests']
        weekend = next(t for t in tests if t['name'] == 'weekend')
        tests.append({**weekend, 'name': 'bogus', 'title': 'Bogus'})

    forge(received, change)
    assert 'no journal test is named bogus' in failed(pinned(received))['journal tests']


def test_a_disabled_or_reclassified_journal_test_makes_the_audit_incomplete(received: Path) -> None:
    def change(document: Any) -> None:
        journal = document['journal']
        journal['config']['rare_user']['enabled'] = False
        journal['config']['duplicate']['kind'] = 'exception'
        result = journal['result']
        for test in result['tests']:
            if test['name'] == 'rare_user':
                test.update(enabled=False, flagged=[], count=0, revenue_amount='0.00')
            if test['name'] == 'duplicate':
                test['kind'] = 'exception'
        result['known_misstatement'] = '74900.00'
        result['known_lines'] = [k for k in result['known_lines'] if k[0] != 'JE-INV-0100-D']
        # The draw follows the commitment's salted root, so the duplicate is sampled in some runs.
        for item in document['sampling']['items']:
            if item['entry'] == 'JE-INV-0100-D':
                item['known'] = False

    forge(received, change)
    result = pinned(received)
    assert result.ok, failed(result)
    scope = result.opinion or ''
    assert 'the journal test rare_user was turned off' in scope
    assert 'the journal test duplicate was reclassified as exception' in scope


def test_without_the_auditor_s_key_a_result_is_never_complete(received: Path) -> None:
    unpinned = assure.verify(received)
    assert unpinned.ok and not unpinned.complete
    assert unpinned.headline.startswith('The computations hold, but nothing pins who made the file')
    assert unpinned.to_dict()['complete'] is False
    assert pinned(received).complete


def test_a_forgery_signed_by_another_key_fails_against_the_auditor_s(received: Path) -> None:
    forge(received, lambda d: None, key=FORGER)
    assert 'signature' in failed(assure.verify(received, public_key=_public(KEY)))


def _public(seed: str) -> str:
    text = _core.assure_assemble(json.dumps({'lines': [], 'reconciliations': []}), '{}', bytes.fromhex(seed))
    return str(json.loads(text)['signature']['public_key'])


def test_the_seed_the_auditor_holds_is_checked(received: Path) -> None:
    # The run used no seed of the auditor's; a reader who holds one sees the draw is not theirs.
    assert json.loads((received / 'assure.json').read_text())['sampling']['auditor_seed'] == ''
    without = {c['name']: c for c in assure.verify(received).checks}
    assert without['seed']['status'] == 'skip' and '--seed' in without['seed']['message']
    found = failed(assure.verify(received, seed='a1b2'))
    assert 'is not the seed you hold' in found['seed']


# Journal settings, lines and reconciliations a re-signed file may change


def drop_flags(document: Any, name: str) -> None:
    test = next(t for t in document['journal']['result']['tests'] if t['name'] == name)
    test.update(flagged=[], count=0, revenue_amount='0.00')


def test_a_neutered_test_setting_is_named_in_the_opinion(received: Path) -> None:
    def change(document: Any) -> None:
        document['journal']['config']['under_threshold']['thresholds'] = []
        drop_flags(document, 'under_threshold')

    forge(received, change)
    result = pinned(received)
    assert result.ok, failed(result)
    assert 'the journal test under_threshold was run with thresholds = [], not the standard' in (
        result.opinion or ''
    )


def test_a_changed_revenue_account_is_named_in_the_opinion(received: Path) -> None:
    def change(document: Any) -> None:
        journal = document['journal']
        journal['config']['revenue_accounts'] = ['none']
        drop_flags(document, 'unsupported_revenue')
        for test in journal['result']['tests']:
            test['revenue_amount'] = '0.00'
        journal['result'].update(known_misstatement='0.00', known_lines=[])
        for item in document['sampling']['items']:
            item['known'] = False

    forge(received, change)
    result = pinned(received)
    assert result.ok, failed(result)
    assert 'The journal was read with revenue_accounts = ["none"], not the standard ["revenue"]' in (
        result.opinion or ''
    )


def test_a_journal_tested_to_another_period_end_fails(received: Path) -> None:
    def change(document: Any) -> None:
        document['journal']['config']['period_end'] = '2027-06-30'
        drop_flags(document, 'after_period_end')

    forge(received, change)
    found = failed(pinned(received))
    assert "the journal tests' period end 2027-06-30 is not the audit's 2026-12-31" in found['journal tests']


def test_the_opinion_names_the_lines_it_covers(received: Path) -> None:
    def change(document: Any) -> None:
        document['lines'] = [x for x in document['lines'] if x['key'] != 'deferred_revenue']
        document['request'] = {'source': 'a request', 'lines': [x['key'] for x in document['lines']]}

    forge(received, change)
    result = pinned(received)
    assert result.ok, failed(result)
    line = result.opinion or ''
    assert 'on the statement lines Revenue, Trade receivables, Cash receipts and Cost of sales.' in line
    assert 'Deferred revenue' not in line


def test_two_lines_that_share_a_proof_fail(received: Path) -> None:
    def change(document: Any) -> None:
        line = next(x for x in document['lines'] if x['key'] == 'deferred_revenue')
        line['proof'] = 'proofs/revenue.kproof'

    forge(received, change)
    assert 'Deferred revenue and Revenue name the same proof' in failed(pinned(received))['proofs']


def test_a_counterparty_total_that_is_not_a_number_fails(received: Path) -> None:
    def change(document: Any) -> None:
        document['reconciliations'][0]['counterparty_total'] = 'NaN'

    forge(received, change)
    assert 'a counterparty total that is not a number' in failed(pinned(received))['reconciliations']


def test_the_core_stops_after_a_failed_id_as_after_a_failed_structure(received: Path) -> None:
    edit(received / 'assure.json', lambda d: d['sampling'].update(auditor_seed='ff'))
    text = (received / 'assure.json').read_text()
    report = json.loads(_core.assure_verify(text, '{}', '{}'))
    assert [c['name'] for c in report['checks']] == ['structure', 'id', 'signature']


def test_each_proof_s_audit_counts_against_what_verify_may_read(
    received: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    named = sum(
        p.stat().st_size for d in ('proofs', 'samples', 'confirmations') for p in (received / d).iterdir()
    )
    proofs_size = sum(p.stat().st_size for p in (received / 'proofs').iterdir())
    # Enough for every file once, not for the proofs read again by their audits.
    monkeypatch.setattr(assure, 'VERIFY_MAX_BYTES', named + proofs_size // 2)
    with pytest.raises(assure.AssureError, match='hold more than'):
        pinned(received)


def test_verify_exits_0_only_when_the_signer_is_pinned(
    received: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    public = json.loads((received / 'assure.json').read_text())['signature']['public_key']
    assert main(['assure', 'verify', str(received), '--public-key', public]) == 0
    assert main(['assure', 'verify', str(received)]) == 3
    assert main(['assure', 'verify', str(received), '--allow-unpinned']) == 0
    capsys.readouterr()


# What verify reads, and what a run refuses


def test_the_run_counts_a_row_as_known_by_the_checker_s_equality() -> None:
    flagged = {'entry_id': 'E1', 'posted': True, 'amount': {'t': 'dec', 'v': '500.00'}}
    # Python's == takes true for 1 and 1 for 1.0; the checker compares canonical JSON, which does not.
    assert {**flagged, 'posted': 1} == flagged
    assert not assure._known(flagged, {**flagged, 'posted': 1}, '500.00', 'amount')
    assert assure._known(flagged, dict(flagged), '500.00', 'amount')
    assert not assure._known(flagged, dict(flagged), '900.00', 'amount')


def test_a_file_named_twice_is_read_once(received: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def change(document: Any) -> None:
        line = next(x for x in document['lines'] if x['key'] == 'cost_of_sales')
        line['proof'] = 'proofs/../proofs/revenue.kproof'

    unsigned_edit(received / 'assure.json', change)
    read: list[Path] = []
    reader = proofs._read_text

    def counted(path: Path, limit: int, what: str) -> str:
        if what == 'a file the audit names':
            read.append(path.resolve())
        return reader(path, limit, what)

    monkeypatch.setattr(proofs, '_read_text', counted)
    found = failed(assure.verify(received, allow_unsigned=True))
    assert len(read) == len(set(read))
    assert 'the file proofs/../proofs/revenue.kproof was not given' in found['proofs']


def test_the_files_an_audit_names_are_capped_together(
    received: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    total = sum(p.stat().st_size for p in (received / 'proofs').iterdir())
    monkeypatch.setattr(assure, 'VERIFY_MAX_BYTES', total // 2)
    with pytest.raises(assure.AssureError, match='hold more than'):
        pinned(received)


def test_a_journal_test_that_could_not_run_says_why_and_leaves_the_audit_incomplete(
    clean: tuple[Path, assure.Assured], tmp_path: Path
) -> None:
    root = clean[0].parents[2]
    audit = Project(root).assure_run(
        period='FY2026',
        materiality=100_000,
        journal={'support': [['raw.missing', 'invoice_id']]},
        out=tmp_path / 'audit',
    )
    assert audit.opinion['kind'] != 'unmodified'
    scope = ' '.join(audit.opinion['scope'])
    assert (
        'the journal test unsupported_revenue was not run: raw.missing.invoice_id could not be read' in scope
    )


def test_a_journal_with_two_lines_under_one_entry_and_line_number_is_refused(tmp_path: Path) -> None:
    import duckdb

    root, _ = company(tmp_path, plant=False)
    con = duckdb.connect(str(root / 'company.duckdb'))
    try:
        con.execute(
            'insert into raw.journal_entries select * replace (amount + 1 as amount) '
            'from raw.journal_entries order by entry_id, line_no limit 1'
        )
        for name in ORDER:
            con.execute(f'drop table main.{name}')
            con.execute((FIXTURE / 'dags' / 'sql' / f'{name}.sql').read_text())
    finally:
        con.close()
    with pytest.raises(assure.AssureError, match='more than one line for entry'):
        Project(root).assure_run(period='FY2026', materiality=100_000, out=tmp_path / 'audit')


def test_a_confirmation_s_state_is_kept_until_the_audit_is_written(
    planted: tuple[Path, dict[str, Any]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, held = planted
    confirmation = confirm(
        root, tmp_path / 'confirm', 'cash_receipts', held['bank'], 'raw.cash_receipts', 'bank_ref', 'amount'
    )
    assemble = _core.assure_assemble

    def refused(*_: Any) -> str:
        raise ValueError('refused')

    monkeypatch.setattr(_core, 'assure_assemble', refused)
    with pytest.raises(assure.AssureError, match='cannot be assembled'):
        Project(root).assure_run(
            period='FY2026',
            materiality=100_000,
            confirmations={'cash_receipts': confirmation},
            out=tmp_path / 'a',
        )
    assert confirmation.state.exists()
    monkeypatch.setattr(_core, 'assure_assemble', assemble)
    audit = Project(root).assure_run(
        period='FY2026',
        materiality=100_000,
        confirmations={'cash_receipts': confirmation},
        out=tmp_path / 'a',
    )
    assert audit.reconciliations and not confirmation.state.exists()


# The interfaces


def test_the_command_line(
    planted: tuple[Path, Any], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = planted[0]
    out = tmp_path / 'cli'
    code = main(
        [
            '-C',
            str(root),
            'assure',
            'run',
            '--period',
            'FY2026',
            '--materiality',
            '100000',
            '--no-model',
            '--sign-key',
            str(root.parent / 'audit.key'),
            '-o',
            str(out),
        ]
    )
    assert code == 0
    printed = capsys.readouterr().out
    assert printed.startswith('Opinion: qualified, on')
    assert main(['assure', 'verify', str(out), '--json']) == 3
    checked = json.loads(capsys.readouterr().out)
    assert checked['ok'] and not checked['complete'] and checked['format_version'] == 1
    edit(out / 'assure.json', lambda d: d['opinion'].update(kind='unmodified'))
    assert main(['assure', 'verify', str(out)]) == 1
    assert 'The audit file does not hold' in capsys.readouterr().out


def test_the_mcp_tools_run_and_verify(planted: tuple[Path, Any], tmp_path: Path) -> None:
    import anyio
    from mcp import Client

    from konstruct.interfaces.mcp_server import build_server

    root = tmp_path / 'company'
    shutil.copytree(planted[0], root)

    async def call() -> tuple[Any, Any]:
        async with Client(build_server(root)) as client:
            made = await client.call_tool('assure_run', {'period': 'FY2026', 'materiality': '100000'})
            audit = str(root / made.structured_content['directory'])
            return made, await client.call_tool('assure_verify', {'audit': audit})

    made, checked = anyio.run(call)
    assert not made.is_error and made.structured_content['opinion']['kind'] == 'qualified'
    assert not checked.is_error and checked.structured_content['ok']
    assert checked.structured_content['untrusted_content']


# The crew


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


def test_the_crew_plans_and_writes_findings_the_guard_renders(
    planted: tuple[Path, Any], tmp_path: Path
) -> None:
    every = [
        'after_period_end',
        'weekend',
        'round_amount',
        'under_threshold',
        'unsupported_revenue',
        'duplicate',
    ]
    client = Replay(
        [
            # The lead.
            turn(use('t1', 'statement_lines', {})),
            turn(
                use(
                    't2',
                    'map_line',
                    {
                        'line': 'revenue',
                        'column': 'fs_revenue.revenue',
                        'period_column': 'period',
                        'note': 'the governed Revenue',
                    },
                ),
                use(
                    't3',
                    'map_line',
                    {'line': 'cost_of_sales', 'column': 'fs_revenue.revenue', 'period_column': 'nope'},
                ),
                use('t4', 'report_missing', {'line': 'cost_of_sales', 'reason': 'left out in this test'}),
            ),
            turn(
                use(
                    't5',
                    'plan_procedures',
                    {
                        'sample': True,
                        'journal_tests': every,
                        'reason': 'rare users are expected at this company',
                    },
                )
            ),
            turn(use('t6', 'run_audit', {})),
            said('The upper misstatement limit is 160,885.19.'),
            said('The opinion is qualified: the misstatement may reach {{o1.total | number:2}}.'),
            # The substantive tester.
            turn(use('s1', 'audit_results', {})),
            said('The sample projects an upper misstatement limit of {{a1.upper_limit | number:2}}.'),
            # The controls tester.
            turn(use('c1', 'journal_results', {})),
            said('- The journal tests found known misstatements of {{j1.known | number:2}}.\n'),
            # The Auditor.
            turn(
                use('a1', 'verdict', {'claim': 'c1', 'verdict': 'pass', 'reason': 'the opinion as computed'}),
                use('a2', 'verdict', {'claim': 'c2', 'verdict': 'pass', 'reason': 'the evaluation gives it'}),
                use(
                    'a3', 'verdict', {'claim': 'c3', 'verdict': 'strike', 'reason': 'struck to test striking'}
                ),
            ),
            said('Every claim has a verdict.'),
        ]
    )
    out = tmp_path / 'crew'
    audit = Project(planted[0]).assure_run(
        period='FY2026', materiality=100_000, out=out, model=True, client=client
    )
    assert audit.agent is not None
    assert audit.agent['status'] == dict.fromkeys(['lead', 'substantive', 'controls', 'auditor'], 'verified')
    assert [c['tool'] for c in audit.agent['calls'] if c['error']] == ['map_line']
    assert 'answer guard refused' in json.dumps(client.requests[5]['messages'][-1])
    document = json.loads((out / 'assure.json').read_text())
    lines = {line['key']: line for line in document['lines']}
    assert lines['cost_of_sales']['status'] == 'missing'
    assert lines['revenue']['mapped_by'] == 'agent' and lines['revenue']['note'] == 'the governed Revenue'
    # The crew left the rare-user test out; the procedures it chose are recorded.
    tests = {t['name']: t['enabled'] for t in document['journal']['result']['tests']}
    assert tests['rare_user'] is False and tests['weekend'] is True
    narrative = document['narrative']
    assert narrative['lead'].startswith('The opinion is qualified: the misstatement may reach ')
    assert '{{' not in narrative['lead']
    assert narrative['substantive'].startswith('The sample projects an upper misstatement limit of ')
    assert narrative['controls'] is None
    assert [c['status'] for c in narrative['claims']] == ['passed', 'passed', 'struck']
    for request in client.requests:
        assert request['thinking'] == {'type': 'adaptive'} and request['tool_choice'] == {'type': 'auto'}
        assert all(t.get('eager_input_streaming') for t in request['tools'])
    # The crew's text is inside the signed file, and the computed conclusions are the same.
    assert audit.opinion['kind'] == 'qualified'
    assert assure.verify(out, allow_unsigned=True).ok

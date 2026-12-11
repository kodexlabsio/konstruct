"""The collateral pledge check: the normalisers, the CLI end to end on two synthetic auto-loan books,
the count and sums against a plain computation, consent to reveal matches, the signed receipt, the
round with several lenders, the Python API and MCP tools, and the ways it refuses."""

from __future__ import annotations

import base64
import csv
import importlib.util
import json
import random
import stat
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import anyio
import pytest
from mcp import Client

from konstruct import _core
from konstruct.analysis import pledge
from konstruct.analysis.pledge import PledgeError, Schedule
from konstruct.interfaces.cli import main
from konstruct.interfaces.mcp_server import UNTRUSTED_CONTENT, build_server
from konstruct.interfaces.project import Project

SCRIPT = Path(__file__).resolve().parents[1] / '.kodex' / 'scripts' / 'pledge_benchmark.py'
KEY_A, KEY_B, KEY_C = '11' * 32, '22' * 32, '33' * 32
PUBLIC = {
    # The ed25519 public keys of those seeds (RFC 8032), computed apart from Konstruct.
    KEY_A: 'd04ab232742bb4ab3a1368bd4615e4e6d0224ab71a016baf8520a332c9778737',
    KEY_B: 'a09aa5f47a6759802ff955f8dc2d2a14a5c99d23be97f864127ff9383455a4f0',
    KEY_C: '17cb79fb2b4120f2b1ec65e4198d6e08b28e813feb01e4a400839b85e18080ce',
}


def load() -> ModuleType:
    spec = importlib.util.spec_from_file_location('pledge_benchmark', SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules['pledge_benchmark'] = module
    spec.loader.exec_module(module)
    return module


bench = load()


def run(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    code = main(['--no-color', *args])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def ran(capsys: pytest.CaptureFixture[str], *args: str) -> dict[str, Any]:
    """The JSON of a step that must succeed."""
    code, out, err = run(capsys, *args, '--json')
    assert code == 0, err
    data: dict[str, Any] = json.loads(out)
    return data


def write(path: Path, rows: list[dict[str, str]]) -> Path:
    with path.open('w', newline='', encoding='utf-8') as out:
        writer = csv.DictWriter(out, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    return path


@pytest.fixture
def lenders(tmp_path: Path) -> dict[str, Any]:
    """Two books of 300 vehicles, 40% of the first's VINs also in the second, and two signing keys."""
    a, b = bench.books(300)
    for name, seed in (('a', KEY_A), ('b', KEY_B), ('c', KEY_C)):
        (tmp_path / f'{name}.key').write_text(seed + '\n')
    return {
        'a': write(tmp_path / 'a.csv', a),
        'b': write(tmp_path / 'b.csv', b),
        'rows_a': a,
        'rows_b': b,
        'dir': tmp_path,
    }


def cents(total: int) -> str:
    return f'{total // 100}.{total % 100:02d}'


def public(seed: str) -> str:
    return PUBLIC[seed]


def full_check(
    capsys: pytest.CaptureFixture[str],
    lenders: dict[str, Any],
    *,
    offer_options: tuple[str, ...] = (),
    answer_options: tuple[str, ...] = (),
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Every step of a check between the two lenders, through the CLI."""
    d = lenders['dir']
    offered = ran(
        capsys,
        'pledge',
        'offer',
        str(lenders['a']),
        '--key',
        'vin',
        '--advanced',
        'advanced',
        '--kind',
        'vehicle',
        '--borrower',
        'Borrower B-1',
        '--facility',
        'A floor plan',
        '--sign-key',
        str(d / 'a.key'),
        '-o',
        str(d / 'offer.kp'),
        '--state',
        str(d / 'a.state'),
        *offer_options,
    )
    answered = ran(
        capsys,
        'pledge',
        'answer',
        str(d / 'offer.kp'),
        str(lenders['b']),
        '--key',
        'vin',
        '--advanced',
        'advanced',
        '--facility',
        'B warehouse line',
        '-o',
        str(d / 'answer.kp'),
        '--state',
        str(d / 'b.state'),
        *answer_options,
    )
    starter = ran(
        capsys,
        'pledge',
        'finish',
        str(d / 'answer.kp'),
        '--state',
        str(d / 'a.state'),
        '--sign-key',
        str(d / 'a.key'),
        '-o',
        str(d / 'receipt.kp'),
    )
    answerer = ran(
        capsys,
        'pledge',
        'finish',
        str(d / 'receipt.kp'),
        '--state',
        str(d / 'b.state'),
        '--sign-key',
        str(d / 'b.key'),
        '-o',
        str(d / 'countersigned.kp'),
    )
    assert offered['step'] == 'offer' and answered['step'] == 'answer'
    return offered, answered, starter, answerer


# The normalisers


def test_vin_check_digits_agree_with_an_independent_computation() -> None:
    rng = random.Random(5)
    for _ in range(500):
        vin = bench.vin(rng)
        key, problem, warning = _core.pledge_normalise('vin', [vin.lower()])
        assert (key, problem, warning) == (vin, None, None)
        wrong = '0' if vin[8] != '0' else '1'
        key, problem, warning = _core.pledge_normalise('vin', [vin[:8] + wrong + vin[9:]])
        assert key == vin[:8] + wrong + vin[9:] and problem is None
        assert warning == f'the check digit is {wrong}, and the other characters give {vin[8]}'
    # The check digits of 49 CFR 565.15's worked cases, X included.
    assert bench.check_digit('1M8GDM9AXKP042788') == 'X'
    assert _core.pledge_normalise('vin', ['1M8GDM9AXKP042788'])[2] is None
    # A VIN made outside North America need not carry a check digit.
    assert _core.pledge_normalise('vin', ['WVWZZZ1JZXW000001']) == ('WVWZZZ1JZXW000001', None, None)


@pytest.mark.parametrize(
    ('raw', 'reason'),
    [
        ('1ZZAB12C0Z000000I', 'never holds the letter I'),
        ('1ZZAB12COZ0000001', 'never holds the letter O'),
        ('1ZZAB12C0Z000000Q', 'never holds the letter Q'),
        ('1ZZ12', 'is 17 characters, and this one is 5'),
        ('1ZZAB12C0Z00000012', 'is 17 characters, and this one is 18'),
        ('1ZZ*B12C0Z0000001', 'holds a character that is not a letter or a digit'),
        ('   ', 'empty'),
    ],
)
def test_a_vin_that_is_not_one_is_refused_with_the_reason(raw: str, reason: str) -> None:
    key, problem, _ = _core.pledge_normalise('vin', [raw])
    assert key is None and problem is not None and reason in problem


def test_vins_written_with_spaces_hyphens_or_in_lower_case_are_one_key() -> None:
    keys = {
        _core.pledge_normalise('vin', [v])[0]
        for v in ('1M8GDM9AXKP042788', '1m8gdm9axkp042788', '1M8 GDM9AX KP042788', '1M8-GDM9AX-KP042788')
    }
    assert keys == {'1M8GDM9AXKP042788'}


def test_an_invoice_fingerprint_survives_formatting_and_not_a_change_of_substance() -> None:
    def key(*fields: str) -> str | None:
        return _core.pledge_normalise('invoice', list(fields))[0]

    one = key('DEBTOR-01', 'INV-000123', '1,234.50', '2026-03-01')
    assert one is not None
    for variant in (
        ('debtor 01', 'inv 123', '1234.5', '2026/3/1'),
        ('Debtor.01', 'INV/00123', '1234.50', '20260301'),
        ('DEBTOR01', 'inv-0123', '01234.500', '2026-03-01 00:00:00'),
    ):
        assert key(*variant) == one, variant
    for changed in (
        ('DEBTOR-02', 'INV-000123', '1,234.50', '2026-03-01'),
        ('DEBTOR-01', 'INV-000124', '1,234.50', '2026-03-01'),
        ('DEBTOR-01', 'INV-000123', '1,234.51', '2026-03-01'),
        ('DEBTOR-01', 'INV-000123', '1,234.50', '2026-03-02'),
        ('DEBTOR-01', 'INV-1230', '1,234.50', '2026-03-01'),
    ):
        assert key(*changed) != one, changed
    # A date written day or month first is two different days in two countries: refused.
    assert 'year first' in (_core.pledge_normalise('invoice', ['D', '1', '10', '01/03/2026'])[1] or '')
    assert 'decimal' in (_core.pledge_normalise('invoice', ['D', '1', '$10', '2026-03-01'])[1] or '')
    # The partial fingerprints leave out a field each.
    assert _core.pledge_normalise('invoice-number', ['debtor 01', 'inv 0123'])[0] == 'DEBTOR01\0INV-123'
    assert (
        _core.pledge_normalise('invoice-amount', ['debtor 01', '10', '2026-3-1'])[0]
        == 'DEBTOR01\x001000\x002026-03-01'
    )


def test_equipment_is_its_maker_and_serial_and_a_generic_key_its_text() -> None:
    a = _core.pledge_normalise('equipment', ['Acme Lifts', 'SN-0042 7'])[0]
    assert a == _core.pledge_normalise('equipment', ['ACME LIFTS', 'sn00427'])[0] == 'ACMELIFTS\0SN00427'
    assert _core.pledge_normalise('generic', ['  GPU  Serial 9 '])[0] == 'gpu serial 9'


# A schedule checked locally


def test_check_reports_each_key_refused_warned_and_repeated(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    good = bench.vin(random.Random(1))
    wrong = good[:8] + ('0' if good[8] != '0' else '1') + good[9:]
    rows = [
        {'vin': good, 'advanced': '100.00', 'kind': 'vehicle'},
        {'vin': good.lower(), 'advanced': '50', 'kind': 'vehicle'},
        {'vin': '1ZZAB12C0Z000000I', 'advanced': '1', 'kind': 'vehicle'},
        {'vin': wrong, 'advanced': '2.5', 'kind': 'vehicle'},
        {'vin': '', 'advanced': '3', 'kind': 'vehicle'},
        {'vin': good, 'advanced': '4', 'kind': 'boat'},
    ]
    schedule = write(tmp_path / 's.csv', rows)
    code, out, _ = run(
        capsys,
        'pledge',
        'check',
        str(schedule),
        '--key',
        'vin',
        '--advanced',
        'advanced',
        '--kind-column',
        'kind',
        '--json',
    )
    assert code == 1
    found = json.loads(out)
    assert found['rows'] == 6 and found['assets'] == 2 and found['keys'] == {'vin': 2}
    assert found['duplicates'] == [{'row': 2, 'first': 1, 'key': 'vin'}]
    assert {(f['row'], f['code']) for f in found['refused']} >= {(3, 'forbidden_letter'), (6, 'kind')}
    assert [(w['row'], w['code']) for w in found['warnings']] == [(4, 'check_digit')]
    assert found['advanced'] == '102.50' and not found['clean']
    code, out, _ = run(capsys, 'pledge', 'check', str(schedule), '--key', 'vin')
    assert code == 1 and 'never holds the letter I' in out and 'row 2 repeats the vin of row 1' in out
    # A clean schedule exits 0.
    clean = write(tmp_path / 'clean.csv', rows[:1])
    assert run(capsys, 'pledge', 'check', str(clean), '--key', 'vin')[0] == 0


def test_a_column_or_key_that_is_not_there_is_a_usage_error(
    lenders: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, err = run(capsys, 'pledge', 'check', str(lenders['a']), '--key', 'vin=chassis')
    assert code == 2 and 'chassis' in err
    code, _, err = run(capsys, 'pledge', 'check', str(lenders['a']), '--key', 'plate')
    assert code == 2 and 'unknown kind of key' in err
    code, _, err = run(capsys, 'pledge', 'check', str(lenders['a']), '--key', 'invoice=a,b')
    assert code == 2 and 'takes 4 column(s)' in err
    code, _, err = run(capsys, 'pledge', 'check', str(lenders['a']))
    assert code == 2 and 'at least one key' in err


# The check end to end


def test_two_lenders_learn_the_shared_count_and_each_its_own_total(
    lenders: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    offered, answered, starter, answerer = full_check(capsys, lenders)
    count, total, _ = bench.plain(lenders['rows_a'], lenders['rows_b'])
    assert count == 120  # 40% of 300
    assert starter['count'] == answerer['count'] == count
    assert starter['by_kind'] == {'vin': count}
    assert answerer['exposure'] == cents(total)
    # Without consent the starter learns no row and no total of its own.
    assert starter['shared_rows'] is None and starter['exposure'] is None
    assert offered['points'] % 100 == 0 and answered['padded'] % 100 == 0
    assert answerer['starter_key'] == public(KEY_A)
    assert not list(lenders['dir'].glob('*.state'))

    d = lenders['dir']
    code, out, _ = run(
        capsys,
        'pledge',
        'verify',
        str(d / 'countersigned.kp'),
        '--starter-key',
        public(KEY_A),
        '--answerer-key',
        public(KEY_B),
        '--json',
    )
    verified = json.loads(out)
    assert code == 0 and verified['ok'], verified
    r = verified['receipt']
    assert r['borrower'] == 'Borrower B-1' and r['count'] == count and not r['reveal_matches']
    assert [s['role'] for s in r['signatures']] == ['starter', 'answerer']
    # Text output names both lenders' facilities.
    code, out, _ = run(capsys, 'pledge', 'verify', str(d / 'countersigned.kp'))
    assert code == 0 and 'A floor plan (starter) and B warehouse line (answerer)' in out


def test_the_reverse_direction_gives_the_other_lender_its_total(
    lenders: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """Each lender's total comes from a check it answers, so both totals take a check each way."""
    swapped = {
        **lenders,
        'a': lenders['b'],
        'b': lenders['a'],
        'rows_a': lenders['rows_b'],
        'rows_b': lenders['rows_a'],
    }
    *_, answerer = full_check(capsys, swapped)
    count, total, _ = bench.plain(lenders['rows_b'], lenders['rows_a'])
    assert answerer['count'] == count and answerer['exposure'] == cents(total)


def test_an_asset_known_by_several_keys_is_counted_once(tmp_path: Path) -> None:
    (tmp_path / 'a.key').write_text(KEY_A)
    rng = random.Random(9)
    vins = [bench.vin(rng) for _ in range(12)]
    a = [{'vin': v, 'tag': f'T{n}', 'advanced': '10'} for n, v in enumerate(vins[:8])]
    # Assets 0 to 3 of b share both keys with a, 4 and 5 the VIN only, 6 the tag only (of a's
    # asset 7), and the rest nothing.
    b = [{'vin': vins[n], 'tag': f'T{n}', 'advanced': str(n)} for n in range(4)]
    b += [{'vin': vins[n], 'tag': f'X{n}', 'advanced': str(n)} for n in (4, 5)]
    b += [{'vin': vins[10], 'tag': 'T7', 'advanced': '6'}, {'vin': vins[11], 'tag': 'Z', 'advanced': '7'}]
    keys = ['vin', 'generic=tag']
    pledge.offer(
        Schedule(str(write(tmp_path / 'a.csv', a)), keys),
        sign_key=tmp_path / 'a.key',
        output=tmp_path / 'o.kp',
        state=tmp_path / 'a.state',
        pad=1,
    )
    pledge.answer(
        tmp_path / 'o.kp',
        Schedule(str(write(tmp_path / 'b.csv', b)), keys, advanced='advanced'),
        output=tmp_path / 'ans.kp',
        state=tmp_path / 'b.state',
    )
    started = pledge.finish(
        tmp_path / 'ans.kp',
        state=tmp_path / 'a.state',
        receipt=tmp_path / 'r.kp',
        sign_key=tmp_path / 'a.key',
    )
    assert started.count == 7 and started.by_kind == {'vin': 6, 'generic': 5}
    assert 'generic 5, vin 6' in started.text()
    settled = pledge.finish(tmp_path / 'r.kp', state=tmp_path / 'b.state')
    assert settled.count == 7 and settled.exposure == f'{sum(range(7))}.00'


def test_one_shared_asset_is_shown_at_the_default_minimum_and_withheld_above_it(
    tmp_path: Path,
) -> None:
    (tmp_path / 'a.key').write_text(KEY_A)
    rng = random.Random(3)
    a = [{'vin': bench.vin(rng)} for _ in range(5)]
    b = [a[2], {'vin': bench.vin(rng)}]
    pa, pb = write(tmp_path / 'a.csv', a), write(tmp_path / 'b.csv', b)
    pledge.offer(
        Schedule(str(pa), ['vin']),
        sign_key=tmp_path / 'a.key',
        output=tmp_path / 'o.kp',
        state=tmp_path / 'a.state',
    )
    pledge.answer(
        tmp_path / 'o.kp', Schedule(str(pb), ['vin']), output=tmp_path / 'b.kp', state=tmp_path / 'b.state'
    )
    assert pledge.finish(tmp_path / 'b.kp', state=tmp_path / 'a.state').count == 1
    # No receipt was sent, so the answerer erases its secret without finishing.
    pledge.discard(tmp_path / 'b.state')
    pledge.offer(
        Schedule(str(pa), ['vin']),
        sign_key=tmp_path / 'a.key',
        output=tmp_path / 'o.kp',
        state=tmp_path / 'a.state',
        min_overlap=2,
    )
    pledge.answer(
        tmp_path / 'o.kp', Schedule(str(pb), ['vin']), output=tmp_path / 'b.kp', state=tmp_path / 'b.state'
    )
    withheld = pledge.finish(
        tmp_path / 'b.kp', state=tmp_path / 'a.state', receipt=tmp_path / 'r.kp', sign_key=tmp_path / 'a.key'
    )
    assert withheld.count is None and withheld.threshold == 2
    assert 'withheld' in withheld.text()
    assert pledge.finish(tmp_path / 'r.kp', state=tmp_path / 'b.state').count is None


# Consent to reveal matches


def test_consent_is_needed_from_both_and_recorded_in_the_signed_receipt(
    lenders: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    _, _, starter, answerer = full_check(
        capsys, lenders, offer_options=('--reveal-matches',), answer_options=('--reveal-matches',)
    )
    count, _, rows = bench.plain(lenders['rows_a'], lenders['rows_b'])
    assert {r['row'] for r in starter['shared_rows']} == rows and starter['starter_count'] == count
    advanced = sum(round(float(lenders['rows_a'][r - 1]['advanced']) * 100) for r in rows)
    assert starter['exposure'] == cents(advanced)
    assert answerer['reveal_matches'] and answerer['starter_count'] == count
    verified = pledge.verify(lenders['dir'] / 'countersigned.kp')
    assert verified.ok and verified.receipt and verified.receipt['reveal_matches']


def test_an_offer_that_asks_learns_only_the_count_without_the_answerers_consent(
    lenders: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    _, answered, starter, answerer = full_check(capsys, lenders, offer_options=('--reveal-matches',))
    assert answered['offer_reveal'] and not answered['reveal_matches']
    assert starter['reveal_asked'] and not starter['reveal_matches'] and starter['shared_rows'] is None
    assert not answerer['reveal_matches'] and answerer['starter_count'] is None


def test_consent_to_an_offer_that_does_not_ask_is_refused(
    lenders: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    d = lenders['dir']
    ran(
        capsys,
        'pledge',
        'offer',
        str(lenders['a']),
        '--key',
        'vin',
        '--sign-key',
        str(d / 'a.key'),
        '-o',
        str(d / 'o.kp'),
        '--state',
        str(d / 'a.state'),
    )
    code, _, err = run(
        capsys,
        'pledge',
        'answer',
        str(d / 'o.kp'),
        str(lenders['b']),
        '--key',
        'vin',
        '--reveal-matches',
        '--state',
        str(d / 'b.state'),
        '-o',
        str(d / 'ans.kp'),
    )
    assert code == 1 and 'reveal' in err
    assert not (d / 'b.state').exists() and not (d / 'ans.kp').exists()


# What the files hold


def test_no_file_sent_and_no_receipt_holds_an_identifier_or_an_amount(
    lenders: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    offered, answered, _, _ = full_check(
        capsys, lenders, offer_options=('--reveal-matches',), answer_options=('--reveal-matches',)
    )
    d = lenders['dir']
    texts = {n: (d / n).read_text() for n in ('offer.kp', 'answer.kp', 'receipt.kp', 'countersigned.kp')}
    secrets = []
    for row in lenders['rows_a'] + lenders['rows_b']:
        vin = ''.join(row['vin'].split()).upper()
        secrets += [vin, vin.lower(), vin[9:], row['advanced'], row['advanced'].replace('.', '')]
    for name, text in texts.items():
        leaked = [s for s in secrets if s in text]
        assert not leaked, (name, leaked[:3])
        # Neither the opening of a commitment nor a file path travels.
        assert offered['opening'] not in text and answered['opening'] not in text
        assert str(d) not in text
    receipt = json.loads(texts['countersigned.kp'])
    assert receipt['format'] == 'konstruct-pledge' and receipt['kind'] == 'receipt'


def test_state_files_are_private_and_gone_after_finishing(tmp_path: Path, lenders: dict[str, Any]) -> None:
    offered = pledge.offer(
        Schedule(str(lenders['a']), ['vin']),
        sign_key=lenders['dir'] / 'a.key',
        output=tmp_path / 'o.kp',
        state=tmp_path / 'a.state',
    )
    assert stat.S_IMODE((tmp_path / 'a.state').stat().st_mode) == 0o600
    assert offered.state == str(tmp_path / 'a.state')
    with pytest.raises(PledgeError) as refused:
        pledge.offer(
            Schedule(str(lenders['a']), ['vin']),
            sign_key=lenders['dir'] / 'a.key',
            output=tmp_path / 'o2.kp',
            state=tmp_path / 'a.state',
        )
    assert refused.value.code == 'state'


def test_a_commitment_opens_to_the_schedule_used_and_no_other(
    lenders: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    offered, answered, _, _ = full_check(capsys, lenders)
    receipt = str(lenders['dir'] / 'countersigned.kp')
    a = Schedule(str(lenders['a']), ['vin'], advanced='advanced', kind='vehicle')
    b = Schedule(str(lenders['b']), ['vin'], advanced='advanced')
    opened = pledge.verify(receipt, schedule=a, opening=offered['opening'])
    assert opened.ok and opened.checks[-1]['message'].endswith('is the schedule the starter committed to')
    opened = pledge.verify(receipt, schedule=b, opening=answered['opening'])
    assert opened.ok and opened.checks[-1]['message'].endswith('is the schedule the answerer committed to')
    code, out, _ = run(
        capsys,
        'pledge',
        'verify',
        receipt,
        '--schedule',
        str(lenders['b']),
        '--key',
        'vin',
        '--advanced',
        'advanced',
        '--opening',
        offered['opening'],
    )
    assert code == 1 and 'not the schedule either lender committed to' in out
    # The same file and opening, read with another key's column, another scale, without the kind
    # or without the amounts, is not what the starter committed to.
    for other in (
        Schedule(str(lenders['a']), ['vin=advanced'], advanced='advanced', kind='vehicle'),
        Schedule(str(lenders['a']), ['vin'], advanced='advanced', kind='vehicle', scale=3),
        Schedule(str(lenders['a']), ['vin'], advanced='advanced'),
        Schedule(str(lenders['a']), ['vin'], kind='vehicle'),
    ):
        assert not pledge.verify(receipt, schedule=other, opening=offered['opening']).ok, other
    # The keys named in another order, or a kind named by its own columns, read the same.
    same = Schedule(str(lenders['a']), ['vin=vin'], advanced='advanced', kind='vehicle')
    assert pledge.verify(receipt, schedule=same, opening=offered['opening']).ok


# Refusals


def _rewrite(path: Path, change: Any) -> None:
    data = json.loads(path.read_text())
    change(data)
    path.write_text(json.dumps(data))


def test_a_tampered_offer_is_refused_with_the_reason(
    lenders: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    d = lenders['dir']
    ran(
        capsys,
        'pledge',
        'offer',
        str(lenders['a']),
        '--key',
        'vin',
        '--sign-key',
        str(d / 'a.key'),
        '-o',
        str(d / 'o.kp'),
        '--state',
        str(d / 'a.state'),
    )

    def repeat(data: dict[str, Any]) -> None:
        raw = base64.b64decode(data['points'])
        data['points'] = base64.b64encode(raw[:32] * 2 + raw[64:]).decode()

    for change, reason in (
        (repeat, 'repeat'),
        (lambda data: data.update(points=base64.b64encode(b'\xff' * 32 * 10).decode()), 'point'),
        (lambda data: data.update(kinds=['vin', 'vin']), 'twice'),
        (lambda data: data.update(format_version=99), 'reads version 1'),
    ):
        tampered = d / 'tampered.kp'
        tampered.write_text((d / 'o.kp').read_text())
        _rewrite(tampered, change)
        code, _, err = run(
            capsys,
            'pledge',
            'answer',
            str(tampered),
            str(lenders['b']),
            '--key',
            'vin',
            '--state',
            str(d / 'b.state'),
            '-o',
            str(d / 'ans.kp'),
        )
        assert code in (1, 2) and reason in err.lower(), err
        assert not (d / 'b.state').exists()


def test_a_tampered_answer_or_receipt_is_refused_with_the_reason(
    lenders: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    d = lenders['dir']
    ran(
        capsys,
        'pledge',
        'offer',
        str(lenders['a']),
        '--key',
        'vin',
        '--advanced',
        'advanced',
        '--sign-key',
        str(d / 'a.key'),
        '-o',
        str(d / 'o.kp'),
        '--state',
        str(d / 'a.state'),
    )
    ran(
        capsys,
        'pledge',
        'answer',
        str(d / 'o.kp'),
        str(lenders['b']),
        '--key',
        'vin',
        '--advanced',
        'advanced',
        '-o',
        str(d / 'ans.kp'),
        '--state',
        str(d / 'b.state'),
    )
    good = (d / 'ans.kp').read_text()

    def identity(data: dict[str, Any]) -> None:
        raw = base64.b64decode(data['blinded'])
        data['blinded'] = base64.b64encode(b'\0' * 32 + raw[32:]).decode()

    for change, reason in (
        (identity, 'identity'),
        (lambda data: data.update(offer='0' * 64), 'offer'),
        (
            lambda data: data.update(
                blinded=base64.b64encode(base64.b64decode(data['blinded'])[32:]).decode()
            ),
            '',
        ),
    ):
        (d / 'bad.kp').write_text(good)
        _rewrite(d / 'bad.kp', change)
        code, _, err = run(capsys, 'pledge', 'finish', str(d / 'bad.kp'), '--state', str(d / 'a.state'))
        assert code == 1 and reason in err.lower(), err
        assert (d / 'a.state').exists()  # a refused answer leaves the secret to finish the real one

    ran(
        capsys,
        'pledge',
        'finish',
        str(d / 'ans.kp'),
        '--state',
        str(d / 'a.state'),
        '--sign-key',
        str(d / 'a.key'),
        '-o',
        str(d / 'r.kp'),
    )
    signed = (d / 'r.kp').read_text()

    # A count changed after signing no longer matches the receipt's id.
    def counted(text: str, n: int) -> str:
        data = json.loads(text)
        return text.replace(f'"count": {data["count"]}', f'"count": {data["count"] + n}').replace(
            f'"vin": {data["by_kind"]["vin"]}', f'"vin": {data["by_kind"]["vin"] + n}'
        )

    (d / 'r.kp').write_text(counted(signed, 1))
    code, out, _ = run(capsys, 'pledge', 'verify', str(d / 'r.kp'), '--json')
    checks = {c['name']: c for c in json.loads(out)['checks']}
    assert code == 1 and not checks['id']['ok']
    code, _, err = run(capsys, 'pledge', 'finish', str(d / 'r.kp'), '--state', str(d / 'b.state'))
    assert code == 1 and 'id' in err
    # The same receipt written by another JSON writer: its bytes are not the receipt's own text.
    _rewrite(d / 'r.kp', lambda data: None)
    code, out, _ = run(capsys, 'pledge', 'verify', str(d / 'r.kp'), '--json')
    checks = {c['name']: c for c in json.loads(out)['checks']}
    assert code == 1 and not checks['form']['ok'] and 'not written as' in checks['form']['message']
    code, _, err = run(capsys, 'pledge', 'finish', str(d / 'r.kp'), '--state', str(d / 'b.state'))
    assert code == 1 and 'not written as' in err
    # Pinned to another key.
    (d / 'r.kp').write_text(signed)
    code, _, err = run(capsys, 'pledge', 'verify', str(d / 'r.kp'), '--starter-key', public(KEY_C))
    assert code == 1
    assert (d / 'b.state').exists()


def test_a_receipt_signed_by_another_key_is_refused(
    lenders: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    full_check(capsys, lenders)
    receipt = str(lenders['dir'] / 'countersigned.kp')
    code, out, _ = run(capsys, 'pledge', 'verify', receipt, '--starter-key', public(KEY_C), '--json')
    assert code == 1
    failed = [c for c in json.loads(out)['checks'] if not c['ok']]
    assert [c['name'] for c in failed] == ['starter_key'] and public(KEY_C) in failed[0]['message']
    assert run(capsys, 'pledge', 'verify', receipt, '--starter-key', 'zz')[0] == 2
    # Each key pinned to the other's role: both signed, neither as the role it is pinned for.
    code, out, _ = run(
        capsys,
        'pledge',
        'verify',
        receipt,
        '--starter-key',
        public(KEY_B),
        '--answerer-key',
        public(KEY_A),
        '--json',
    )
    failed = [c['name'] for c in json.loads(out)['checks'] if not c['ok']]
    assert code == 1 and failed == ['starter_key', 'answerer_key']


def test_finishing_without_a_key_for_the_receipt_is_a_usage_error(
    lenders: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, err = run(capsys, 'pledge', 'finish', 'answer.kp', '-o', 'receipt.kp')
    assert code == 2 and '--sign-key' in err
    code, _, err = run(capsys, 'pledge', 'finish')
    assert code == 2 and 'name the answer' in err


# Several lenders


def test_a_round_with_several_lenders_summarises_each_pair_and_the_rows_across_them(
    lenders: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    d = lenders['dir']
    # Lender C holds 30 of A's vehicles, ten of them also held by B.
    _, _, shared_ab = bench.plain(lenders['rows_a'], lenders['rows_b'])
    in_b = sorted(shared_ab)[:10]
    others = [r for r in range(1, 301) if r not in shared_ab][:20]
    c_rows = [lenders['rows_a'][r - 1] for r in in_b + others]
    write(d / 'c.csv', c_rows)
    made = ran(
        capsys,
        'pledge',
        'offer',
        str(lenders['a']),
        '--key',
        'vin',
        '--reveal-matches',
        '--sign-key',
        str(d / 'a.key'),
        '--counterparty',
        'Lender B',
        '--counterparty',
        'Lender C',
        '--round',
        str(d / 'round'),
    )
    assert [o['counterparty'] for o in made['offers']] == ['Lender B', 'Lender C']
    assert stat.S_IMODE((d / 'round' / 'round.json').stat().st_mode) == 0o600
    ran(
        capsys,
        'pledge',
        'answer',
        str(d / 'round' / 'lender-b.offer.kp'),
        str(lenders['b']),
        '--key',
        'vin',
        '--reveal-matches',
        '-o',
        str(d / 'round' / 'lender-b.answer.kp'),
        '--state',
        str(d / 'b.state'),
    )
    partial = ran(capsys, 'pledge', 'finish', '--round', str(d / 'round'), '--sign-key', str(d / 'a.key'))
    assert [r['status'] for r in partial['results']] == ['finished', 'pending']
    ran(
        capsys,
        'pledge',
        'answer',
        str(d / 'round' / 'lender-c.offer.kp'),
        str(d / 'c.csv'),
        '--key',
        'vin',
        '--reveal-matches',
        '-o',
        str(d / 'round' / 'lender-c.answer.kp'),
        '--state',
        str(d / 'c.state'),
    )
    summary = ran(capsys, 'pledge', 'finish', '--round', str(d / 'round'), '--sign-key', str(d / 'a.key'))
    assert [r['status'] for r in summary['results']] == ['finished', 'finished']
    rows = {r['row']: r['lenders'] for r in summary['shared_rows']}
    assert set(rows) == shared_ab | set(others)
    assert {r for r, ls in rows.items() if len(ls) == 2} == set(in_b)
    assert summary['largest'] == len(shared_ab)
    assert (d / 'round' / 'lender-c.receipt.kp').exists()
    assert json.loads((d / 'round' / 'summary.json').read_text())['largest'] == len(shared_ab)
    code, _, err = run(
        capsys,
        'pledge',
        'offer',
        str(lenders['a']),
        '--key',
        'vin',
        '--sign-key',
        str(d / 'a.key'),
        '--counterparty',
        'X',
        '--round',
        str(d / 'round'),
    )
    assert code == 1 and 'pending' in err


# The Python API and the MCP tools


def test_project_methods_run_the_check(lenders: dict[str, Any], tmp_path: Path) -> None:
    project = Project(tmp_path)
    schedule = Schedule(str(lenders['a']), ['vin'], advanced='advanced', kind='vehicle')
    assert project.pledge_check(schedule).assets == 300
    project.pledge_offer(
        schedule,
        tmp_path / 'o.kp',
        sign_key=lenders['dir'] / 'a.key',
        state=tmp_path / 'a.state',
        borrower='Borrower B-1',
    )
    project.pledge_answer(
        tmp_path / 'o.kp',
        Schedule(str(lenders['b']), ['vin'], advanced='advanced'),
        tmp_path / 'ans.kp',
        state=tmp_path / 'b.state',
    )
    started = project.pledge_finish(
        tmp_path / 'ans.kp',
        state=tmp_path / 'a.state',
        receipt=tmp_path / 'r.kp',
        sign_key=lenders['dir'] / 'a.key',
    )
    settled = project.pledge_finish(tmp_path / 'r.kp', state=tmp_path / 'b.state')
    assert started.count == settled.count == 120 and settled.exposure is not None
    assert project.pledge_verify(tmp_path / 'r.kp', starter_key=public(KEY_A)).ok
    assert 'What this reveals' in str(started) and 'Pledge receipt' in str(
        project.pledge_verify(tmp_path / 'r.kp')
    )


def test_the_mcp_tools_check_a_schedule_and_a_receipt(
    lenders: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    full_check(capsys, lenders)
    d = lenders['dir']

    async def main() -> tuple[Any, Any, Any]:
        async with Client(build_server(d)) as client:
            checked = await client.call_tool('pledge_check', {'schedule': 'a.csv', 'keys': ['vin']})
            verified = await client.call_tool(
                'pledge_verify',
                {'receipt': 'countersigned.kp', 'starter_key': public(KEY_A), 'answerer_key': public(KEY_C)},
            )
            missing = await client.call_tool('pledge_check', {'schedule': 'none.csv', 'keys': ['vin']})
            return checked, verified, missing

    checked, verified, missing = anyio.run(main)
    assert checked.structured_content['assets'] == 300
    assert checked.structured_content['untrusted_content'] == UNTRUSTED_CONTENT
    assert verified.structured_content['ok'] is False
    assert missing.is_error and UNTRUSTED_CONTENT in missing.content[0].text


# What a hostile file, a hostile lender or a path an agent names cannot do


def test_the_mcp_tools_read_nothing_outside_the_project_and_show_no_absolute_path(
    lenders: dict[str, Any], capsys: pytest.CaptureFixture[str], tmp_path_factory: pytest.TempPathFactory
) -> None:
    full_check(capsys, lenders)
    d = lenders['dir']
    outside = tmp_path_factory.mktemp('outside')
    write(outside / 'book.csv', lenders['rows_a'][:3])
    (d / 'linked.csv').symlink_to(outside / 'book.csv')

    async def main() -> list[Any]:
        async with Client(build_server(d)) as client:
            calls: list[tuple[str, dict[str, Any]]] = [
                ('pledge_check', {'schedule': str(outside / 'book.csv'), 'keys': ['vin']}),
                ('pledge_check', {'schedule': '../' + outside.name + '/book.csv', 'keys': ['vin']}),
                ('pledge_check', {'schedule': 'linked.csv', 'keys': ['vin']}),
                ('pledge_verify', {'receipt': str(outside / 'r.kp')}),
                (
                    'pledge_verify',
                    {
                        'receipt': 'countersigned.kp',
                        'schedule': str(outside / 'book.csv'),
                        'opening': '00' * 32,
                    },
                ),
                ('pledge_check', {'schedule': 'a.csv', 'keys': ['vin']}),
                ('pledge_verify', {'receipt': 'countersigned.kp'}),
                ('pledge_check', {'schedule': 'none.csv', 'keys': ['vin']}),
            ]
            return [await client.call_tool(name, arguments) for name, arguments in calls]

    *refused, checked, verified, missing = anyio.run(main)
    for result in refused:
        assert result.is_error and 'outside the project' in result.content[0].text
    assert checked.structured_content['file'] == 'a.csv'
    assert verified.structured_content['file'] == 'countersigned.kp'
    assert missing.is_error
    for result in (checked, verified, missing):
        assert str(d) not in json.dumps(result.structured_content) + result.content[0].text


def test_a_schedule_that_is_a_link_a_pipe_or_a_device_is_refused_without_hanging(tmp_path: Path) -> None:
    import os

    (tmp_path / 'zero.csv').symlink_to('/dev/zero')
    os.mkfifo(tmp_path / 'pipe.csv')
    for name in ('zero.csv', 'pipe.csv'):
        with pytest.raises(PledgeError) as refused:
            pledge.check(Schedule(str(tmp_path / name), ['vin']))
        assert 'link' in str(refused.value) or 'regular file' in str(refused.value)


def test_an_amount_that_cannot_be_read_is_refused_without_repeating_it(tmp_path: Path) -> None:
    rows = [{'vin': bench.vin(random.Random(2)), 'advanced': 'ACCOUNT-7731-SECRET'}]
    schedule = Schedule(str(write(tmp_path / 's.csv', rows)), ['vin'], advanced='advanced')
    with pytest.raises(PledgeError) as refused:
        pledge.check(schedule)
    assert 'row 1' in str(refused.value) and 'not a number' in str(refused.value)
    assert 'ACCOUNT' not in str(refused.value)
    too_large = [{'vin': rows[0]['vin'], 'advanced': '9' * 30}]
    schedule = Schedule(str(write(tmp_path / 'l.csv', too_large)), ['vin'], advanced='advanced')
    with pytest.raises(PledgeError) as refused:
        pledge.check(schedule)
    assert 'more than an amount can carry' in str(refused.value) and '9' * 30 not in str(refused.value)


def test_a_schedule_whose_rows_give_some_keys_and_not_others_is_clean(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rng = random.Random(4)
    rows = [
        {'vin': bench.vin(rng), 'tag': ''},
        {'vin': '', 'tag': 'T-2'},
        {'vin': bench.vin(rng), 'tag': 'T-3'},
    ]
    schedule = write(tmp_path / 's.csv', rows)
    code, out, _ = run(
        capsys, 'pledge', 'check', str(schedule), '--key', 'vin', '--key', 'generic=tag', '--json'
    )
    found = json.loads(out)
    assert code == 0 and found['clean'] and found['assets'] == 3 and found['refused_total'] == 0


def test_an_offer_needs_the_key_its_receipt_is_signed_with_and_finish_refuses_another(
    lenders: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    d = lenders['dir']
    with pytest.raises(SystemExit) as exited:
        run(capsys, 'pledge', 'offer', str(lenders['a']), '--key', 'vin', '-o', str(d / 'o.kp'))
    assert exited.value.code == 2 and '--sign-key' in capsys.readouterr().err
    assert not (d / 'o.kp').exists()
    offered = pledge.offer(
        Schedule(str(lenders['a']), ['vin']), sign_key=d / 'a.key', output=d / 'o.kp', state=d / 'a.state'
    )
    assert offered.starter_key == public(KEY_A) and public(KEY_A) in offered.text()
    answered = pledge.answer(
        d / 'o.kp', Schedule(str(lenders['b']), ['vin']), output=d / 'ans.kp', state=d / 'b.state'
    )
    assert answered.starter_key == public(KEY_A)
    with pytest.raises(PledgeError) as refused:
        pledge.finish(d / 'ans.kp', state=d / 'a.state', receipt=d / 'r.kp', sign_key=d / 'c.key')
    assert refused.value.code == 'input' and 'the offer named' in str(refused.value)
    assert (d / 'a.state').exists() and not (d / 'r.kp').exists()


def test_the_answerers_pad_takes_the_offers_within_bounds(lenders: dict[str, Any]) -> None:
    d = lenders['dir']
    for offered_pad, expected in ((1, pledge.DEFAULT_PAD), (500, 500), (4_000_000, pledge.MAX_DEFAULT_PAD)):
        pledge.offer(
            Schedule(str(lenders['a']), ['vin']),
            sign_key=d / 'a.key',
            output=d / 'o.kp',
            state=d / 'a.state',
            pad=offered_pad,
        )
        answered = pledge.answer(
            d / 'o.kp', Schedule(str(lenders['b']), ['vin']), output=d / 'ans.kp', state=d / 'b.state'
        )
        assert answered.pad == expected and answered.padded % expected == 0
        pledge.discard(d / 'a.state')
        pledge.discard(d / 'b.state')


def test_a_round_refuses_a_directory_others_can_write_and_an_index_it_did_not_write(
    lenders: dict[str, Any],
) -> None:
    d = lenders['dir']
    shared = d / 'shared'
    shared.mkdir()
    shared.chmod(0o777)
    with pytest.raises(PledgeError) as refused:
        pledge.round_offer(
            Schedule(str(lenders['a']), ['vin']), ['Lender B'], sign_key=d / 'a.key', directory=shared
        )
    assert 'written by others' in str(refused.value)
    made = pledge.round_offer(
        Schedule(str(lenders['a']), ['vin']), ['Lender B'], sign_key=d / 'a.key', directory=d / 'round'
    )
    assert stat.S_IMODE((d / 'round').stat().st_mode) == 0o700
    assert made.offers[0].starter_key == public(KEY_A)
    index = d / 'round' / 'round.json'
    data = json.loads(index.read_text())
    # A summary path that is a link is replaced, not written through.
    target = d / 'elsewhere.json'
    target.write_text('{}')
    (d / 'round' / 'summary.json').symlink_to(target)
    pledge.round_finish(d / 'round', sign_key=d / 'a.key')
    assert target.read_text() == '{}' and not (d / 'round' / 'summary.json').is_symlink()
    assert stat.S_IMODE((d / 'round' / 'summary.json').stat().st_mode) == 0o600
    for slug in ('../escape', 'a/b', ''):
        data['counterparties'][0]['slug'] = slug
        index.write_text(json.dumps(data))
        with pytest.raises(PledgeError) as refused:
            pledge.round_finish(d / 'round', sign_key=d / 'a.key')
        assert refused.value.code == 'state' and 'slug' in str(refused.value)
    del data['counterparties'][0]['slug']
    index.write_text(json.dumps(data))
    with pytest.raises(PledgeError):
        pledge.round_finish(d / 'round', sign_key=d / 'a.key')
    index.write_text('[]')
    with pytest.raises(PledgeError):
        pledge.round_finish(d / 'round', sign_key=d / 'a.key')


def test_a_time_past_a_date_is_printed_as_a_number() -> None:
    from konstruct.analysis.handshake import _iso

    assert _iso(1_800_000_000) == '2027-01-15T08:00:00Z'
    assert _iso(10**20) == str(10**20)

"""Measure `konstruct attest` on synthetic run records, and check its totals.

For each size N the script writes N run records, as `konstruct ask` and `konstruct crew` write them,
issued over one quarter: two in three are asks, one in three crew runs. Each states a few numbers,
each a reference to a cell of a result (some following a definition in a currency), some refused by
the answer guard, and each crew run's claims are passed or struck by the Auditor. The receipts are
synthetic: their shape is the receipts', their values random, and they name no business.

It then times, through the Rust core as the CLI calls it: the build of the signed ledger over the
records, its verification without the records (form, counts, totals, root, id and signature), its
verification with them (every record read and measured again), and a sample of 100 points by money
at stake with its verification. It checks the ledger's totals against a plain computation over the
records it wrote, and reports the wall-clock time of each step and the size of the ledger.

Usage:
    uv run .kodex/scripts/attest_benchmark.py                 # 1,000, 10,000 and 100,000 runs
    uv run .kodex/scripts/attest_benchmark.py 5000
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import random
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from konstruct import _core  # noqa: E402

SIGNING_KEY = bytes.fromhex('11' * 32)
"""The signing key: fixed, as this is a demonstration."""
PUBLIC_KEY = 'd04ab232742bb4ab3a1368bd4615e4e6d0224ab71a016baf8520a332c9778737'
START = dt.datetime(2026, 7, 1, tzinfo=dt.UTC)
"""The quarter's first day: one that has ended, as a ledger holds no run issued after it is made."""
DAYS = 92
DIGEST = 'ab' * 32
DEFINITIONS = [
    {'name': 'Revenue', 'fact': 'term:term.revenue', 'digest': DIGEST, 'unit': 'currency', 'currency': 'GBP'},
    {'name': 'Customers', 'fact': 'term:term.customers', 'digest': 'cd' * 32},
]
REFUSAL = '[not verified: {}] is not a number Konstruct computed'


def shown(value: float) -> str:
    """``value`` as the answer guard writes a reference with no format."""
    return f'{value:,.0f}' if value == int(value) else f'{value:,.2f}'


def numbers(
    rng: random.Random, results: list[dict[str, Any]], counts: dict[str, int], seen: set[str]
) -> list[dict[str, Any]]:
    """A few numbers, each a reference to a cell of one of ``results``, counted into ``counts`` as a
    plain computation would: a number restated in the run (``seen``) once."""
    found = []
    for _ in range(rng.randint(0, 4)):
        result = rng.choice(results)
        row = rng.randrange(len(result['rows']))
        value = result['rows'][row][0]
        reference = f'{result["id"]}.v[{row + 1}]'
        found.append(
            {'text': shown(value), 'results': [result['id']], 'value': value, 'reference': reference}
        )
        if reference in seen:
            continue
        seen.add(reference)
        counts['stated'] += 1
        counts['traced'] += 1
        if result['definitions'] and result['definitions'][0].get('unit') == 'currency':
            counts['stake'] += round(value * 100)
    return found


def receipt(rng: random.Random, kind: str, counts: dict[str, int]) -> dict[str, Any]:
    """A synthetic receipt of ``kind`` in the shape ask or crew writes."""
    results = [
        {
            'id': f'r{i}',
            'keys': ['v'],
            'rows': [[round(rng.uniform(1, 100_000), 2)] for _ in range(5)],
            'definitions': [rng.choice(DEFINITIONS)],
        }
        for i in range(1, rng.randint(2, 4))
    ]
    seen: set[str] = set()
    if kind == 'ask':
        refused = [{'text': str(rng.randint(1, 999))} for _ in range(rng.choice((0, 0, 0, 1, 2)))]
        distinct = len({r['text'] for r in refused})
        counts['stated'] += distinct
        counts['refused'] += distinct
        return {
            'status': 'unverified' if refused else 'verified',
            'numbers': numbers(rng, results, counts, seen),
            'refused': refused,
            'cited': [r['id'] for r in results],
            'results': results,
        }
    claims = []
    refusals: set[str] = set()
    for at in range(rng.randint(1, 4)):
        struck = rng.random() < 0.2
        reasons = [REFUSAL.format(rng.randint(1, 999))] if struck else []
        fresh = set(reasons) - refusals
        refusals |= fresh
        counts['stated'] += len(fresh)
        counts['refused'] += len(fresh)
        counts['rejected' if struck else 'accepted'] += 1
        claims.append(
            {
                'id': f'c{at + 1}',
                'status': 'struck' if struck else 'passed',
                'numbers': [] if struck else numbers(rng, results, counts, seen),
                'results': [r['id'] for r in results],
                'reasons': reasons,
            }
        )
    return {
        'status': 'briefed',
        'briefing': [],
        'reports': [{'role': 'analyst', 'claims': claims}],
        'results': results,
    }


def write(count: int, folder: Path) -> dict[str, int]:
    """Write ``count`` run records to ``folder`` and return their totals by a plain computation."""
    rng = random.Random(count)
    counts = dict.fromkeys(('stated', 'traced', 'refused', 'accepted', 'rejected', 'stake'), 0)
    folder.mkdir()
    for i in range(count):
        kind = 'crew' if i % 3 == 2 else 'ask'
        issued = START + dt.timedelta(seconds=rng.randrange(DAYS * 86_400), microseconds=rng.randrange(10**6))
        body = json.dumps(receipt(rng, kind, counts), separators=(',', ':'))
        text = _core.attest_seal(kind, issued.strftime('%Y-%m-%dT%H:%M:%S.%fZ'), body)
        (folder / f'{issued.strftime("%Y%m%dT%H%M%S%fZ")}-{kind}-{i:08x}.json').write_text(text)
    return counts


def run(count: int, work: Path) -> dict[str, float]:
    folder = work / 'runs'
    expected = write(count, folder)
    end = str((START + dt.timedelta(days=DAYS - 1)).date())
    times: dict[str, float] = {}

    began = time.perf_counter()
    built = _core.attest_build([str(folder)], str(START.date()), end, seed=SIGNING_KEY)
    ledger = work / 'ledger.json'
    _core.write_text(ledger, built['text'])
    times['build'] = time.perf_counter() - began
    totals = built['head']['totals']
    assert built['head']['included'] == count, built['head']['excluded'][:3]
    for name in ('stated', 'traced', 'refused', 'accepted', 'rejected'):
        assert totals[name] == expected[name], (name, totals[name], expected[name])
    assert totals['stake'] == f'{expected["stake"] // 100}.{expected["stake"] % 100:02d}'

    began = time.perf_counter()
    alone = _core.attest_verify(str(ledger), public_key=PUBLIC_KEY)
    times['verify'] = time.perf_counter() - began
    assert alone['ok'] and alone['pinned'], [c for c in alone['checks'] if not c['ok']]

    began = time.perf_counter()
    again = _core.attest_verify(str(ledger), public_key=PUBLIC_KEY, receipts=[str(folder)])
    times['receipts'] = time.perf_counter() - began
    assert again['ok'] and again['pinned'], [c for c in again['checks'] if not c['ok']]

    began = time.perf_counter()
    seed = b'a benchmark of the sample'
    drawn = _core.attest_sample(str(ledger), [str(folder)], selection='value', size=100, seed=seed)
    sample = work / 'sample.json'
    _core.write_text(sample, drawn['text'])
    checked = _core.attest_verify(str(sample), public_key=PUBLIC_KEY, seed=seed, ledger=str(ledger))
    times['sample'] = time.perf_counter() - began
    assert checked['ok'] and checked['pinned'], [c for c in checked['checks'] if not c['ok']]
    times['ledger_bytes'] = ledger.stat().st_size
    times['traced'] = float(built['head']['rates']['traced'])
    return times


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument('counts', nargs='*', type=int, default=[1000, 10_000, 100_000], help='run records')
    args = parser.parse_args()
    print('| Runs | Build and sign | Verify alone | Verify with records | Sample 100 and verify | Ledger |')
    print('|---:|---:|---:|---:|---:|---:|')
    for count in args.counts:
        work = Path(tempfile.mkdtemp(prefix='attest-bench-', dir='/var/tmp'))
        try:
            r = run(count, work)
        finally:
            shutil.rmtree(work, ignore_errors=True)
        print(
            f'| {count:,} | {r["build"]:.2f} s | {r["verify"]:.2f} s | {r["receipts"]:.2f} s | '
            f'{r["sample"]:.2f} s | {r["ledger_bytes"] / 1e6:,.1f} MB |'
        )


if __name__ == '__main__':
    main()

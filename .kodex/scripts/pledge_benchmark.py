"""Measure `konstruct pledge` on two synthetic auto-loan books, and show the check end to end.

Each lender's book has N vehicles, each with a VIN and the amount advanced against it. A share of
the first lender's VINs (40% by default) is also pledged in the second lender's book, with other
amounts. The script runs the whole check through `konstruct.analysis.pledge`, as the CLI does: the
CSV read, the offer, the answer, the starter's finish with a signed receipt and the answerer's
finish with a countersigned one. It checks the count and the answerer's total against a plain
computation over both books, and reports the wall-clock time of each step and the size of each file.
With `--reveal-matches` both lenders consent, and the starter's shared rows are checked too.

The VINs are synthetic: a made-up manufacturer code, a random descriptor and serial and a correct
check digit, so they pass the normaliser and name no vehicle.

`KONSTRUCT_HANDSHAKE_THREADS` sets the worker threads (default: the CPUs, up to eight).

Usage:
    uv run .kodex/scripts/pledge_benchmark.py                        # 1,000, 10,000 and 70,000
    uv run .kodex/scripts/pledge_benchmark.py 1000 --demo            # print each lender's result
    uv run .kodex/scripts/pledge_benchmark.py 70000 --reveal-matches
"""

from __future__ import annotations

import argparse
import csv
import os
import random
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from konstruct.analysis import pledge  # noqa: E402

# The VIN alphabet without I, O and Q, and the values and weights of 49 CFR 565.15.
ALPHABET = 'ABCDEFGHJKLMNPRSTUVWXYZ0123456789'
VALUES = {**{str(d): d for d in range(10)}, **dict(zip('ABCDEFGH', range(1, 9), strict=True))}
VALUES |= dict(zip('JKLMN', range(1, 6), strict=True)) | {'P': 7, 'R': 9}
VALUES |= dict(zip('STUVWXYZ', range(2, 10), strict=True))
WEIGHTS = (8, 7, 6, 5, 4, 3, 2, 10, 0, 9, 8, 7, 6, 5, 4, 3, 2)
MAKER = '5ZZ'
"""The synthetic manufacturer code every generated VIN starts with."""
SIGNING_KEYS = ('11' * 32, '22' * 32)
"""The two lenders' signing keys: fixed, as this is a demonstration."""


def check_digit(vin: str) -> str:
    """The check digit of a 17-character VIN, written independently of the core's."""
    total = sum(VALUES[c] * w for c, w in zip(vin, WEIGHTS, strict=True))
    return 'X' if total % 11 == 10 else str(total % 11)


def vin(rng: random.Random) -> str:
    """A synthetic VIN with a correct check digit."""
    body = MAKER + ''.join(rng.choice(ALPHABET) for _ in range(5)) + '0'
    body += rng.choice('ABCDEFGHJKLMNPRSTVWXY123456789') + rng.choice(ALPHABET)
    body += ''.join(rng.choice('0123456789') for _ in range(6))
    return body[:8] + check_digit(body) + body[9:]


def books(
    count: int, shared: float = 0.4, seed: int = 1
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """Two auto-loan books of ``count`` vehicles each, ``shared`` of the first's VINs also in the
    second, each row with its VIN (written as a lender might, in lower case or with spaces at
    times) and the amount advanced."""
    rng = random.Random(seed)
    seen: set[str] = set()
    while len(seen) < 2 * count:
        seen.add(vin(rng))
    pool = sorted(seen)
    rng.shuffle(pool)
    first, rest = pool[:count], pool[count:]
    overlap = int(count * shared)
    second = rng.sample(first, overlap) + rest[: count - overlap]
    rng.shuffle(second)

    def rows(vins: list[str]) -> list[dict[str, str]]:
        out = []
        for n, v in enumerate(vins):
            written = v.lower() if n % 7 == 0 else (f'{v[:3]} {v[3:9]} {v[9:]}' if n % 11 == 0 else v)
            out.append({'vin': written, 'advanced': f'{rng.randrange(800_000, 6_500_000) / 100:.2f}'})
        return out

    return rows(first), rows(second)


def cents(total: int) -> str:
    return f'{total // 100}.{total % 100:02d}'


def write(path: Path, rows: list[dict[str, str]]) -> None:
    with path.open('w', newline='', encoding='utf-8') as out:
        writer = csv.DictWriter(out, fieldnames=['vin', 'advanced'])
        writer.writeheader()
        writer.writerows(rows)


def plain(a: list[dict[str, str]], b: list[dict[str, str]]) -> tuple[int, int, set[int]]:
    """The count, the answerer's total in cents and the starter's shared rows, computed in the clear."""

    def key(text: str) -> str:
        return ''.join(text.split()).upper()

    ours = {key(r['vin']): n + 1 for n, r in enumerate(a)}
    shared = [r for r in b if key(r['vin']) in ours]
    total = sum(round(float(r['advanced']) * 100) for r in shared)
    return len(shared), total, {ours[key(r['vin'])] for r in shared}


def run(count: int, work: Path, reveal: bool, demo: bool) -> dict[str, float | int]:
    a, b = books(count)
    write(work / 'lender-a.csv', a)
    write(work / 'lender-b.csv', b)
    for n, seed in enumerate(SIGNING_KEYS):
        (work / f'lender-{"ab"[n]}.key').write_text(seed + '\n')
    common = {'keys': ['vin'], 'advanced': 'advanced', 'kind': 'vehicle'}
    times: dict[str, float] = {}

    began = time.perf_counter()
    pledge.offer(
        pledge.Schedule(str(work / 'lender-a.csv'), **common),  # type: ignore[arg-type]
        sign_key=work / 'lender-a.key',
        output=work / 'offer.kp',
        state=work / 'a.state',
        borrower='Borrower B-1',
        facility='Lender A floor plan',
        reveal_matches=reveal,
        deadline=7200,
    )
    times['offer'] = time.perf_counter() - began

    began = time.perf_counter()
    pledge.answer(
        work / 'offer.kp',
        pledge.Schedule(str(work / 'lender-b.csv'), **common),  # type: ignore[arg-type]
        output=work / 'answer.kp',
        state=work / 'b.state',
        facility='Lender B warehouse line',
        reveal_matches=reveal,
        deadline=7200,
    )
    times['answer'] = time.perf_counter() - began

    began = time.perf_counter()
    starter = pledge.finish(
        work / 'answer.kp',
        state=work / 'a.state',
        receipt=work / 'receipt.kp',
        sign_key=work / 'lender-a.key',
        deadline=7200,
    )
    times['finish'] = time.perf_counter() - began

    began = time.perf_counter()
    answerer = pledge.finish(
        work / 'receipt.kp',
        state=work / 'b.state',
        receipt=work / 'countersigned.kp',
        sign_key=work / 'lender-b.key',
        deadline=7200,
    )
    times['settle'] = time.perf_counter() - began

    began = time.perf_counter()
    checked = pledge.verify(
        work / 'countersigned.kp', starter_key=starter.public_key, answerer_key=answerer.public_key
    )
    times['verify'] = time.perf_counter() - began

    count, total, rows = plain(a, b)
    assert starter.count == count == answerer.count, (starter.count, answerer.count, count)
    assert answerer.exposure == cents(total), (answerer.exposure, total)
    assert checked.ok, checked.checks
    if reveal:
        assert {r['row'] for r in starter.shared_rows or []} == rows
    assert not list(work.glob('*.state')), 'a state file was left behind'
    for name in ('offer.kp', 'answer.kp', 'countersigned.kp'):
        text = (work / name).read_text()
        assert not any(r['vin'] in text for r in a[:200] + b[:200]), f'a VIN is in {name}'
    if demo:
        print(f'Lender A: {count:,} of {len(a):,} vehicles; Lender B: {len(b):,} vehicles.')
        print(starter.text())
        print(answerer.text())
        print(checked.text())
    sizes = {name: (work / name).stat().st_size for name in ('offer.kp', 'answer.kp', 'countersigned.kp')}
    return {'count': count, **times, **{f'size:{k}': v for k, v in sizes.items()}}


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        'counts', nargs='*', type=int, default=[1000, 10_000, 70_000], help='vehicles per lender'
    )
    parser.add_argument(
        '--reveal-matches', action='store_true', help='both lenders consent to reveal matches'
    )
    parser.add_argument('--demo', action='store_true', help="print each lender's result")
    args = parser.parse_args()
    threads = os.environ.get('KONSTRUCT_HANDSHAKE_THREADS') or f'{os.cpu_count()} CPUs'
    print(f'threads: {threads}; reveal matches: {args.reveal_matches}')
    print(
        '| Per lender | Shared | Offer | Answer | Finish | Countersign | Verify | Total | Offer file | Answer file |'
    )
    print('|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|')
    for count in args.counts:
        work = Path(tempfile.mkdtemp(prefix='pledge-bench-', dir='/var/tmp'))
        try:
            r = run(count, work, args.reveal_matches, args.demo)
        finally:
            shutil.rmtree(work, ignore_errors=True)
        total = sum(float(r[k]) for k in ('offer', 'answer', 'finish', 'settle', 'verify'))
        print(
            f'| {count:,} | {int(r["count"]):,} | {r["offer"]:.2f} s | {r["answer"]:.2f} s | '
            f'{r["finish"]:.2f} s | {r["settle"]:.2f} s | {r["verify"]:.3f} s | {total:.2f} s | '
            f'{int(r["size:offer.kp"]) / 1e3:,.0f} kB | {int(r["size:answer.kp"]) / 1e3:,.0f} kB |'
        )


if __name__ == '__main__':
    main()

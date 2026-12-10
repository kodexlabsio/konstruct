"""Measure `konstruct handshake` at a given number of identifiers per side.

Each side holds N distinct email addresses and half of them are shared. The script runs the whole
handshake through the native core (the offer, the answer, the answer's finish, and with a sum the
receipt's finish) and reports the wall-clock time of each step, the size of each file and the check
that the result is the overlap. Without a sum, only the count is exchanged.

The naive baseline is the intersection of two sets of SHA-256 digests of the addresses, which is
what a handshake would be if each side simply sent hashes. It is faster and it is not private: a
digest can be tested against any guessed address, so a list of digests is a list of addresses to
anyone with a dictionary. It is here to show what blinding costs.

`KONSTRUCT_HANDSHAKE_THREADS` sets the worker threads (default: the CPUs, up to eight).

Usage:
    uv run .kodex/scripts/handshake_benchmark.py                    # 100,000 per side
    uv run .kodex/scripts/handshake_benchmark.py 100000 1000000 --sum
"""

from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from konstruct import _core  # noqa: E402


def addresses(count: int, start: int) -> list[str]:
    return [f'customer{n}@example.com' for n in range(start, start + count)]


def naive(left: list[str], right: list[str]) -> tuple[float, int]:
    began = time.perf_counter()
    ours = {hashlib.sha256(a.encode()).digest() for a in left}
    theirs = {hashlib.sha256(a.encode()).digest() for a in right}
    return time.perf_counter() - began, len(ours & theirs)


def run(count: int, with_sum: bool, work: Path) -> dict[str, object]:
    half = count // 2
    left, right = addresses(count, 0), addresses(count, half)
    values = [100 + n % 900 for n in range(count)]
    state_a, state_b = str(work / 'a.state'), str(work / 'b.state')
    kwargs = {'pad': 1, 'min_overlap': 1, 'deadline': 7200}

    began = time.perf_counter()
    offer = _core.handshake_start(
        left,
        entity='customer',
        key='email',
        normaliser='email',
        state_path=state_a,
        sum_metric='revenue' if with_sum else None,
        **kwargs,
    )
    (work / 'offer.kh').write_text(offer['offer'])
    t_start = time.perf_counter() - began

    began = time.perf_counter()
    answer = _core.handshake_answer(
        str(work / 'offer.kh'),
        right,
        state_path=state_b,
        values=values if with_sum else None,
        sum_metric='revenue' if with_sum else None,
        scale=0,
        **kwargs,
    )
    (work / 'answer.kh').write_text(answer['answer'])
    t_answer = time.perf_counter() - began

    began = time.perf_counter()
    done = _core.handshake_finish(str(work / 'answer.kh'), state_a, share=with_sum, deadline=7200)
    if with_sum:
        (work / 'receipt.kh').write_text(done['receipt'])
    _core.handshake_discard(state_a)
    t_finish = time.perf_counter() - began

    t_settle = 0.0
    total = None
    if with_sum:
        began = time.perf_counter()
        settled = _core.handshake_finish(str(work / 'receipt.kh'), state_b, deadline=7200)
        _core.handshake_discard(state_b)
        t_settle = time.perf_counter() - began
        total = settled['sum']
        expected = sum(values[n] for n in range(count - half))
        assert total == expected, (total, expected)
    else:
        _core.handshake_discard(state_b)  # a count alone has no receipt for the answerer to finish
    assert done['count'] == count - half, (done['count'], count - half)
    assert not list(work.glob('*.state')), 'a state file was left behind'

    naive_time, naive_count = naive(left, right)
    assert naive_count == count - half
    sizes = {
        name: (work / name).stat().st_size
        for name in ('offer.kh', 'answer.kh', 'receipt.kh')
        if (work / name).exists()
    }
    return {
        'count': count,
        'start': t_start,
        'answer': t_answer,
        'finish': t_finish,
        'settle': t_settle,
        'naive': naive_time,
        'sizes': sizes,
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument('counts', nargs='*', type=int, default=[100_000], help='identifiers per side')
    parser.add_argument('--sum', action='store_true', help='also total the answerer values over the overlap')
    parser.add_argument('--work', help='a directory for the files (default: a temporary one)')
    args = parser.parse_args()
    threads = os.environ.get('KONSTRUCT_HANDSHAKE_THREADS') or f'{os.cpu_count()} CPUs'
    print(f'threads: {threads}; sum: {args.sum}')
    print('| Per side | Start | Answer | Finish | Receipt | Total | Offer | Answer file | SHA-256 sets |')
    print('|---:|---:|---:|---:|---:|---:|---:|---:|---:|')
    for count in args.counts:
        work = Path(args.work or tempfile.mkdtemp(prefix='hs-bench-', dir='/var/tmp'))
        work.mkdir(exist_ok=True)
        try:
            r = run(count, args.sum, work)
        finally:
            shutil.rmtree(work, ignore_errors=True)
        total = r['start'] + r['answer'] + r['finish'] + r['settle']  # type: ignore[operator]
        sizes = r['sizes']
        print(
            f'| {count:,} | {r["start"]:.1f} s | {r["answer"]:.1f} s | {r["finish"]:.1f} s | '
            f'{r["settle"]:.1f} s | {total:.1f} s | {sizes["offer.kh"] / 1e6:.1f} MB | '  # type: ignore[index]
            f'{sizes["answer.kh"] / 1e6:.1f} MB | {r["naive"]:.2f} s |'  # type: ignore[index]
        )


if __name__ == '__main__':
    main()

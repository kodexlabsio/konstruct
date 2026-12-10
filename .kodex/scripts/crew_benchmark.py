"""Measure the crew's engine: the memory's invalidation and the redaction of secrets, each at a size
and at ten times that size, and one crew run on the fixture with recorded turns.

The memory's claim is linear time: a refresh visits each pinned key once and each pin once, so ten
times the items costs ten times the work, however many items share a key. The store counts the work
it does (keys and pins visited), so that ratio is exact; the wall-clock ratio is given beside it.
Redaction reads text written by anyone, so it is timed on hostile text (unclosed private key
blocks, long runs of key-like characters, assignments without a value) at two sizes.

    uv run .kodex/scripts/crew_benchmark.py
    uv run .kodex/scripts/crew_benchmark.py --items 20000 --repeat 5

Prints a Markdown table; the numbers in docs/performance.md were made with the defaults.
"""

from __future__ import annotations

import argparse
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]


def best(repeat: int, run: Callable[[], Any]) -> tuple[float, Any]:
    times: list[float] = []
    found: Any = None
    for _ in range(repeat):
        started = time.perf_counter()
        found = run()
        times.append(time.perf_counter() - started)
    return min(times), found


def memory(items: int, pins: int, repeat: int) -> dict[str, Any]:
    """Fill a store with ``items`` items of ``pins`` pins each over ``items`` distinct keys (each key
    shared by ``pins`` items), change one key in ten, and invalidate."""
    from konstruct._core import MemoryStore

    directory = Path(tempfile.mkdtemp(prefix='konstruct-crew-bench-'))
    try:
        store = MemoryStore(directory / 'memory')
        started = time.perf_counter()
        for i in range(items):
            keyed = [(f'column:k{(i + j) % items}', 'a' * 64) for j in range(pins)]
            store.add('finding', f'{{"n": {i}}}', keyed, f'finding {i}')
        filled = time.perf_counter() - started
        current = {f'column:k{k}': ('b' * 64 if k % 10 == 0 else 'a' * 64) for k in range(items)}
        # An invalidation marks the items it finds, so each run is of a fresh copy of the store.
        times: list[float] = []
        found: dict[str, Any] = {}
        for _ in range(repeat):
            copy = Path(tempfile.mkdtemp(prefix='konstruct-crew-bench-'))
            store.save()
            shutil.copytree(directory / 'memory', copy / 'memory')
            again = MemoryStore(copy / 'memory')
            started = time.perf_counter()
            found = again.invalidate(current)
            times.append(time.perf_counter() - started)
            shutil.rmtree(copy, ignore_errors=True)
        return {
            'items': items,
            'pins': items * pins,
            'stale': len(found['stale']),
            'keys_visited': found['keys_visited'],
            'pins_visited': found['pins_visited'],
            'seconds': min(times),
            'fill_seconds': filled,
        }
    finally:
        shutil.rmtree(directory, ignore_errors=True)


HOSTILE = (
    '-----BEGIN RSA PRIVATE KEY----- '
    + 'A' * 40
    + ' password = '
    + ' sk-'
    + 'x' * 19
    + ' Bearer '
    + ' https://user:@host '
    + 'eyJ' * 5
    + ' AKIA'
    + 'Z' * 15
    + ' token:'
    + ' '
)


def redaction(times: int, repeat: int) -> dict[str, Any]:
    from konstruct._core import crew_redact

    text = HOSTILE * times
    seconds, (cleaned, count) = best(repeat, lambda: crew_redact(text))
    return {
        'bytes': len(text.encode()),
        'redacted': count,
        'out_bytes': len(cleaned.encode()),
        'seconds': seconds,
    }


def crew_run(repeat: int) -> dict[str, Any]:
    """One run of the crew on tests/fixtures/crew_shop with recorded turns: Konstruct's own work."""
    sys.path.insert(0, str(ROOT))
    from konstruct import Project
    from konstruct.interfaces.claude import Replay
    from konstruct.interfaces.crew import crew_ask
    from tests.test_crew import STRICT, investigation

    times: list[float] = []
    for _ in range(repeat):
        directory = Path(tempfile.mkdtemp(prefix='konstruct-crew-bench-'))
        project = directory / 'crew_shop'
        shutil.copytree(ROOT / 'tests' / 'fixtures' / 'crew_shop', project)
        environment = [
            'git',
            '-c',
            'user.name=Bench',
            '-c',
            'user.email=bench@localhost',
            '-c',
            'commit.gpgsign=false',
        ]
        for args in (['init', '--quiet'], ['add', '--all'], ['commit', '--quiet', '-m', 'bench']):
            subprocess.run([*environment, *args], cwd=project, check=True, capture_output=True)
        Project(project).build(run_dbt=False, warehouses=False)
        started = time.perf_counter()
        crew_ask(Project(project), 'What was revenue?', client=Replay(investigation()), budget=STRICT)
        times.append(time.perf_counter() - started)
        shutil.rmtree(directory, ignore_errors=True)
    return {'seconds': min(times), 'median': statistics.median(times)}


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument('--items', type=int, default=2_000, help='items in the smaller store')
    parser.add_argument('--pins', type=int, default=8, help='pins of each item')
    parser.add_argument(
        '--text', type=int, default=2_000, help='repeats of the hostile unit in the smaller text'
    )
    parser.add_argument('--repeat', type=int, default=3, help='runs of each measurement; the best is kept')
    args = parser.parse_args()

    small, large = memory(args.items, args.pins, args.repeat), memory(args.items * 10, args.pins, args.repeat)
    print('| Memory invalidation | items | pins | stale | keys visited | pins visited | seconds |')
    print('|---|---:|---:|---:|---:|---:|---:|')
    for row in (small, large):
        print(
            f'| | {row["items"]:,} | {row["pins"]:,} | {row["stale"]:,} | {row["keys_visited"]:,} | '
            f'{row["pins_visited"]:,} | {row["seconds"]:.4f} |'
        )
    print(
        f'| ratio, 10x the items | | | | {large["keys_visited"] / small["keys_visited"]:.2f} | '
        f'{large["pins_visited"] / small["pins_visited"]:.2f} | {large["seconds"] / small["seconds"]:.2f} |'
    )
    print()
    one, ten = redaction(args.text, args.repeat), redaction(args.text * 10, args.repeat)
    print('| Redaction of hostile text | bytes | redacted | seconds |')
    print('|---|---:|---:|---:|')
    for row in (one, ten):
        print(f'| | {row["bytes"]:,} | {row["redacted"]:,} | {row["seconds"]:.4f} |')
    found = ten['redacted'] / max(one['redacted'], 1)
    print(f'| ratio, 10x the text | | {found:.2f} | {ten["seconds"] / one["seconds"]:.2f} |')
    print()
    run = crew_run(args.repeat)
    print('| One crew run on the fixture, recorded turns | seconds (best) | seconds (median) |')
    print('|---|---:|---:|')
    print(
        f'| Lead, Analyst, Auditor; 8 turns, 1 query, 3 claims | {run["seconds"]:.3f} | {run["median"]:.3f} |'
    )


if __name__ == '__main__':
    main()

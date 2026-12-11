"""Measure JSON in and out: ``jsonio.loads`` and ``dumps`` on the graph.json and the dbt manifest of
a generated project, beside Python's ``json``.

It builds the project once (2,000 models of 20 columns by default, as ``tests/test_scale.py`` makes
them), reads both files, and reports the median wall time of each case over several rounds.
orjson, the library Konstruct read and wrote JSON with before the core did, is timed as well when
it can be imported:

    uv run --with orjson==3.13.0 .kodex/scripts/json_benchmark.py

Usage:
    uv run .kodex/scripts/json_benchmark.py                 # 2,000 models, 9 rounds
    uv run .kodex/scripts/json_benchmark.py 500 --runs 15
"""

from __future__ import annotations

import argparse
import gc
import importlib
import json
import statistics
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from konstruct import Project  # noqa: E402
from konstruct.core import jsonio  # noqa: E402
from tests.test_scale import make_project  # noqa: E402


def medians_ms(cases: dict[str, Callable[[], object]], runs: int) -> dict[str, float]:
    """The median time of each case, run in turn, one run of each per round: a machine whose load
    changes during the measurement changes every case alike. The collector runs as it does in
    Konstruct, with what the round before left collected first."""
    times: dict[str, list[float]] = {case: [] for case in cases}
    for _ in range(runs):
        gc.collect()
        for case, work in cases.items():
            start = time.perf_counter()
            work()
            times[case].append(time.perf_counter() - start)
    return {case: 1000 * statistics.median(found) for case, found in times.items()}


def cases(raw: bytes, value: Any) -> dict[str, Callable[[], object]]:
    found: dict[str, Callable[[], object]] = {
        'jsonio.loads': lambda: jsonio.loads(raw),
        'jsonio.dumps': lambda: jsonio.dumps(value),
        'jsonio.dumps indented': lambda: jsonio.dumps(value, indent=True),
        'jsonio.dumps sorted': lambda: jsonio.dumps(value, sort_keys=True),
        'json.loads': lambda: json.loads(raw),
        'json.dumps': lambda: json.dumps(value, ensure_ascii=False),
    }
    try:
        orjson: Any = importlib.import_module('orjson')
    except ImportError:
        return found
    # As jsonio called it: bytes decoded to the str jsonio.dumps returns.
    keys = orjson.OPT_NON_STR_KEYS
    found['orjson.loads'] = lambda: orjson.loads(raw)
    found['orjson.dumps'] = lambda: orjson.dumps(value, option=keys).decode()
    found['orjson.dumps indented'] = lambda: orjson.dumps(value, option=keys | orjson.OPT_INDENT_2).decode()
    found['orjson.dumps sorted'] = lambda: orjson.dumps(value, option=keys | orjson.OPT_SORT_KEYS).decode()
    return found


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument('models', nargs='?', type=int, default=2000)
    parser.add_argument('--columns', type=int, default=20)
    parser.add_argument('--runs', type=int, default=9)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='konstruct-json-') as directory:
        root = Path(directory)
        make_project(root, models=args.models, columns_per_model=args.columns)
        Project(root).build(run_dbt=False, warehouses=False)
        files = {
            'graph.json': root / 'konstruct-out' / 'graph.json',
            'manifest.json': root / 'target' / 'manifest.json',
        }
        print(f'| File | Size | Case | Median of {args.runs} |')
        print('|---|---:|---|---:|')
        for name, path in files.items():
            raw = path.read_bytes()
            value = jsonio.loads(raw)
            for case, median in medians_ms(cases(raw, value), args.runs).items():
                print(f'| {name} | {len(raw) / 1e6:.1f} MB | {case} | {median:.1f} ms |')


if __name__ == '__main__':
    main()

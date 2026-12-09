"""Time the questions asked of a built graph: the median of many runs of each.

    uv run .kodex/scripts/query_benchmark.py [--columns 50000] [--repeat 25] [--json]

It times ``konstruct.analysis.query``'s functions (impact, trace, path, search, query, describe,
list, define and suggest) on the jaffle_shop example, built with dbt (skipped when dbt is not
installed), and on a generated graph of ``--columns`` columns (``query_graph.make_graph``): the
graph a CLI command, the MCP server and the Python API all ask. Each question runs once first, so
the indexes it uses are made, then ``--repeat`` times, and the median is reported.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from query_cases import JAFFLE, LARGE, Case  # noqa: E402
from query_graph import jaffle_graph, make_graph  # noqa: E402

from konstruct.core.graph import Graph  # noqa: E402


def measure(graph: Graph, cases: list[Case], repeat: int) -> dict[str, float]:
    found: dict[str, float] = {}
    for name, ask in cases:
        ask(graph)
        times = []
        for _ in range(repeat):
            started = time.perf_counter()
            ask(graph)
            times.append(time.perf_counter() - started)
        found[name] = round(1000 * statistics.median(times), 3)
    return found


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--columns', type=int, default=50_000)
    parser.add_argument('--repeat', type=int, default=25)
    parser.add_argument('--json', action='store_true')
    arguments = parser.parse_args()
    results: dict[str, dict[str, float]] = {}
    with tempfile.TemporaryDirectory(prefix='konstruct-query-') as directory:
        try:
            results['jaffle_shop'] = measure(jaffle_graph(Path(directory)), JAFFLE, arguments.repeat)
        except SystemExit as stopped:
            print(f'jaffle_shop skipped: {stopped}', file=sys.stderr)
    models = max(arguments.columns // 20, 11)
    large = make_graph(models=models, columns=20)
    results[f'{models * 20:,} columns'] = measure(large, LARGE, arguments.repeat)
    if arguments.json:
        print(json.dumps(results, indent=2))
        return
    for graph_name, found in results.items():
        print(f'\n{graph_name} (median of {arguments.repeat}, ms)')
        for name, milliseconds in found.items():
            print(f'  {name:<22}{milliseconds:>10.3f}')


if __name__ == '__main__':
    main()

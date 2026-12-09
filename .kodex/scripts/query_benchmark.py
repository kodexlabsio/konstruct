"""Time the questions asked of a built graph: the median of many runs of each.

    uv run .kodex/scripts/query_benchmark.py [--columns 50000] [--repeat 25] [--reference REF] [--json]

It times ``konstruct.analysis.query``'s functions (impact, trace, path, search, query, describe,
list, define and suggest) on the jaffle_shop example, built with dbt (skipped when dbt is not
installed), and on a generated graph of ``--columns`` columns (``query_graph.make_graph``): the
graph a CLI command, the MCP server and the Python API all ask. Each question runs once first, so
the indexes it uses are made, then ``--repeat`` times, and the median is reported. With
``--reference REF`` the questions of ``konstruct/analysis/query.py`` at that git revision are timed
beside the current ones, each run of one and then of the other.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import tempfile
import time
from pathlib import Path
from types import ModuleType
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from query_cases import JAFFLE, LARGE, Case  # noqa: E402
from query_graph import jaffle_graph, load_reference, make_graph  # noqa: E402

from konstruct.analysis import query  # noqa: E402
from konstruct.core.graph import Graph  # noqa: E402


def measure(graph: Graph, cases: list[Case], repeat: int, reference: ModuleType | None) -> dict[str, Any]:
    """The median time of each question, in milliseconds. With a ``reference`` module, each
    question is asked of it and of the current one by turns, so that other work on the machine
    weighs on both alike, and both medians are reported."""
    found: dict[str, Any] = {}
    for name, ask in cases:
        modules = {'current': query} | ({'reference': reference} if reference is not None else {})
        times: dict[str, list[float]] = {label: [] for label in modules}
        for module in modules.values():
            ask(module, graph)
        for _ in range(repeat):
            for label, module in modules.items():
                started = time.perf_counter()
                ask(module, graph)
                times[label].append(time.perf_counter() - started)
        medians = {label: round(1000 * statistics.median(t), 3) for label, t in times.items()}
        found[name] = medians if reference is not None else medians['current']
    return found


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--columns', type=int, default=50_000)
    parser.add_argument('--repeat', type=int, default=25)
    parser.add_argument(
        '--reference', help='a git revision whose questions are timed beside the current ones'
    )
    parser.add_argument('--json', action='store_true')
    arguments = parser.parse_args()
    reference = load_reference(arguments.reference) if arguments.reference else None
    results: dict[str, dict[str, Any]] = {}
    with tempfile.TemporaryDirectory(prefix='konstruct-query-') as directory:
        try:
            results['jaffle_shop'] = measure(
                jaffle_graph(Path(directory)), JAFFLE, arguments.repeat, reference
            )
        except SystemExit as stopped:
            print(f'jaffle_shop skipped: {stopped}', file=sys.stderr)
    models = max(arguments.columns // 20, 11)
    large = make_graph(models=models, columns=20)
    results[f'{models * 20:,} columns'] = measure(large, LARGE, arguments.repeat, reference)
    if arguments.json:
        print(json.dumps(results, indent=2))
        return
    for graph_name, found in results.items():
        print(f'\n{graph_name} (median of {arguments.repeat}, ms)')
        for name, milliseconds in found.items():
            if isinstance(milliseconds, dict):
                before, after = milliseconds['reference'], milliseconds['current']
                print(f'  {name:<22}{before:>10.3f}{after:>10.3f}{before / after:>8.1f}x')
            else:
                print(f'  {name:<22}{milliseconds:>10.3f}')


if __name__ == '__main__':
    main()

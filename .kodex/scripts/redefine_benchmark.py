"""Measure `konstruct redefine`: planning a redefinition and proving it.

The proof builds the project twice in temporary copies, before and after the edits, so the time is
dominated by two builds of the project. The script copies a project, builds it cold and then warm (the
build's cache holds what the first read), and reports the best of several runs of `Project.redefine`,
which runs on the warm cache.

Usage:
    uv run .kodex/scripts/redefine_benchmark.py tests/fixtures/redefine_stack "active customers" \
        --where "order_date >= current_date - 30"
    uv run .kodex/scripts/redefine_benchmark.py examples/jaffle_shop "order amount" --formula "sum(amount) * 2"
"""

from __future__ import annotations

import argparse
import shutil
import tempfile
import time
from pathlib import Path

from konstruct import Project


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument('project', type=Path)
    parser.add_argument('term')
    parser.add_argument('--where')
    parser.add_argument('--formula')
    parser.add_argument('--runs', type=int, default=5)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='konstruct-redefine-bench-') as scratch:
        root = Path(scratch) / 'project'
        shutil.copytree(
            args.project, root, ignore=shutil.ignore_patterns('konstruct-out', 'target', '.git', '*.duckdb')
        )
        project = Project(root)
        started = time.perf_counter()
        graph = project.build(run_dbt=False, warehouses=False).graph
        cold = time.perf_counter() - started
        started = time.perf_counter()
        project.build(run_dbt=False, warehouses=False)
        warm = time.perf_counter() - started
        times = []
        for _ in range(args.runs):
            started = time.perf_counter()
            result = project.redefine(args.term, where=args.where, formula=args.formula)
            times.append(time.perf_counter() - started)
        columns = sum(1 for n in graph.nodes.values() if n.kind == 'column')
        counts = result.certificate['counts']
        print(
            f'{args.project}: {columns} columns, cold build {cold * 1000:.0f} ms, '
            f'warm build {warm * 1000:.0f} ms; '
            f'redefine {min(times) * 1000:.0f} ms (best of {args.runs}), '
            f'{counts["rewritten"]} implementations rewritten, {counts["similar_not_changed"]} similar, '
            f'verdict {result.certificate["verdict"]}'
        )


if __name__ == '__main__':
    main()

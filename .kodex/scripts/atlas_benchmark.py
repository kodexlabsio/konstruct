"""Times the definition atlas (konstruct/analysis/atlas.py and its Rust core, src/atlas/) on
examples/jaffle_shop: reading the features of every metric, and the core's benchmark of them
against the shipped atlas (reading the gzipped file, matching, clustering, differences, nearest
projects), for the project's own metrics and for 1,000 and 10,000 of them. Each is the median of
``--repeat`` runs of wall time, in milliseconds.

Usage:
    uv run .kodex/scripts/atlas_benchmark.py
    uv run .kodex/scripts/atlas_benchmark.py --repeat 15
"""

from __future__ import annotations

import argparse
import json
import shutil
import statistics
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from konstruct import _core  # noqa: E402
from konstruct.analysis.atlas import PACKAGED, definitions  # noqa: E402
from konstruct.engine.build import build  # noqa: E402
from konstruct.engine.config import load_config  # noqa: E402
from konstruct.interfaces.project import Project  # noqa: E402


def median_ms(run: Callable[[], object], repeat: int) -> float:
    times = []
    for _ in range(repeat):
        started = time.perf_counter()
        run()
        times.append((time.perf_counter() - started) * 1000)
    return statistics.median(times)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repeat', type=int, default=9)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='atlas-bench-') as work:
        root = Path(work) / 'jaffle_shop'
        shutil.copytree(
            ROOT / 'examples' / 'jaffle_shop',
            root,
            ignore=shutil.ignore_patterns('target', 'logs', 'konstruct-out', '*.duckdb', '*.duckdb.wal'),
        )
        config = load_config(root, root / 'konstruct-out', trusted=True)
        config.override(run_dbt=False, warehouses=False, plugins=False)
        build(config)
        project = Project(root, plugins=False)
        metrics = project.metric().metrics
        rows = list(definitions(project.graph, metrics))
        atlas = PACKAGED.read_bytes()
        print(f'atlas: {PACKAGED.stat().st_size / 1024:.0f} KiB gzipped')
        print(f'metrics: {len(metrics)}, definitions read: {len(rows)}')
        print(
            f'features of every metric: {median_ms(lambda: list(definitions(project.graph, metrics)), args.repeat):.1f} ms'
        )
        for count in (len(metrics), 1000, 10000):
            request = json.dumps(
                {
                    'metrics': [
                        {
                            'name': m.name,
                            'names': [m.name],
                            'definitions': rows[i % len(rows) : i % len(rows) + 1],
                        }
                        for i, m in ((i, metrics[i % len(metrics)]) for i in range(count))
                    ]
                }
            )
            ms = median_ms(lambda text=request: _core.atlas_benchmark(atlas, text), args.repeat)
            print(f'atlas_benchmark of {count} metrics, with reading the atlas: {ms:.1f} ms')


if __name__ == '__main__':
    main()

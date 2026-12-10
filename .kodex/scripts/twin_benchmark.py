"""Measure `konstruct twin`: rows per second of the generator and the time to calibrate.

It copies the plain SQL and Airflow fixture (`tests/fixtures/plain_sql_twin`), builds its graph, then
makes a twin of N rows (a tenth customers, three tenths orders, six tenths order lines) into a
DuckDB file, with and without targets, and prints the seconds of each phase.

It then draws tables of the same shapes with two generators anyone can write, for comparison: a
loop over rows with Python's `random`, run on a tenth of the rows and scaled, and numpy drawing
whole columns (when numpy is installed), each also loaded into DuckDB. Neither enforces a key, a
foreign key or a target; they only draw.

Usage:
    uv run .kodex/scripts/twin_benchmark.py              # 10,000,000 rows
    uv run .kodex/scripts/twin_benchmark.py 1000000
"""

from __future__ import annotations

import random
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from konstruct import Project

FIXTURE = Path(__file__).resolve().parents[2] / 'tests' / 'fixtures' / 'plain_sql_twin'


def python_loop(total: int) -> float:
    """Seconds to draw the rows of the three tables one at a time with ``random``."""
    customers, orders, lines = total // 10, total * 3 // 10, total * 6 // 10
    rng = random.Random(1)
    segments = ['retail', 'trade', 'online']
    statuses = ['placed', 'shipped', 'cancelled']
    started = time.perf_counter()
    table_a = [(i, rng.choice(segments), rng.randrange(366)) for i in range(customers)]
    table_b = [
        (
            i,
            int(customers * rng.random() ** 1.6),
            rng.choice(statuses),
            rng.randrange(366),
            rng.randrange(900),
        )
        for i in range(orders)
    ]
    table_c = [
        (i, rng.randrange(orders), rng.randrange(50), rng.randrange(1, 6), rng.lognormvariate(3.0, 0.5))
        for i in range(lines)
    ]
    elapsed = time.perf_counter() - started
    assert len(table_a) + len(table_b) + len(table_c) == customers + orders + lines
    return elapsed


def numpy_columns(total: int) -> tuple[float, float] | None:
    """Seconds to draw the same columns with numpy, and to load them into DuckDB as well."""
    try:
        import numpy as np
    except ImportError:
        return None
    import duckdb

    customers, orders, lines = total // 10, total * 3 // 10, total * 6 // 10
    rng = np.random.default_rng(1)
    started = time.perf_counter()
    tables = {
        'a': {
            'id': np.arange(customers),
            'segment': rng.integers(0, 3, customers),
            'at': rng.integers(0, 366, customers),
        },
        'b': {
            'id': np.arange(orders),
            'customer_id': (customers * rng.random(orders) ** 1.6).astype(np.int64),
            'status': rng.integers(0, 3, orders),
            'at': rng.integers(0, 366, orders),
            'shipping': rng.integers(0, 900, orders),
        },
        'c': {
            'id': np.arange(lines),
            'order_id': rng.integers(0, orders, lines),
            'sku': rng.integers(0, 50, lines),
            'quantity': rng.integers(1, 6, lines),
            'price': rng.lognormal(3.0, 0.5, lines),
        },
    }
    drawn = time.perf_counter() - started
    con = duckdb.connect()
    for name, columns in tables.items():
        con.register(f'v_{name}', columns)
        con.execute(f'CREATE TABLE {name} AS SELECT * FROM v_{name}')
    loaded = time.perf_counter() - started
    con.close()
    return drawn, loaded


def main() -> None:
    total = int(sys.argv[1]) if len(sys.argv) > 1 else 10_000_000
    with tempfile.TemporaryDirectory() as scratch:
        root = Path(scratch) / 'shop'
        shutil.copytree(FIXTURE, root)
        project = Project(root)
        project.build(run_dbt=False, warehouses=False)
        counts = {
            'raw.customers': total // 10,
            'raw.orders': total * 3 // 10,
            'raw.order_lines': total * 6 // 10,
        }
        runs: tuple[tuple[str, dict[str, Any]], ...] = (
            ('generate', {}),
            (
                'calibrated',
                {'targets': [f'order_totals.order_total={total * 3}', f'customer_value={total // 10}']},
            ),
        )
        for label, extra in runs:
            result = project.twin(out=Path(scratch) / f'{label}.duckdb', row_counts=counts, **extra)
            seconds = result.seconds
            rows = result.total_rows
            print(f'{label}: {rows:,} rows')
            for phase in ('plan', 'calibrate', 'generate', 'check', 'write', 'total'):
                if phase in seconds:
                    print(f'  {phase:10} {seconds[phase]:8.2f} s')
            print(f'  {rows / seconds["total"]:,.0f} rows/s overall')
            for target in result.targets:
                print(f'  {target.label}: requested {target.requested:,.0f}, achieved {target.achieved:,.0f}')
            Path(scratch, f'{label}.duckdb').unlink()
    loop_rows = max(1000, total // 10)
    loop = python_loop(loop_rows)
    print(f'python loop: {loop_rows:,} rows in {loop:.2f} s, {loop_rows / loop:,.0f} rows/s')
    columns = numpy_columns(total)
    if columns is not None:
        drawn, loaded = columns
        print(f'numpy: {total:,} rows drawn in {drawn:.2f} s ({total / drawn:,.0f} rows/s)')
        print(f'  and loaded into DuckDB in {loaded:.2f} s ({total / loaded:,.0f} rows/s)')


if __name__ == '__main__':
    main()

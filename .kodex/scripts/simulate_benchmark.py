"""Measure `konstruct simulate`: the whole command on the plain SQL and Airflow example, and the
change to the data alone against the same change made with SQL in DuckDB.

It copies the fixture `tests/fixtures/simulate_shop`, builds its graph and runs

    konstruct simulate "raw.orders.amount *= 1.05 where status = 'completed'" --runs 5

on twins of N rows in the tables that refer to no other (the orders are twice that), printing the
seconds of each phase of the command (`seconds` in its report). It then draws a twin of that size,
makes the same change with Konstruct's Rust core, and with an `UPDATE` in DuckDB over the same
tables (loaded beforehand, so the load is not counted against it).

Usage:
    uv run .kodex/scripts/simulate_benchmark.py              # 100,000 rows
    uv run .kodex/scripts/simulate_benchmark.py 1000000
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import time
from pathlib import Path

import duckdb

from konstruct import Project, _core

FIXTURE = Path(__file__).resolve().parents[2] / 'tests' / 'fixtures' / 'simulate_shop'
TEXT = "raw.orders.amount *= 1.05 where status = 'completed'"


def main(rows: int) -> None:
    work = Path(tempfile.mkdtemp(prefix='konstruct-simulate-bench-'))
    try:
        root = work / 'shop'
        shutil.copytree(FIXTURE, root)
        project = Project(root)
        project.build(run_dbt=False, warehouses=False)

        started = time.perf_counter()
        result = project.simulate(TEXT, runs=5, rows=rows, out=work / 'sim')
        whole = time.perf_counter() - started
        print(f'konstruct simulate, 5 runs, {rows:,} rows in each table that refers to no other')
        print(f'  whole command   {whole:7.2f} s  ({len(result.metrics)} metrics, {result.runs} twins)')
        for phase in ('twin', 'runs', 'compare'):
            print(f'  {phase:<14}  {result.seconds[phase]:7.2f} s')

        twin = project.twin(rows=rows, out=work / 'twin.duckdb')
        assert twin.basis is not None
        plan = _core.TwinPlan(twin.basis.plan)
        data = plan.generate(twin.basis.theta)
        order_rows = dict(data.rows())['raw.orders']
        targets = json.dumps([{'table': 'raw.orders', 'column': 'amount'}])
        started = time.perf_counter()
        _core.simulate_apply(data, TEXT, targets, 1, 2**62, 2**62)
        rust = time.perf_counter() - started

        con = duckdb.connect()
        paths = data.write_csv(str(work))
        names = [name for name, _ in data.rows()]
        index = names.index('raw.orders')
        # The amounts are decimals with two places, as the core holds them, so that both do the same
        # arithmetic and the comparison is of like with like.
        con.execute(
            f"CREATE TABLE orders AS SELECT * FROM read_csv('{paths[index]}', types={{'amount': 'DECIMAL(18,2)'}})"
        )
        started = time.perf_counter()
        con.execute(
            "UPDATE orders SET amount = CAST(amount * 1.05 AS DECIMAL(18,2)) WHERE status = 'completed'"
        )
        sql = time.perf_counter() - started
        print(f'\nthe change alone, on {order_rows:,} orders (the core also copies the whole twin)')
        print(f'  Konstruct core  {rust:7.3f} s')
        print(f'  DuckDB UPDATE   {sql:7.3f} s  (in place, on one table)')
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == '__main__':
    main(int(sys.argv[1]) if len(sys.argv) > 1 else 100_000)

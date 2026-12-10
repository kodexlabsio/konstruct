"""Measure `konstruct prove` and `konstruct audit` on a generated shop of N payments.

Usage: uv run .kodex/scripts/proof_benchmark.py [PAYMENTS] [SAMPLE]

The project is tests/fixtures/plain_sql_proof (plain SQL files and an Airflow DAG) over a DuckDB
file with PAYMENTS rows in raw.payments, two thirds of which are settled. It times the build, the
proof (with the phases `prove` records), the audit without data, the sample request, the
openings and the audit of the openings, and prints the sizes of the files.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import duckdb

from konstruct import Project

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / 'tests' / 'fixtures' / 'plain_sql_proof'


def make(root: Path, payments: int) -> None:
    con = duckdb.connect(str(root / 'shop.duckdb'))
    con.execute('create schema raw')
    orders = max(payments // 2, 1)
    con.execute(
        f'create table raw.orders as select i as id, i % 997 as customer_id, '
        f"case when i % 9 = 0 then 'cancelled' else 'shipped' end as status, "
        f"date '2024-01-01' + cast(i % 365 as integer) as placed_on from range(1, {orders + 1}) t(i)"
    )
    con.execute(
        f'create table raw.payments as select i as id, 1 + (i % {orders}) as order_id, '
        f"case when i % 2 = 0 then 'card' else 'wire' end as method, "
        f"case when i % 3 = 0 then 'failed' else 'settled' end as status, "
        f'cast(500 + (i * 7919) % 49500 as bigint) as amount_cents from range(1, {payments + 1}) t(i)'
    )
    con.close()


def timed(label: str, run):  # type: ignore[no-untyped-def]
    start = time.perf_counter()
    result = run()
    print(f'{label:<28}{time.perf_counter() - start:9.2f} s')
    return result


def main() -> None:
    payments = int(sys.argv[1]) if len(sys.argv) > 1 else 1_000_000
    sample = int(sys.argv[2]) if len(sys.argv) > 2 else 100
    with tempfile.TemporaryDirectory(dir='/var/tmp') as tmp:
        root = Path(tmp) / 'shop'
        shutil.copytree(FIXTURE, root)
        make(root, payments)
        git = ['git', '-c', 'commit.gpgsign=false', '-c', 'user.name=B', '-c', 'user.email=b@example.com']
        for args in (['init', '-q'], ['add', '-A'], ['commit', '-q', '-m', 'init']):
            subprocess.run([*git, *args], cwd=root, check=True, capture_output=True)
        project = Project(root)
        timed('build', project.build)
        proved = timed(
            'prove (total)',
            lambda: project.prove('revenue.total_revenue', as_of='2026-09-30', max_rows=payments * 2),
        )
        print(f'  result {proved.result}, {proved.leaves} leaves')
        for phase, seconds in proved.timings.items():
            print(f'  {phase:<26}{seconds:9.2f} s')
        assert proved.path and proved.data_path
        proof_file, data_file = root / proved.path, root / proved.data_path
        print(f'  proof {proof_file.stat().st_size} bytes, data {data_file.stat().st_size} bytes')
        audited = timed('audit (no data)', lambda: project.audit(proof_file))
        assert audited.passed, audited.text()
        requested = timed('audit --sample (request)', lambda: project.audit(proof_file, sample=sample))
        assert requested.request
        opened = timed('prove --open', lambda: project.open_proof(requested.request, data=data_file))
        checked = timed(
            f'audit --data ({sample} rows)',
            lambda: project.audit(proof_file, data=(root / opened.openings).parent),
        )
        assert checked.passed, checked.text()


if __name__ == '__main__':
    main()

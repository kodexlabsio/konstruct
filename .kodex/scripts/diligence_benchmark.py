"""Measure `konstruct diligence pack` and `konstruct diligence verify` against the rows behind them.

Usage: uv run .kodex/scripts/diligence_benchmark.py [CUSTOMERS ...]

For each number of customers, the subscription company of tests/diligence_company.py (plain SQL
files and an Airflow DAG over DuckDB, 21 months of invoice lines and the MRR snapshot) is built,
then packed with no model: the seven standard KPIs mapped, three months of each computed, proven
and signed. It times the pack (with the phases it records), the counterparty's verify without
data, a verify that asks for a sample of 30 rows of each proof, the company's openings of that
sample and the verify of the answers, and prints the rows behind the pack and the sizes of its
files.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import duckdb

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from konstruct import Project  # noqa: E402
from konstruct.analysis import diligence  # noqa: E402
from tests.diligence_company import FIXTURE, load  # noqa: E402

KEY = '07' * 32


def timed(label: str, run: Any) -> Any:
    start = time.perf_counter()
    result = run()
    print(f'  {label:<44}{time.perf_counter() - start:9.2f} s')
    return result


def size(path: Path) -> int:
    return sum(f.stat().st_size for f in path.rglob('*') if f.is_file())


def one(customers: int, base: Path) -> None:
    root = base / f'company-{customers}'
    shutil.copytree(FIXTURE, root)
    timed('make the warehouse', lambda: load(root / 'company.duckdb', customers=customers))
    con = duckdb.connect(str(root / 'company.duckdb'), read_only=True)
    try:
        (lines,) = con.execute('select count(*) from raw.invoice_lines').fetchone()  # type: ignore[misc]
        (snapshot,) = con.execute('select count(*) from raw.customer_mrr').fetchone()  # type: ignore[misc]
    finally:
        con.close()
    print(f'  {customers:,} customers: {lines:,} invoice lines, {snapshot:,} rows of the MRR snapshot')
    git = ['git', '-c', 'commit.gpgsign=false', '-c', 'user.name=B', '-c', 'user.email=b@example.com']
    for args in (['init', '-q'], ['add', '-A'], ['commit', '-q', '-m', 'init']):
        subprocess.run([*git, *args], cwd=root, check=True, capture_output=True)
    (base / 'company.key').write_text(KEY)
    project = Project(root)
    timed('konstruct build', project.build)
    packed = timed(
        'diligence pack (7 KPIs, 3 months, signed)',
        lambda: project.diligence_pack(as_of='2026-09-30', count=3, sign_key=base / 'company.key'),
    )
    for phase, seconds in packed.timings.items():
        print(f'    of which {phase:<38}{seconds:9.2f} s')
    pack = root / packed.directory
    leaves = sum(int(f['leaves']) for k in packed.kpis for f in k.get('figures', []))
    print(f'  {leaves:,} committed rows over {sum(len(k.get("figures", [])) for k in packed.kpis)} proofs')
    checked = timed('diligence verify, no data', lambda: diligence.verify(pack, accept=['nested']))
    assert checked.ok, checked.text()
    asked = timed(
        'diligence verify --sample 30 (requests)',
        lambda: diligence.verify(pack, accept=['nested'], sample=30, seed='ab' * 32),
    )
    requests = base / f'requests-{customers}'
    requests.mkdir()
    for request in asked.requests:
        shutil.copy(request, requests)
    timed('diligence open (the company answers)', lambda: project.diligence_open(requests, None))
    answered = timed(
        'diligence verify --data (the answers checked)',
        lambda: diligence.verify(pack, accept=['nested'], data=requests),
    )
    assert answered.ok, answered.text()
    print(
        f'  pack {size(pack) / 1024:.1f} kB; committed rows kept {size(root / packed.private) / 1e6:.1f} MB'
    )


def main() -> None:
    sizes = [int(a) for a in sys.argv[1:]] or [1_000, 10_000, 100_000]
    with tempfile.TemporaryDirectory(dir='/var/tmp') as tmp:
        for customers in sizes:
            print(f'{customers:,} customers')
            one(customers, Path(tmp))


if __name__ == '__main__':
    main()

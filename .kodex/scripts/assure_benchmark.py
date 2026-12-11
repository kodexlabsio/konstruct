"""Measure `konstruct assure run` and `konstruct assure verify` against the ledger rows behind them.

Usage: uv run .kodex/scripts/assure_benchmark.py [INVOICES ...]

For each number of invoices, the company of tests/assure_company.py (plain SQL files and an
Airflow DAG over DuckDB: a customer master, invoices, the journal, cash receipts, the receivables
ledger and deferred revenue, with its planted misstatements) is built, then audited with no model
at a materiality of 1% of revenue: the five statement lines and the two evidence populations
proved and signed, revenue sampled by monetary unit and vouched to the customer master, the
journal tested, and cash receipts and receivables reconciled to the bank's and the customers'
confirmations through the private data handshake. It times the run (with the phases it records)
and the checker's verify without the data, and prints the ledger rows and the sizes of the files.
"""

from __future__ import annotations

import csv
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
from konstruct.analysis import assure, handshake  # noqa: E402
from tests.assure_company import FIXTURE, load  # noqa: E402

KEY = '07' * 32


def timed(label: str, run: Any) -> Any:
    start = time.perf_counter()
    result = run()
    print(f'  {label:<44}{time.perf_counter() - start:9.2f} s')
    return result


def size(path: Path) -> int:
    return sum(f.stat().st_size for f in path.rglob('*') if f.is_file())


def confirm(project: Project, folder: Path, line: str, items: Any, table: str, key: str, amount: str) -> Any:
    records = folder / f'{line}.csv'
    with records.open('w', newline='') as handle:
        writer = csv.writer(handle)
        writer.writerow(['key'])
        for item, value in items:
            writer.writerow([f'{item}:{float(value):.2f}'])
    handshake.start(
        handshake.Source(file=str(records), column='key'),
        entity='item',
        output=folder / f'{line}.offer.kh',
        state=folder / f'{line}.counterparty.state',
        sum='amount',
        normaliser='exact',
    )
    project.assure_confirm(
        folder / f'{line}.offer.kh',
        table=table,
        key=key,
        amount=amount,
        output=folder / f'{line}.answer.kh',
        state=folder / f'{line}.auditor.state',
    )
    handshake.finish(
        folder / f'{line}.answer.kh',
        state=folder / f'{line}.counterparty.state',
        receipt=folder / f'{line}.receipt.kh',
    )
    total = f'{sum(float(v) for _, v in items):.2f}'
    return assure.Confirmation(folder / f'{line}.receipt.kh', folder / f'{line}.auditor.state', total)


def one(invoices: int, base: Path) -> None:
    root = base / f'company-{invoices}'
    shutil.copytree(FIXTURE, root)
    held = timed('make the warehouse', lambda: load(root / 'company.duckdb', invoices=invoices))
    con = duckdb.connect(str(root / 'company.duckdb'), read_only=True)
    try:
        (journal,) = con.execute('select count(*) from raw.journal_entries').fetchone()  # type: ignore[misc]
        (revenue,) = con.execute(  # type: ignore[misc]
            "select sum(amount) from raw.journal_entries where account = 'revenue'"
        ).fetchone()
    finally:
        con.close()
    print(f'  {invoices:,} invoices: {journal:,} journal lines')
    git = ['git', '-c', 'commit.gpgsign=false', '-c', 'user.name=B', '-c', 'user.email=b@example.com']
    for args in (['init', '-q'], ['add', '-A'], ['commit', '-q', '-m', 'init']):
        subprocess.run([*git, *args], cwd=root, check=True, capture_output=True)
    (base / 'audit.key').write_text(KEY)
    project = Project(root)
    timed('konstruct build', project.build)
    folder = base / f'confirmations-{invoices}'
    folder.mkdir()
    confirmations = timed(
        'the two confirmations (handshake, both sides)',
        lambda: {
            'cash_receipts': confirm(
                project, folder, 'cash_receipts', held['bank'], 'raw.cash_receipts', 'bank_ref', 'amount'
            ),
            'receivables': confirm(
                project,
                folder,
                'receivables',
                held['balances'],
                'raw.ar_ledger',
                'customer_id',
                'open_amount',
            ),
        },
    )
    materiality = round(float(revenue) / 100, 2)
    audited = timed(
        'assure run (no model, signed)',
        lambda: project.assure_run(
            period='FY2026', materiality=materiality, sign_key=base / 'audit.key', confirmations=confirmations
        ),
    )
    for phase, seconds in audited.timings.items():
        print(f'    of which {phase:<38}{seconds:9.2f} s')
    directory = root / audited.directory
    rows = sum(int(line['figure']['leaves']) for line in audited.lines if line.get('figure'))
    print(f'  {rows:,} committed rows in the five lines; sample of {audited.sampling["plan"]["size"]} items')
    print(f'  opinion: {audited.opinion["line"][:100]}')
    checked = timed('assure verify, no data', lambda: assure.verify(directory, public_key=audited.public_key))
    assert checked.ok, checked.text()
    print(
        f'  audit directory {size(directory) / 1e6:.2f} MB; committed rows kept {size(root / audited.private) / 1e6:.1f} MB'
    )


def main() -> None:
    sizes = [int(a) for a in sys.argv[1:]] or [1_000, 10_000, 100_000]
    with tempfile.TemporaryDirectory(prefix='konstruct-assure-bench-') as folder:
        for invoices in sizes:
            print(f'{invoices:,} invoices')
            one(invoices, Path(folder))


if __name__ == '__main__':
    main()

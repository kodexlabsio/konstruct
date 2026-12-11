"""A company's ledger for the tests and the benchmark of ``konstruct assure``: customers, invoices,
the journal that records them, the cash book, the receivables subledger and deferred revenue for
the fiscal year FY2026, generated from a fixed seed. Then the company's own SQL
(``tests/fixtures/assure_company/dags/sql``) is run over it as its close would.

With ``plant``, five misstatements are planted, each one a procedure must find:

- a fictitious invoice to a customer the customer master does not hold (``INV-F001``);
- a revenue entry dated in the year and posted after its end (``JE-ADJ-9001``);
- a duplicate of an invoice's entry (``JE-INV-0100-D``);
- a round-amount manual entry to revenue by a user who rarely posts, at a weekend
  (``JE-MAN-7001``);
- a receipt the bank holds that the cash book does not (``BNK-X999``), in the bank's records.
"""

from __future__ import annotations

import csv
import datetime as dt
import random
import tempfile
from collections.abc import Sequence
from pathlib import Path

import duckdb

FIXTURE = Path(__file__).parent / 'fixtures' / 'assure_company'
PERIOD = 'FY2026'
PERIOD_END = '2026-12-31'
ORDER = (
    'fs_revenue',
    'fs_cost_of_sales',
    'fs_receivables',
    'fs_deferred_revenue',
    'fs_cash_receipts',
    'fs_journal',
    'fs_customers',
)
FICTITIOUS = ('INV-F001', 'C999', '61234.56')
LATE = ('JE-ADJ-9001', '24900.00')
DUPLICATE_OF = 'JE-INV-0100'
ROUND = ('JE-MAN-7001', '50000.00')
UNRECORDED = ('BNK-X999', '18500.00')


def insert(con: duckdb.DuckDBPyConnection, table: str, rows: Sequence[tuple[object, ...]]) -> None:
    """Insert rows through a CSV file, which DuckDB reads far faster than row by row."""
    if not rows:
        return
    with tempfile.NamedTemporaryFile('w', suffix='.csv', newline='', delete=False) as file:
        csv.writer(file).writerows(['' if v is None else v for v in r] for r in rows)
    try:
        con.execute(
            f'insert into {table} select * from read_csv(?, header = false, all_varchar = true, '
            "nullstr = '')",
            [file.name],
        )
    finally:
        Path(file.name).unlink()


def weekday(day: dt.date) -> dt.date:
    """The day, or the Monday after it when it falls at a weekend."""
    while day.weekday() >= 5:
        day += dt.timedelta(days=1)
    return day


def amount(rng: random.Random, low: float, high: float) -> str:
    """An amount with pence that is not round and not just under an approval threshold."""
    while True:
        value = round(rng.uniform(low, high), 2)
        if value % 1000 and not any(t * 0.95 <= value < t for t in (10_000, 25_000, 100_000)):
            return f'{value:.2f}'


def load(path: Path, invoices: int = 1200, seed: int = 7, plant: bool = True) -> dict[str, object]:
    """Write the raw tables to the DuckDB file ``path``, run the company's models over them, and
    return what the counterparties hold: the bank's receipts (``bank``: reference and amount) and
    the customers' balances (``balances``: customer and balance)."""
    rng = random.Random(seed)
    con = duckdb.connect(str(path))
    try:
        con.execute('create schema if not exists raw')
        con.execute(
            'create or replace table raw.customers (customer_id varchar, name varchar, email varchar)'
        )
        con.execute(
            'create or replace table raw.invoices (invoice_id varchar, customer_id varchar, '
            'invoice_date date, amount decimal(14, 2), period varchar)'
        )
        con.execute(
            'create or replace table raw.journal_entries (entry_id varchar, line_no integer, period varchar, '
            'account varchar, amount decimal(14, 2), entry_date date, posted_at timestamp, user_id varchar, '
            'source varchar, reference varchar, customer_id varchar, description varchar)'
        )
        con.execute(
            'create or replace table raw.cash_receipts (receipt_id varchar, bank_ref varchar, '
            'invoice_id varchar, customer_id varchar, received_on date, amount decimal(14, 2), period varchar)'
        )
        con.execute(
            'create or replace table raw.ar_ledger (invoice_id varchar, customer_id varchar, '
            'open_amount decimal(14, 2), period varchar)'
        )
        con.execute(
            'create or replace table raw.deferred_revenue (contract_id varchar, customer_id varchar, '
            'amount decimal(14, 2), period varchar)'
        )
        customers = [f'C{i:03d}' for i in range(1, 61)]
        insert(
            con,
            'raw.customers',
            [(c, f'Customer {c}', f'accounts@{c.lower()}.example') for c in customers],
        )
        start = dt.date(2026, 1, 1)
        rows_invoices: list[tuple[object, ...]] = []
        journal: list[tuple[object, ...]] = []
        receipts: list[tuple[object, ...]] = []
        ledger: list[tuple[object, ...]] = []

        def entry(
            entry_id: str,
            lines: list[tuple[str, str]],
            day: dt.date,
            posted: dt.datetime,
            user: str,
            source: str,
            reference: str | None,
            customer: str | None,
            description: str,
        ) -> None:
            for number, (account, value) in enumerate(lines, 1):
                journal.append(
                    (
                        entry_id,
                        number,
                        PERIOD,
                        account,
                        value,
                        day,
                        posted.isoformat(sep=' '),
                        user,
                        source,
                        reference,
                        customer,
                        description,
                    )
                )

        for n in range(1, invoices + 1):
            invoice = f'INV-{n:04d}'
            customer = rng.choice(customers)
            day = weekday(start + dt.timedelta(days=rng.randrange(0, 360)))
            if day.year > 2026:
                day = dt.date(2026, 12, 30)
            value = amount(rng, 800, 11_000)
            rows_invoices.append((invoice, customer, day, value, PERIOD))
            posted = dt.datetime.combine(day, dt.time(9, rng.randrange(0, 60)))
            entry(
                f'JE-{invoice}',
                [('receivables', value), ('revenue', value)],
                day,
                posted,
                'system',
                'system',
                invoice,
                customer,
                f'invoice {invoice}',
            )
            paid = weekday(day + dt.timedelta(days=rng.choice((14, 30, 45))))
            if rng.random() < 0.85 and paid <= dt.date(2026, 12, 31):
                receipt = f'R-{n:04d}'
                receipts.append((receipt, f'BNK{n:05d}', invoice, customer, paid, value, PERIOD))
                entry(
                    f'JE-{receipt}',
                    [('cash', value), ('receivables', value)],
                    paid,
                    dt.datetime.combine(paid, dt.time(15, rng.randrange(0, 60))),
                    'system',
                    'system',
                    invoice,
                    customer,
                    f'receipt {receipt}',
                )
            else:
                ledger.append((invoice, customer, value, PERIOD))
        for month in range(1, 13):
            last = dt.date(2026, month, 28)
            while last.weekday() >= 5:
                last -= dt.timedelta(days=1)
            user = 'a.smith' if month % 2 else 'b.jones'
            cost = amount(rng, 150_000, 240_000)
            entry(
                f'JE-COS-{month:02d}',
                [('cost_of_sales', cost), ('payables', cost)],
                last,
                dt.datetime.combine(last, dt.time(17, 30)),
                user,
                'manual',
                None,
                None,
                f'cost of sales for month {month}',
            )
        deferred = [
            (f'K-{i:03d}', rng.choice(customers), amount(rng, 2_000, 30_000), PERIOD) for i in range(25)
        ]
        if plant:
            invoice, customer, value = FICTITIOUS
            day = dt.date(2026, 11, 20)
            rows_invoices.append((invoice, customer, day, value, PERIOD))
            entry(
                f'JE-{invoice}',
                [('receivables', value), ('revenue', value)],
                day,
                dt.datetime.combine(day, dt.time(9, 12)),
                'system',
                'system',
                invoice,
                customer,
                f'invoice {invoice}',
            )
            ledger.append((invoice, customer, value, PERIOD))
            late, value = LATE
            entry(
                late,
                [('receivables', value), ('revenue', value)],
                dt.date(2026, 12, 31),
                dt.datetime(2027, 1, 4, 10, 15),
                'a.smith',
                'manual',
                None,
                None,
                'year end revenue adjustment',
            )
            original = [r for r in journal if r[0] == DUPLICATE_OF]
            for row in original:
                posted = dt.datetime.fromisoformat(str(row[6])) + dt.timedelta(days=1)
                journal.append((f'{DUPLICATE_OF}-D', *row[1:6], posted.isoformat(sep=' '), *row[7:]))
            manual, value = ROUND
            day = dt.date(2026, 11, 14)
            entry(
                manual,
                [('receivables', value), ('revenue', value)],
                day,
                dt.datetime.combine(day, dt.time(11, 0)),
                'j.doe',
                'manual',
                None,
                None,
                'revenue adjustment',
            )
        insert(con, 'raw.invoices', rows_invoices)
        insert(con, 'raw.journal_entries', journal)
        insert(con, 'raw.cash_receipts', receipts)
        insert(con, 'raw.ar_ledger', ledger)
        insert(con, 'raw.deferred_revenue', deferred)
        for name in ORDER:
            con.execute(f'drop table if exists main.{name}')
            con.execute((FIXTURE / 'dags' / 'sql' / f'{name}.sql').read_text())
    finally:
        con.close()
    bank = [(r[1], str(r[5])) for r in receipts]
    if plant:
        bank.append(UNRECORDED)
    balances: dict[str, float] = {}
    for row in ledger:
        holder = str(row[1])
        if holder in customers:
            balances[holder] = round(balances.get(holder, 0.0) + float(str(row[2])), 2)
    return {'bank': bank, 'balances': sorted((c, f'{v:.2f}') for c, v in balances.items())}

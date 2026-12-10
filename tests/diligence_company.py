"""A subscription company's warehouse for the tests and the benchmark of ``konstruct diligence``:
customers, the invoice lines of their subscriptions with one-off and services charges beside them,
refunds, and the billing system's snapshot of each customer's MRR now and twelve months before,
with expansions, downgrades and cancellations. Generated from a fixed seed, then the company's
own SQL (``tests/fixtures/diligence_saas/dags/sql``) is run over it as its pipeline would."""

from __future__ import annotations

import csv
import datetime as dt
import random
import tempfile
from pathlib import Path

import duckdb

FIXTURE = Path(__file__).parent / 'fixtures' / 'diligence_saas'
FIRST = dt.date(2025, 1, 1)
MONTHS = 21
"""January 2025 to September 2026."""
ORDER = (
    'kpi_revenue',
    'kpi_arr',
    'kpi_retention',
    'kpi_margin',
    'customer_revenue',
    'kpi_concentration',
    'top_customers',
)


def month(index: int) -> dt.date:
    year, offset = divmod(FIRST.month - 1 + index, 12)
    return dt.date(FIRST.year + year, offset + 1, 1)


def insert(con: duckdb.DuckDBPyConnection, table: str, rows: list[tuple[object, ...]]) -> None:
    """Insert rows through a CSV file, which DuckDB reads far faster than row by row."""
    if not rows:
        return
    with tempfile.NamedTemporaryFile('w', suffix='.csv', newline='', delete=False) as file:
        csv.writer(file).writerows(rows)
    try:
        con.execute(
            f'insert into {table} select * from read_csv(?, header = false, all_varchar = true)', [file.name]
        )
    finally:
        Path(file.name).unlink()


def load(path: Path, customers: int = 60, seed: int = 11) -> None:
    """Write the raw tables to the DuckDB file ``path`` and run the company's models over them."""
    rng = random.Random(seed)
    mrr: dict[int, list[int]] = {}
    con = duckdb.connect(str(path))
    try:
        con.execute('create schema if not exists raw')
        con.execute(
            'create or replace table raw.customers '
            '(customer_id integer, name varchar, email varchar, segment varchar, signed_on date)'
        )
        con.execute(
            'create or replace table raw.invoice_lines (line_id integer, customer_id integer, period date, '
            'line_type varchar, amount decimal(12, 2), cost decimal(12, 2))'
        )
        con.execute(
            'create or replace table raw.refunds '
            '(refund_id integer, customer_id integer, period date, amount decimal(12, 2))'
        )
        con.execute(
            'create or replace table raw.customer_mrr (customer_id integer, period date, '
            'mrr_year_ago decimal(12, 2), mrr_now decimal(12, 2))'
        )
        people: list[tuple[object, ...]] = []
        for customer in range(1, customers + 1):
            start = rng.randrange(0, MONTHS - 2)
            base = rng.choice((200, 400, 800, 1500, 3000)) * (5 if customer % 17 == 0 else 1)
            plan = [0] * MONTHS
            level = base
            ended = rng.random() < 0.2
            end = rng.randrange(start + 2, MONTHS) if ended else MONTHS
            for index in range(start, end):
                if index > start and rng.random() < 0.06:
                    level = int(level * rng.choice((0.5, 0.75, 1.25, 1.5)))
                plan[index] = level
            mrr[customer] = plan
            people.append(
                (
                    customer,
                    f'Customer {customer}',
                    f'buyer{customer}@client{customer}.example',
                    'enterprise' if base >= 3000 else 'mid-market',
                    month(start),
                )
            )
        insert(con, 'raw.customers', people)
        lines: list[tuple[object, ...]] = []
        refunds: list[tuple[object, ...]] = []
        for customer, plan in mrr.items():
            for index, amount in enumerate(plan):
                if not amount:
                    continue
                lines.append((len(lines) + 1, customer, month(index), 'subscription', amount, amount // 4))
                if rng.random() < 0.08:
                    lines.append((len(lines) + 1, customer, month(index), 'one_off', amount * 2, amount))
                if rng.random() < 0.1:
                    fee = rng.choice((500, 1200, 2500))
                    lines.append((len(lines) + 1, customer, month(index), 'services', fee, fee * 3 // 5))
                if rng.random() < 0.03:
                    refunds.append((len(refunds) + 1, customer, month(index), amount // 2))
        insert(con, 'raw.invoice_lines', lines)
        insert(con, 'raw.refunds', refunds)
        snapshot: list[tuple[object, ...]] = []
        for index in range(12, MONTHS):
            for customer, plan in mrr.items():
                before, now = plan[index - 12], plan[index]
                if before or now:
                    snapshot.append((customer, month(index), before, now))
        insert(con, 'raw.customer_mrr', snapshot)
        for name in ORDER:
            con.execute(f'drop table if exists main.{name}')
            con.execute((FIXTURE / 'dags' / 'sql' / f'{name}.sql').read_text())
    finally:
        con.close()

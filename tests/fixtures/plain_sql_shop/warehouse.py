"""The DuckDB warehouse of the plain_sql_shop fixture: two weeks of orders and the payments for them.

The first week is ordinary. In the second, the gift card loader stops after the Tuesday, and the
coupon orders of the web channel are paid at half the amount, so the money that comes in falls for
two reasons that the code, not the dashboard, tells apart.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import duckdb

WEEK_A = ('2026-01-05', '2026-01-11')
WEEK_B = ('2026-01-12', '2026-01-18')
GIFT_CARD_STOPS = dt.datetime(2026, 1, 13, 14, 0, 0)
"""The last moment a gift card payment is recorded in the second week (a Tuesday)."""

METHODS = ('card', 'gift_card', 'bank')
CHANNELS = ('web', 'store')


def build(path: Path) -> None:
    """Write the warehouse at ``path``: ``landing.payments_export`` and ``raw.orders``; the SQL files
    of the fixture build the rest."""
    con = duckdb.connect(str(path))
    try:
        con.execute('create schema landing')
        con.execute('create schema raw')
        con.execute('create schema reporting')
        con.execute(
            'create table raw.orders (order_id int, customer_id int, order_date date, channel varchar, '
            'coupon_code varchar, status varchar)'
        )
        con.execute(
            'create table landing.payments_export (payment_id int, order_id int, method varchar, '
            'amount decimal(10, 2), paid_at timestamp)'
        )
        orders: list[tuple[object, ...]] = []
        payments: list[tuple[object, ...]] = []
        order_id = payment_id = 0
        for week, start in ((0, dt.date(2026, 1, 5)), (1, dt.date(2026, 1, 12))):
            for day in range(7):
                date = start + dt.timedelta(days=day)
                for n in range(12):
                    order_id += 1
                    channel = CHANNELS[n % 2]
                    coupon = 'SAVE10' if n % 3 == 0 else None
                    status = 'cancelled' if n == 11 else ('returned' if n == 10 else 'completed')
                    orders.append((order_id, 1000 + order_id % 97, date, channel, coupon, status))
                    for k in range(2):
                        payment_id += 1
                        method = METHODS[(n + k) % 3]
                        amount = 10 + n + 5 * k
                        if week == 1 and coupon is not None and channel == 'web':
                            amount = amount // 2
                        paid = dt.datetime.combine(date, dt.time(8 + n, 0))
                        if week == 1 and method == 'gift_card' and paid > GIFT_CARD_STOPS:
                            continue
                        payments.append((payment_id, order_id, method, amount, paid))
        con.executemany('insert into raw.orders values (?, ?, ?, ?, ?, ?)', orders)
        con.executemany('insert into landing.payments_export values (?, ?, ?, ?, ?)', payments)
    finally:
        con.close()

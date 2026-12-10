"""Measure `konstruct whymoved` on generated sales data of 1 and 10 million rows.

The project is plain SQL (no dbt): raw.orders (one row per order, with a channel, a coupon, a
region and a status) and raw.payments (the payments of the orders, with a method and an amount),
and reporting.order_revenue, one row per order with the money received for it. The second week is
the first with the gift card payments stopped after the Tuesday and the coupon payments of the web
channel halved. For each size it records, for the metric ``order_revenue.revenue`` from week one
to week two:

* the whole command (``Project.whymoved``): copying the sources into the sandbox, profiling their
  columns, the query that sums the metric over every combination of source-column values for both
  periods, the decomposition and the search in the Rust core, and the path of each segment;
* the part of it spent in the Rust core (the Shapley and shift-share arithmetic, the search over
  the lattice and the attribution), and the number of cells it was given;
* for comparison, the slice an analyst would run first: the same sum by one dimension for the two
  weeks as one DuckDB query on the warehouse directly, which answers none of the questions the
  decomposition does (the loader, the path, the exact split over several columns).

Run `uv run .kodex/scripts/whymoved_benchmark.py --work DIR 1000000 10000000`; DIR (under
/var/tmp, say) holds the generated warehouses and is not removed.
"""

from __future__ import annotations

import argparse
import json
import statistics
import time
from pathlib import Path

import duckdb

from konstruct import Project
from konstruct.analysis import whymoved as module

WEEK_A = '2026-01-05..2026-01-11'
WEEK_B = '2026-01-12..2026-01-18'


def generate(root: Path, payments: int) -> None:
    """The warehouse and the SQL file that builds the metric's table."""
    root.mkdir(parents=True, exist_ok=True)
    (root / 'sql').mkdir(exist_ok=True)
    (root / 'sql' / 'order_revenue.sql').write_text(
        """create or replace table reporting.order_revenue as
select o.order_id, o.order_date, o.channel, o.coupon_code, o.region, o.status,
       coalesce(sum(p.amount), 0) as revenue
from raw.orders as o
left join raw.payments as p on p.order_id = o.order_id
where o.status <> 'cancelled'
group by o.order_id, o.order_date, o.channel, o.coupon_code, o.region, o.status;
"""
    )
    path = root / 'shop.duckdb'
    path.unlink(missing_ok=True)
    orders = payments // 2
    con = duckdb.connect(str(path))
    con.execute('create schema raw')
    con.execute('create schema reporting')
    con.execute(
        f"""
        create table raw.orders as
        select i as order_id,
               date '2026-01-05' + cast(hash(i) % 14 as integer) as order_date,
               ['web', 'store'][1 + cast(hash(i + 1) % 2 as integer)] as channel,
               case when hash(i + 2) % 3 = 0 then 'SAVE10' end as coupon_code,
               'r' || cast(hash(i + 3) % 10 as varchar) as region,
               ['completed', 'completed', 'returned', 'cancelled'][1 + cast(hash(i + 4) % 4 as integer)] as status
        from range({orders}) t(i)
        """
    )
    con.execute(
        f"""
        create table raw.payments as
        select i as payment_id, cast(hash(i + 5) % {orders} as integer) as order_id,
               ['card', 'gift_card', 'bank', 'voucher'][1 + cast(hash(i + 6) % 4 as integer)] as method,
               cast(10 + cast(hash(i + 7) % 37 as integer) as decimal(10, 2)) as amount
        from range({payments}) t(i)
        """
    )
    # The second week: gift cards stop after the Tuesday, web coupon payments are halved.
    con.execute(
        """
        delete from raw.payments p using raw.orders o
        where o.order_id = p.order_id and p.method = 'gift_card'
          and o.order_date > date '2026-01-13'
        """
    )
    con.execute(
        """
        update raw.payments p set amount = amount / 2
        from raw.orders o
        where o.order_id = p.order_id and o.channel = 'web' and o.coupon_code is not null
          and o.order_date >= date '2026-01-12'
        """
    )
    con.execute((root / 'sql' / 'order_revenue.sql').read_text())
    con.close()


def measure(root: Path, payments: int, repeat: int) -> dict[str, object]:
    generate(root, payments)
    project = Project(root)
    project.build()
    core_seconds: list[float] = []
    original = module._why_moved

    def timed(*args: object) -> object:
        started = time.perf_counter()
        try:
            return original(*args)  # type: ignore[arg-type]
        finally:
            core_seconds.append(time.perf_counter() - started)

    module._why_moved = timed  # type: ignore[assignment]
    walls: list[float] = []
    result = None
    try:
        for _ in range(repeat):
            started = time.perf_counter()
            result = project.whymoved('order_revenue.revenue', WEEK_A, WEEK_B, max_rows=payments * 2)
            walls.append(time.perf_counter() - started)
    finally:
        module._why_moved = original  # type: ignore[assignment]
    assert result is not None
    con = duckdb.connect(str(root / 'shop.duckdb'), read_only=True)
    slices: list[float] = []
    for _ in range(repeat):
        started = time.perf_counter()
        con.execute(
            """
            select p.method,
                   sum(p.amount) filter (where o.order_date < date '2026-01-12'),
                   sum(p.amount) filter (where o.order_date >= date '2026-01-12')
            from raw.orders o join raw.payments p using (order_id)
            where o.status <> 'cancelled' group by 1
            """
        ).fetchall()
        slices.append(time.perf_counter() - started)
    con.close()
    return {
        'payments': payments,
        'orders': payments // 2,
        'whymoved_s': round(statistics.median(walls), 2),
        'rust_core_s': round(statistics.median(core_seconds), 4),
        'cells': result.cells,
        'dimensions': len(result.dimensions),
        'segments_scored': result.scored,
        'one_slice_s': round(statistics.median(slices), 2),
        'change': result.change,
        'explained_share': result.explained_share,
        'top': [c.label() for c in result.contributors[:2]],
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument('sizes', nargs='*', type=int, default=[1_000_000, 10_000_000], help='payment rows')
    parser.add_argument('--work', type=Path, required=True, help='a directory for the generated warehouses')
    parser.add_argument('--repeat', type=int, default=3, help='runs per size; the median is reported')
    args = parser.parse_args()
    for size in args.sizes:
        print(json.dumps(measure(args.work / f'rows{size}', size, args.repeat)), flush=True)


if __name__ == '__main__':
    main()

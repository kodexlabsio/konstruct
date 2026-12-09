"""Measure `konstruct joins` against declared foreign keys, and against the exact approach.

For each dataset it builds a DuckDB warehouse with no declared keys, builds a graph of it, runs
``Project.joins`` and scores the proposals against the foreign keys the dataset's specification
declares (single-column ones; composite keys are not counted): precision and recall at each
confidence, with and without names. It then times the exact approach on the same columns: the
distinct values of every column read into Python sets, and for every pair of a unique key and a
column of the same kind the exact containment by set intersection.

    uv run python .kodex/scripts/joins_benchmark.py tpch tpcds jaffle

The datasets are TPC-H and TPC-DS from DuckDB's ``tpch`` and ``tpcds`` extensions (``--sf`` is
their scale factor) and the seeds of ``examples/jaffle_shop``. Their foreign keys are the ones in
the TPC specifications' schemas, written out below.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import duckdb

from konstruct import Project

ROOT = Path(__file__).resolve().parents[2]

TPCH = """
nation.n_regionkey region.r_regionkey
supplier.s_nationkey nation.n_nationkey
customer.c_nationkey nation.n_nationkey
partsupp.ps_partkey part.p_partkey
partsupp.ps_suppkey supplier.s_suppkey
orders.o_custkey customer.c_custkey
lineitem.l_orderkey orders.o_orderkey
lineitem.l_partkey part.p_partkey
lineitem.l_suppkey supplier.s_suppkey
"""

JAFFLE = """
raw_orders.user_id raw_customers.id
raw_payments.order_id raw_orders.id
"""

_DATE = 'd_date_sk'
_TIME = 't_time_sk'
_ITEM = 'i_item_sk'
_CUST = 'c_customer_sk'
_CDEMO = 'cd_demo_sk'
_HDEMO = 'hd_demo_sk'
_ADDR = 'ca_address_sk'
_TARGETS = {
    'date': 'date_dim.d_date_sk',
    'time': 'time_dim.t_time_sk',
    'item': 'item.i_item_sk',
    'customer': 'customer.c_customer_sk',
    'cdemo': 'customer_demographics.cd_demo_sk',
    'hdemo': 'household_demographics.hd_demo_sk',
    'addr': 'customer_address.ca_address_sk',
    'store': 'store.s_store_sk',
    'promo': 'promotion.p_promo_sk',
    'reason': 'reason.r_reason_sk',
    'callcenter': 'call_center.cc_call_center_sk',
    'page': 'catalog_page.cp_catalog_page_sk',
    'shipmode': 'ship_mode.sm_ship_mode_sk',
    'warehouse': 'warehouse.w_warehouse_sk',
    'webpage': 'web_page.wp_web_page_sk',
    'website': 'web_site.web_site_sk',
    'income': 'income_band.ib_income_band_sk',
}
_TPCDS = {
    'store_sales': 'ss_sold_date_sk:date ss_sold_time_sk:time ss_item_sk:item ss_customer_sk:customer '
    'ss_cdemo_sk:cdemo ss_hdemo_sk:hdemo ss_addr_sk:addr ss_store_sk:store ss_promo_sk:promo',
    'store_returns': 'sr_returned_date_sk:date sr_return_time_sk:time sr_item_sk:item '
    'sr_customer_sk:customer sr_cdemo_sk:cdemo sr_hdemo_sk:hdemo sr_addr_sk:addr sr_store_sk:store '
    'sr_reason_sk:reason',
    'catalog_sales': 'cs_sold_date_sk:date cs_sold_time_sk:time cs_ship_date_sk:date '
    'cs_bill_customer_sk:customer cs_bill_cdemo_sk:cdemo cs_bill_hdemo_sk:hdemo cs_bill_addr_sk:addr '
    'cs_ship_customer_sk:customer cs_ship_cdemo_sk:cdemo cs_ship_hdemo_sk:hdemo cs_ship_addr_sk:addr '
    'cs_call_center_sk:callcenter cs_catalog_page_sk:page cs_ship_mode_sk:shipmode '
    'cs_warehouse_sk:warehouse cs_item_sk:item cs_promo_sk:promo',
    'catalog_returns': 'cr_returned_date_sk:date cr_returned_time_sk:time cr_item_sk:item '
    'cr_refunded_customer_sk:customer cr_refunded_cdemo_sk:cdemo cr_refunded_hdemo_sk:hdemo '
    'cr_refunded_addr_sk:addr cr_returning_customer_sk:customer cr_returning_cdemo_sk:cdemo '
    'cr_returning_hdemo_sk:hdemo cr_returning_addr_sk:addr cr_call_center_sk:callcenter '
    'cr_catalog_page_sk:page cr_ship_mode_sk:shipmode cr_warehouse_sk:warehouse cr_reason_sk:reason',
    'web_sales': 'ws_sold_date_sk:date ws_sold_time_sk:time ws_ship_date_sk:date ws_item_sk:item '
    'ws_bill_customer_sk:customer ws_bill_cdemo_sk:cdemo ws_bill_hdemo_sk:hdemo ws_bill_addr_sk:addr '
    'ws_ship_customer_sk:customer ws_ship_cdemo_sk:cdemo ws_ship_hdemo_sk:hdemo ws_ship_addr_sk:addr '
    'ws_web_page_sk:webpage ws_web_site_sk:website ws_ship_mode_sk:shipmode '
    'ws_warehouse_sk:warehouse ws_promo_sk:promo',
    'web_returns': 'wr_returned_date_sk:date wr_returned_time_sk:time wr_item_sk:item '
    'wr_refunded_customer_sk:customer wr_refunded_cdemo_sk:cdemo wr_refunded_hdemo_sk:hdemo '
    'wr_refunded_addr_sk:addr wr_returning_customer_sk:customer wr_returning_cdemo_sk:cdemo '
    'wr_returning_hdemo_sk:hdemo wr_returning_addr_sk:addr wr_web_page_sk:webpage wr_reason_sk:reason',
    'inventory': 'inv_date_sk:date inv_item_sk:item inv_warehouse_sk:warehouse',
    'customer': 'c_current_cdemo_sk:cdemo c_current_hdemo_sk:hdemo c_current_addr_sk:addr '
    'c_first_shipto_date_sk:date c_first_sales_date_sk:date',
    'household_demographics': 'hd_income_band_sk:income',
    'store': 's_closed_date_sk:date',
    'call_center': 'cc_closed_date_sk:date cc_open_date_sk:date',
    'catalog_page': 'cp_start_date_sk:date cp_end_date_sk:date',
    'web_site': 'web_open_date_sk:date web_close_date_sk:date',
    'web_page': 'wp_creation_date_sk:date wp_access_date_sk:date wp_customer_sk:customer',
    'promotion': 'p_start_date_sk:date p_end_date_sk:date p_item_sk:item',
}


def tpcds_keys() -> str:
    lines = []
    for table, columns in _TPCDS.items():
        for entry in columns.split():
            column, target = entry.split(':')
            lines.append(f'{table}.{column} {_TARGETS[target]}')
    return '\n'.join(lines)


def truth(text: str) -> set[tuple[str, str]]:
    pairs = set()
    for line in text.split('\n'):
        if line.strip():
            a, b = line.split()
            pairs.add((a, b))
    return pairs


def make(name: str, directory: Path, sf: float) -> tuple[Path, set[tuple[str, str]]]:
    """A project directory for ``name`` and the foreign keys it declares."""
    directory.mkdir(parents=True, exist_ok=True)
    if name == 'jaffle':
        seeds = directory / 'seeds'
        seeds.mkdir(exist_ok=True)
        for source in (ROOT / 'examples' / 'jaffle_shop' / 'seeds').glob('*.csv'):
            (seeds / source.name).write_bytes(source.read_bytes())
        (directory / 'dbt_project.yml').write_text(
            "name: jaffle\nversion: '1'\nprofile: jaffle\nseed-paths: ['seeds']\n"
        )
        return directory, truth(JAFFLE)
    database = directory / 'warehouse.duckdb'
    con = duckdb.connect(str(database))
    con.execute(f'install {name}')
    con.execute(f'load {name}')
    con.execute(f'call {"dbgen" if name == "tpch" else "dsdgen"}(sf={sf})')
    con.close()
    (directory / 'konstruct.toml').write_text('[[warehouse]]\ntype = "duckdb"\npath = "warehouse.duckdb"\n')
    return directory, truth(TPCH if name == 'tpch' else tpcds_keys())


def short(label: str) -> str:
    return label.rsplit('.', 1)[-1] if '.' in label else label


def score(
    proposals: list[tuple[str, str]], declared: set[tuple[str, str]], available: set[str]
) -> tuple[int, int, int]:
    """True positives, proposals and declared keys whose columns both exist."""
    reachable = {p for p in declared if p[0] in available and p[1] in available}
    return len({p for p in proposals if p in declared}), len(set(proposals)), len(reachable)


def exact(database: Path, minimum: float) -> tuple[float, float, int, set[tuple[str, str]]]:
    """The exact approach: the distinct values of every column in Python sets, then, for every
    unique column and every column of the same kind, the exact share of one in the other."""
    con = duckdb.connect(str(database), read_only=True)
    tables = [r[0] for r in con.execute('show tables').fetchall()]
    columns: list[tuple[str, str, str]] = []
    for table in tables:
        for name, kind in con.execute(
            f"select column_name, data_type from information_schema.columns where table_name = '{table}'"
        ).fetchall():
            if not re.search(r'float|double|bool|date|time|interval|decimal', kind, re.IGNORECASE):
                columns.append((table, name, kind))
    started = time.perf_counter()
    values: dict[tuple[str, str], tuple[set[object], int]] = {}
    for table, name, _kind in columns:
        rows = con.execute(f'select "{name}" from "{table}" where "{name}" is not null').fetchall()
        values[table, name] = ({r[0] for r in rows}, len(rows))
    loaded = time.perf_counter() - started
    con.close()
    kinds = {(t, n): ('int' if 'int' in k.lower() else 'text') for t, n, k in columns}
    started = time.perf_counter()
    found: set[tuple[str, str]] = set()
    pairs = 0
    keys = [c for c, (v, rows) in values.items() if len(v) >= 2 and len(v) == rows]
    for a, (va, _) in values.items():
        if len(va) < 2:
            continue
        for b in keys:
            if a == b or kinds[a] != kinds[b] or (a[0] == b[0] and len(va) == values[a][1]):
                continue
            pairs += 1
            if len(va & values[b][0]) / len(va) >= minimum:
                found.add((f'{a[0]}.{a[1]}', f'{b[0]}.{b[1]}'))
    return loaded, time.perf_counter() - started, pairs, found


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('datasets', nargs='*', default=['tpch', 'tpcds', 'jaffle'])
    parser.add_argument('--sf', type=float, default=0.1)
    parser.add_argument('--rows', type=int, default=0, help='rows read per table (0 for all)')
    args = parser.parse_args()
    for name in args.datasets:
        with tempfile.TemporaryDirectory(prefix='konstruct-joins-') as scratch:
            directory, declared = make(name, Path(scratch) / name, args.sf)
            subprocess.run(
                [str(Path(sys.executable).parent / 'konstruct'), 'build', str(directory)],
                check=True,
                stderr=subprocess.STDOUT,
                stdout=subprocess.PIPE,
            )
            print(f'## {name} (scale factor {args.sf})' if name != 'jaffle' else '## jaffle_shop seeds')
            project = Project(directory)
            for names in (True, False):
                started = time.perf_counter()
                result = project.joins(rows=args.rows, names=names, min_confidence='low')
                wall = time.perf_counter() - started
                available = {f'{short(j.referring.relation)}.{j.referring.name}' for j in result.joins}
                available |= {f'{short(j.key.relation)}.{j.key.name}' for j in result.joins}
                graph_columns = {
                    f'{short(project.graph.label(r))}.{c.name}'
                    for r in project.graph.relations()
                    for c in project.graph.columns_of(r.id)
                }
                label = 'with names' if names else 'data only'
                stats = result.stats
                print(
                    f'{label}: {stats["columns"]} columns, {stats["pairs"]} pairs of a kind that can '
                    f'join, {stats["compared"]} compared, wall {wall:.2f}s '
                    f'(read {stats["read_ms"]} ms, search {stats["search_ms"]} ms)'
                )
                for level in ('high', 'medium', 'low'):
                    kept = {
                        (
                            f'{short(j.referring.relation)}.{j.referring.name}',
                            f'{short(j.key.relation)}.{j.key.name}',
                        )
                        for j in result.joins
                        if {'high': 0, 'medium': 1, 'low': 2}[j.confidence]
                        <= {'high': 0, 'medium': 1, 'low': 2}[level]
                    }
                    hits, proposed, reachable = score(list(kept), declared, graph_columns)
                    precision = hits / proposed if proposed else 1.0
                    recall = hits / reachable if reachable else 1.0
                    print(
                        f'  confidence {level} or better: {proposed} proposed, {hits} of {reachable} '
                        f'declared found, precision {precision:.3f}, recall {recall:.3f}'
                    )
            if name != 'jaffle':
                loaded, compared, pairs, found = exact(directory / 'warehouse.duckdb', 0.95)
                print(
                    f'exact sets: load {loaded:.2f}s, {pairs} pairs compared in {compared:.2f}s, '
                    f'{len(found)} pairs contained'
                )


if __name__ == '__main__':
    main()

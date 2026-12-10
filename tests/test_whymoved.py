"""`konstruct whymoved`: why a metric moved between two periods, split exactly over the source rows.

Two projects: one with no dbt in it at all (plain SQL files and an Airflow DAG over a DuckDB file
the test builds, ``tests/fixtures/plain_sql_shop``), and the jaffle_shop example, whose second period
is made by changing a copy of its data.
"""

from __future__ import annotations

import importlib.util
import json
import math
import shutil
import subprocess
from pathlib import Path
from types import ModuleType
from typing import Any

import duckdb
import pytest
from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st

from konstruct import Project
from konstruct.analysis.query import QueryError
from konstruct.analysis.whymoved import WhyMoved, parse_period
from konstruct.core.formats import document
from konstruct.interfaces.cli import main

FIXTURE = Path(__file__).parent / 'fixtures' / 'plain_sql_shop'
WEEK_A = '2026-01-05..2026-01-11'
WEEK_B = '2026-01-12..2026-01-18'
SQL_FILES = ('load_payments', 'order_revenue', 'daily_summary')


def shop_data() -> ModuleType:
    spec = importlib.util.spec_from_file_location('plain_sql_shop_warehouse', FIXTURE / 'warehouse.py')
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def make_shop(root: Path) -> Project:
    """The fixture copied to ``root``, its warehouse built and its tables made by the SQL files."""
    shutil.copytree(FIXTURE, root, ignore=shutil.ignore_patterns('__pycache__', 'warehouse.py'))
    warehouse = root / 'shop.duckdb'
    shop_data().build(warehouse)
    con = duckdb.connect(str(warehouse))
    try:
        for name in SQL_FILES:
            con.execute((root / 'dags' / 'sql' / f'{name}.sql').read_text())
    finally:
        con.close()
    project = Project(root)
    project.build()
    return project


@pytest.fixture(scope='module')
def shop(tmp_path_factory: pytest.TempPathFactory) -> Project:
    return make_shop(tmp_path_factory.mktemp('plain_shop') / 'shop')


def query(project: Project, sql: str) -> list[tuple[Any, ...]]:
    con = duckdb.connect(str(project.root / 'shop.duckdb'), read_only=True)
    try:
        return con.execute(sql).fetchall()
    finally:
        con.close()


def closes(result: WhyMoved) -> None:
    """The contributors and the residual add up to the change, and so does the core's own check."""
    total = math.fsum(c.contribution for c in result.contributors) + result.residual
    scale = max(1.0, abs(result.value_a), abs(result.value_b))
    assert abs(total - result.change) <= 1e-9 * scale
    assert abs(result.closure_error) <= 1e-9 * scale


# The project with no dbt


def test_the_plain_shop_has_no_dbt_in_it(shop: Project) -> None:
    assert not any('dbt' in node.origins for node in shop.graph.nodes.values())
    assert {n.kind for n in shop.graph.nodes.values()} >= {'dag', 'task', 'table'}


def test_a_sum_is_split_over_the_loader_and_the_discount(shop: Project) -> None:
    result = shop.whymoved('order_revenue.revenue', WEEK_A, WEEK_B)
    rows = query(
        shop,
        """
        select p.method, o.channel, o.coupon_code is not null,
               coalesce(sum(p.amount) filter (where o.order_date < date '2026-01-12'), 0),
               coalesce(sum(p.amount) filter (where o.order_date >= date '2026-01-12'), 0)
        from raw.orders o join raw.payments p using (order_id)
        where o.status <> 'cancelled' group by all
        """,
    )
    a = float(sum(r[3] for r in rows))
    b = float(sum(r[4] for r in rows))
    assert (result.value_a, result.value_b) == (a, b)
    assert result.change == b - a
    assert result.method == 'additive' and result.time == 'order_date'
    closes(result)
    # The gift card segment holds every gift card payment; the discount segment is what is left of
    # the web coupon orders once those are taken. The coupon alone is not it: the store orders with
    # the same coupon did not move.
    gift_card = sum(float(r[4] - r[3]) for r in rows if r[0] == 'gift_card')
    discount = sum(float(r[4] - r[3]) for r in rows if r[0] != 'gift_card' and r[1] == 'web' and r[2])
    gift, second = result.contributors[0], result.contributors[1]
    assert gift.where == [('payments_export.method', 'gift_card')]
    assert gift.contribution == gift_card
    assert second.where == [('orders.channel', 'web'), ('orders.coupon_code', 'SAVE10')]
    assert second.contribution == discount
    assert result.explained_share == pytest.approx(1.0)
    assert [c.percent for c in result.contributors] == pytest.approx(
        [gift_card / a * 100, discount / a * 100]
    )


def test_each_segment_names_its_path_through_the_code(shop: Project) -> None:
    result = shop.whymoved('order_revenue.revenue', WEEK_A, WEEK_B)
    gift = result.contributors[0]
    # The loader of the source table, the file that builds the metric's table, then the metric.
    assert len(gift.paths) == 1
    path = gift.paths[0]
    assert path[0] == 'payments_export.method'
    assert 'SQLExecuteQueryOperator shop_daily.load_payments' in path
    assert 'dags/sql/load_payments.sql (payments)' in path
    assert path[-2:] == ['dags/sql/order_revenue.sql (order_revenue)', 'order_revenue.revenue']
    assert path.index('dags/sql/load_payments.sql (payments)') < path.index(
        'dags/sql/order_revenue.sql (order_revenue)'
    )


def test_rows_that_stopped_arriving_are_flagged_with_the_last_one(shop: Project) -> None:
    gift = shop.whymoved('order_revenue.revenue', WEEK_A, WEEK_B).contributors[0]
    assert any('stopped arriving' in f and '2026-01-13' in f for f in gift.facts)
    assert (gift.rows_a, gift.rows_b) == (56, 13)


def test_the_filters_that_read_a_segments_columns_are_named(shop: Project) -> None:
    # Cancelled orders do not count: a segment on the order's status meets that filter.
    result = shop.whymoved('order_revenue.revenue', WEEK_A, WEEK_B, segments=8, depth=1)
    read = [c for c in result.contributors for w in c.where if w[0] == 'orders.status']
    for contributor in read:
        assert any("status <> 'cancelled'" in f for f in contributor.filters)


def test_a_ratio_is_split_into_rate_and_mix(shop: Project) -> None:
    result = shop.whymoved('daily_summary.avg_payment', WEEK_A, WEEK_B)
    sums = query(
        shop,
        """
        select sum(p.amount) filter (where o.order_date < date '2026-01-12'),
               count(*) filter (where o.order_date < date '2026-01-12'),
               sum(p.amount) filter (where o.order_date >= date '2026-01-12'),
               count(*) filter (where o.order_date >= date '2026-01-12')
        from raw.orders o join raw.payments p using (order_id) where o.status <> 'cancelled'
        """,
    )[0]
    assert result.method == 'rate_mix'
    assert result.value_a == pytest.approx(float(sums[0]) / sums[1])
    assert result.value_b == pytest.approx(float(sums[2]) / sums[3])
    assert result.rate_effect is not None and result.mix_effect is not None
    assert result.rate_effect + result.mix_effect == pytest.approx(result.change, abs=1e-9)
    assert [f.sql for f in result.factors] == ['SUM(p.amount)', 'COUNT(*)']
    assert math.fsum(f.effect for f in result.factors) == pytest.approx(result.change, abs=1e-9)
    closes(result)
    assert 'rate and mix' in result.method_text


def test_two_sums_that_multiply_are_shared_by_shapley_values(tmp_path: Path) -> None:
    root = tmp_path / 'products'
    project = make_shop(root)
    (root / 'dags' / 'sql' / 'scaled.sql').write_text(
        'create or replace table reporting.scaled as select o.order_date, sum(p.amount) * count(*) as scaled '
        'from raw.orders o join raw.payments p using (order_id) group by o.order_date;\n'
    )
    con = duckdb.connect(str(root / 'shop.duckdb'))
    try:
        con.execute((root / 'dags' / 'sql' / 'scaled.sql').read_text())
    finally:
        con.close()
    project = Project(root)
    project.build()
    result = project.whymoved('scaled.scaled', WEEK_A, WEEK_B)
    assert result.method == 'shapley'
    assert [f.sql for f in result.factors] == ['SUM(p.amount)', 'COUNT(*)']
    assert math.fsum(f.effect for f in result.factors) == pytest.approx(result.change, rel=1e-9)
    closes(result)


def test_the_time_column_can_be_named_and_a_wrong_one_is_refused(shop: Project) -> None:
    named = shop.whymoved('order_revenue.revenue', WEEK_A, WEEK_B, time='order_date')
    assert named.time == 'order_date'
    with pytest.raises(QueryError, match='not a column'):
        shop.whymoved('order_revenue.revenue', WEEK_A, WEEK_B, time='nope')


def test_periods_that_overlap_or_are_not_dates_are_refused(shop: Project) -> None:
    with pytest.raises(QueryError, match='overlap'):
        shop.whymoved('order_revenue.revenue', '2026-01-05..2026-01-12', WEEK_B)
    with pytest.raises(QueryError, match='a period is a date'):
        shop.whymoved('order_revenue.revenue', 'last week', WEEK_B)
    with pytest.raises(QueryError, match='ends before it starts'):
        parse_period('2026-01-12..2026-01-05')


def test_a_column_that_is_not_an_aggregate_has_nothing_to_add_up(shop: Project) -> None:
    with pytest.raises(QueryError, match='group key'):
        shop.whymoved('daily_summary.order_date', WEEK_A, WEEK_B)


def test_the_result_is_a_versioned_document_and_prints(shop: Project) -> None:
    result = shop.whymoved('order_revenue.revenue', WEEK_A, WEEK_B)
    data = document(result)
    assert data['format_version'] == 1
    assert data['contributors'][0]['where'] == [{'column': 'payments_export.method', 'value': 'gift_card'}]
    json.dumps(data)
    text = str(result)
    assert text.startswith('order_revenue.revenue fell 33.0%')
    assert "payments_export.method = 'gift_card'" in text and 'Waterfall' in text


def test_the_cli_prints_the_waterfall_and_json(shop: Project, capsys: pytest.CaptureFixture[str]) -> None:
    args = [
        '--no-color',
        '-C',
        str(shop.root),
        'whymoved',
        'order_revenue.revenue',
        '--from',
        WEEK_A,
        '--to',
        WEEK_B,
    ]
    assert main(args) == 0
    out = capsys.readouterr().out
    assert out.splitlines()[0].startswith('order_revenue.revenue fell 33.0%')
    assert main([*args, '--json']) == 0
    data = json.loads(capsys.readouterr().out)
    assert data['format_version'] == 1 and data['method'] == 'additive'
    assert main(['--no-color', '-C', str(shop.root), 'whymoved', 'order_revenue.revenue']) == 2
    assert 'give both periods' in capsys.readouterr().err


def test_a_definition_change_is_run_on_todays_data(tmp_path: Path) -> None:
    root = tmp_path / 'shop'
    project = make_shop(root)
    git = ['git', '-c', 'user.name=t', '-c', 'user.email=t@example.com', '-c', 'commit.gpgsign=false']
    subprocess.run(['git', 'init', '-q'], cwd=root, check=True)
    subprocess.run(['git', 'add', '-A'], cwd=root, check=True)
    subprocess.run([*git, 'commit', '-q', '-m', 'first'], cwd=root, check=True)
    path = root / 'dags' / 'sql' / 'order_revenue.sql'
    path.write_text(path.read_text().replace("<> 'cancelled'", "not in ('cancelled', 'returned')"))
    subprocess.run([*git, 'commit', '-q', '-am', 'returned orders no longer count'], cwd=root, check=True)
    project = Project(root)
    project.build()
    result = project.whymoved('order_revenue.revenue', base='HEAD~1')
    returned = query(
        project,
        "select sum(p.amount) from raw.orders o join raw.payments p using (order_id) where o.status = 'returned'",
    )[0][0]
    assert result.base == 'HEAD~1'
    assert result.change == pytest.approx(-float(returned))
    assert result.contributors[0].where == [('orders.status', 'returned')]
    assert result.contributors[0].contribution == pytest.approx(-float(returned))
    closes(result)


def test_the_mcp_tool_returns_the_document(shop: Project) -> None:
    import anyio
    from mcp import Client

    from konstruct.interfaces.mcp_server import build_server

    async def call() -> dict[str, Any]:
        async with Client(build_server(shop.root)) as client:
            reply = await client.call_tool(
                'why_moved', {'metric': 'order_revenue.revenue', 'period_a': WEEK_A, 'period_b': WEEK_B}
            )
            assert not reply.is_error, reply.content
            assert isinstance(reply.structured_content, dict)
            return reply.structured_content

    data = anyio.run(call)
    assert data['format_version'] == 1
    assert data['contributors'][0]['where'][0]['value'] == 'gift_card'


# Properties


METRICS = (
    'create table metrics as select day, sum(amount) as total, count(*) as n, '
    'sum(amount) / nullif(sum(units), 0) as per_unit, '
    'sum(amount) * sum(units) / nullif(count(*), 0) as scaled '
    'from sales group by day;\n'
)


@pytest.fixture(scope='module')
def property_shop(tmp_path_factory: pytest.TempPathFactory) -> tuple[Project, Path]:
    """A project whose ``sales`` table the property test refills for each example it tries."""
    setup = 'create table sales (day date, kind varchar, region varchar, amount int, units int);\n'
    return mini(tmp_path_factory.mktemp('property'), setup, metrics=METRICS)


COLUMNS = {'kind': 1, 'region': 2, 'amount': 3, 'units': 4}


def expected_segments(rows: list[Any], result: WhyMoved, value: Any) -> list[float]:
    """What each contributor should hold, from the rows alone: the change of ``value`` over the cells
    (the distinct rows but for their day) the segment fixes that no earlier segment took. A column the
    metric does not add up (any but ``amount`` for a sum) can be what a segment fixes."""
    cells: dict[tuple[Any, ...], float] = {}
    for row in rows:
        sign = -1 if row[0] < 7 else 1
        cells[row[1:]] = cells.get(row[1:], 0.0) + sign * value(row[3], row[4])
    taken: set[tuple[Any, ...]] = set()
    held = []
    for contributor in result.contributors:
        fixed = [(COLUMNS[column.split('.')[-1]] - 1, v) for column, v in contributor.where]
        mine = {
            cell
            for cell in cells
            if cell not in taken and all(str(cell[at]) == str(v) or cell[at] is v for at, v in fixed)
        }
        held.append(sum(cells[cell] for cell in mine))
        taken |= mine
    return held


@settings(max_examples=200, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    rows=st.lists(
        st.tuples(
            st.integers(0, 13),  # the day within the two weeks
            st.sampled_from(['a', 'b', 'c', None]),
            st.sampled_from(['x', 'y']),
            st.integers(-40, 40),  # refunds and fees are negative
            st.integers(1, 5),
        ),
        min_size=4,
        max_size=60,
    )
)
def test_contributions_always_add_up_to_the_change(
    property_shop: tuple[Project, Path], rows: list[Any]
) -> None:
    """Whatever the rows, for a sum, a count, a ratio and a product of sums: the contributors and the
    residual are the change, the segments hold what their rows hold, and no row is taken twice."""
    project, warehouse = property_shop
    first = [r for r in rows if r[0] < 7]
    second = [r for r in rows if r[0] >= 7]
    assume(first and second)
    con = duckdb.connect(str(warehouse))
    try:
        con.execute('delete from sales')
        con.executemany("insert into sales values (date '2026-01-05' + to_days(?), ?, ?, ?, ?)", rows)
    finally:
        con.close()
    for metric in ('metrics.total', 'metrics.n', 'metrics.per_unit', 'metrics.scaled'):
        try:
            result = project.whymoved(metric, WEEK_A, WEEK_B, warehouse=warehouse, segments=6)
        except QueryError as error:
            # A period with no units divides by zero: the movement of an undefined value is refused.
            assert 'divides by zero' in str(error) or 'undefined' in str(error) or 'finite' in str(error)
            continue
        closes(result)
        if result.rate_effect is not None and result.mix_effect is not None:
            assert result.rate_effect + result.mix_effect == pytest.approx(result.change, abs=1e-9)
        assert sum(c.rows_a for c in result.contributors) <= result.rows_a
        assert sum(c.rows_b for c in result.contributors) <= result.rows_b
        assert result.explained_share is None or 0.0 <= result.explained_share <= 1.0 + 1e-9
        assert result.residual_up >= 0 >= result.residual_down
        assert result.residual_up + result.residual_down == pytest.approx(result.residual, abs=1e-9)
        if metric == 'metrics.total':
            assert result.value_a == sum(r[3] for r in first) and result.value_b == sum(r[3] for r in second)
            held = expected_segments(rows, result, lambda amount, units: amount)
            assert [c.contribution for c in result.contributors] == held
        elif metric == 'metrics.n':
            assert (result.value_a, result.value_b) == (len(first), len(second))
            held = expected_segments(rows, result, lambda amount, units: 1)
            assert [c.contribution for c in result.contributors] == held


# The jaffle_shop example, with a second period made by changing a copy of its data


@pytest.mark.dbt
def test_jaffle_shop_gift_cards_and_coupons(jaffle_with_artefacts: Path, tmp_path: Path) -> None:
    project_root = tmp_path / 'jaffle_shop'
    shutil.copytree(jaffle_with_artefacts, project_root)
    warehouse = project_root / 'jaffle_shop.duckdb'
    con = duckdb.connect(str(warehouse))
    try:
        # The second period is the first one 120 days on, with the gift card loader stopped after
        # the 14th and the coupon payments halved.
        con.execute(
            """
            create temp table a_orders as
                select * from main.raw_orders where order_date between date '2018-02-01' and date '2018-02-28';
            insert into main.raw_orders
                select id + 1000, user_id, order_date + interval 120 day, status from a_orders;
            insert into main.raw_payments
                select p.id + 1000, p.order_id + 1000, p.payment_method,
                       case when p.payment_method = 'coupon' then p.amount / 2 else p.amount end
                from main.raw_payments p join a_orders o on o.id = p.order_id
                where not (p.payment_method = 'gift_card' and o.order_date + interval 120 day > date '2018-06-14')
            """
        )
        truth = {
            method: (float(before or 0) / 100, float(after or 0) / 100)
            for method, before, after in con.execute(
                """
                select p.payment_method,
                       sum(p.amount) filter (where o.order_date between date '2018-02-01' and date '2018-02-28'),
                       sum(p.amount) filter (where o.order_date between date '2018-06-01' and date '2018-06-28')
                from main.raw_payments p join main.raw_orders o on o.id = p.order_id group by 1
                """
            ).fetchall()
        }
    finally:
        con.close()
    project = Project(project_root)
    project.build()
    result = project.whymoved('orders.amount', '2018-02-01..2018-02-28', '2018-06-01..2018-06-28')
    assert result.time == 'order_date'
    assert result.value_a == pytest.approx(sum(b for b, _ in truth.values()))
    assert result.value_b == pytest.approx(sum(a for _, a in truth.values()))
    closes(result)
    found = {c.where[0][1]: c for c in result.contributors if c.where[0][0] == 'raw_payments.payment_method'}
    for method in ('gift_card', 'coupon'):
        before, after = truth[method]
        assert found[method].contribution == pytest.approx(after - before)
    # The two top contributors and what is left over are exactly the change.
    top = found['gift_card'].contribution + found['coupon'].contribution
    assert top + result.residual == pytest.approx(result.change)
    assert 'models/orders.sql (orders)' in found['gift_card'].paths[0]
    assert any(
        'no rows in the second period' in f or 'stopped arriving' in f for f in found['gift_card'].facts
    )


# Small projects of plain SQL over one DuckDB file


def mini(root: Path, setup: str, **models: str) -> tuple[Project, Path]:
    """A project of the SQL files in ``models`` (the model's name is the file's), whose tables are
    made by ``setup`` and then by those files. Returns it with its warehouse."""
    root.mkdir(parents=True, exist_ok=True)
    warehouse = root / 'w.duckdb'
    con = duckdb.connect(str(warehouse))
    try:
        con.execute(setup)
        for name, sql in models.items():
            (root / f'{name}.sql').write_text(sql)
            con.execute(sql)
    finally:
        con.close()
    project = Project(root)
    project.build()
    return project, warehouse


def query_in(warehouse: Path, sql: str) -> list[tuple[Any, ...]]:
    con = duckdb.connect(str(warehouse), read_only=True)
    try:
        return con.execute(sql).fetchall()
    finally:
        con.close()


def sql_values(rows: list[tuple[Any, ...]]) -> str:
    def one(v: Any) -> str:
        if v is None:
            return 'null'
        return "'" + v.replace("'", "''") + "'" if isinstance(v, str) else str(v)

    return ', '.join('(' + ', '.join(one(v) for v in row) + ')' for row in rows)


DAY_A, DAY_B = '2026-01-05', '2026-01-12'
BY_DAY = 'create table m as select day, sum(amount) as total from sales group by day;\n'


def sales_with(rows: list[tuple[Any, ...]], model: str = BY_DAY, columns: str = 'kind varchar') -> str:
    """The setup of a ``sales`` table of (day, kind, amount) rows."""
    return f'create table sales (day date, {columns}, amount int);\ninsert into sales values {sql_values(rows)};\n'


def weeks(first: dict[str, int], second: dict[str, int]) -> list[tuple[Any, ...]]:
    """One sales row per kind and week."""
    return [(DAY_A, kind, amount) for kind, amount in first.items()] + [
        (DAY_B, kind, amount) for kind, amount in second.items()
    ]


# The largest cause comes first, and the share is of the gross movement


def test_the_largest_cause_is_not_hidden_by_small_segments_that_fell_to_nothing(tmp_path: Path) -> None:
    first = {f'small{i}': 10 for i in range(6)} | {'big': 1000}
    second = {'big': 900}
    project, warehouse = mini(tmp_path / 'rank', sales_with(weeks(first, second)), m=BY_DAY)
    result = project.whymoved('m.total', DAY_A, DAY_B, warehouse=warehouse, segments=7)
    assert result.change == -160
    assert result.contributors[0].where == [('sales.kind', 'big')]
    assert result.contributors[0].contribution == -100
    # The small ones follow, -10 each, until 90% of what moved is carried; the sixth is not needed.
    assert [c.contribution for c in result.contributors[1:]] == [-10] * 5
    assert result.explained_share == pytest.approx(150 / 160)
    assert (result.residual_up, result.residual_down) == (0, -10)
    closes(result)


def test_a_net_change_near_zero_does_not_make_a_share_above_one(tmp_path: Path) -> None:
    # Cells +1, +10 and -4 net to +7: the +10 alone is 143% of that, which says nothing.
    project, warehouse = mini(
        tmp_path / 'gross',
        sales_with(weeks({'a': 5, 'b': 5, 'c': 10}, {'a': 6, 'b': 15, 'c': 6})),
        m=BY_DAY,
    )
    result = project.whymoved('m.total', DAY_A, DAY_B, warehouse=warehouse)
    assert result.change == 7
    assert [c.contribution for c in result.contributors] == [10, -4]
    assert result.explained_share == pytest.approx(14 / 15)
    assert 0 <= (result.explained_share or 0) <= 1
    # What is left over moved up, and says so; it does not hide behind a net.
    assert (result.residual, result.residual_up, result.residual_down) == (1, 1, 0)
    closes(result)


def test_a_residual_that_moved_the_other_way_is_shown_as_such(tmp_path: Path) -> None:
    project, warehouse = mini(
        tmp_path / 'other',
        sales_with(weeks({'x': 100, 'y': 100, 'z': 10, 'w': 10}, {'x': 200, 'y': 70, 'z': 5, 'w': 16})),
        m=BY_DAY,
    )
    result = project.whymoved('m.total', DAY_A, DAY_B, warehouse=warehouse, segments=2)
    assert [c.contribution for c in result.contributors] == [100, -30]
    assert (result.residual_up, result.residual_down) == (6, -5)
    assert result.residual == 1
    text = str(result)
    assert 'other segments up' in text and 'other segments down' in text
    closes(result)


# Comparing two definitions on today's data


GIT = ['git', '-c', 'user.name=t', '-c', 'user.email=t@example.com', '-c', 'commit.gpgsign=false']


def committed(root: Path, name: str, before: str, after: str) -> Project:
    """The model ``name`` committed as ``before`` and then as ``after``, and the project rebuilt."""
    path = root / f'{name}.sql'
    path.write_text(before)
    subprocess.run(['git', 'init', '-q'], cwd=root, check=True)
    subprocess.run(['git', 'add', '-A'], cwd=root, check=True)
    subprocess.run([*GIT, 'commit', '-q', '-m', 'first'], cwd=root, check=True)
    path.write_text(after)
    subprocess.run([*GIT, 'commit', '-q', '-am', 'second'], cwd=root, check=True)
    project = Project(root)
    project.build()
    return project


ORDERS = (
    'create table orders (order_id int, region varchar, customer_id int, amount int);\n'
    'create table customers (customer_id int, tier varchar);\n'
    f'insert into orders values {sql_values([(i, "north" if i % 2 else "south", i % 6, 100 + i) for i in range(1, 31)])};\n'
    f'insert into customers values {sql_values([(i, "basic" if i < 2 else "plus") for i in range(6)])};\n'
)
PLAIN_TOTAL = 'create or replace table m as select sum(amount) as total from orders;\n'


def test_a_changed_formula_is_refused_not_evaluated_with_the_other_definition(tmp_path: Path) -> None:
    # coalesce(sum(amount), 0) became coalesce(sum(amount), 0) * 1.2: 4500 to 5400, not 5400 to 5400.
    root = tmp_path / 'formula'
    project, _ = mini(root, ORDERS, m=PLAIN_TOTAL)
    project = committed(
        root,
        'm',
        'create or replace table m as select coalesce(sum(amount), 0) as total from orders;\n',
        'create or replace table m as select coalesce(sum(amount), 0) * 1.2 as total from orders;\n',
    )
    with pytest.raises(QueryError, match='compute it from their sums differently'):
        project.whymoved('m.total', base='HEAD~1', warehouse=root / 'w.duckdb')


def test_a_changed_row_expression_is_split_with_each_definitions_own_rows(tmp_path: Path) -> None:
    root = tmp_path / 'expression'
    project, _ = mini(root, ORDERS, m=PLAIN_TOTAL)
    project = committed(
        root,
        'm',
        'create or replace table m as select sum(amount) as total from orders;\n',
        'create or replace table m as select sum(amount * 1.2) as total from orders;\n',
    )
    result = project.whymoved('m.total', base='HEAD~1', warehouse=root / 'w.duckdb')
    old = float(sum(100 + i for i in range(1, 31)))
    assert result.value_a == old and result.value_b == pytest.approx(old * 1.2)
    assert result.change == pytest.approx(old * 0.2)
    closes(result)


def test_base_mode_states_no_row_fact_and_drops_a_column_only_one_definition_reads(tmp_path: Path) -> None:
    root = tmp_path / 'base'
    project, _ = mini(root, ORDERS, m=PLAIN_TOTAL)
    project = committed(
        root,
        'm',
        'create or replace table m as select sum(amount) as total from orders;\n',
        'create or replace table m as select sum(o.amount) as total from orders o '
        "join customers c on c.customer_id = o.customer_id where c.tier <> 'basic';\n",
    )
    result = project.whymoved('m.total', base='HEAD~1', warehouse=root / 'w.duckdb')
    basic = float(sum(100 + i for i in range(1, 31) if i % 6 < 2))
    assert result.change == -basic and result.time is None
    # Only the new definition reads customers.tier, so it splits nothing: no segment says it is null.
    assert 'customers.tier' not in result.dimensions
    assert all(v is not None for c in result.contributors for _, v in c.where)
    assert all(not c.facts for c in result.contributors) and not result.facts
    assert any('differ in what they read' in n for n in result.notes)
    assert (result.period_a, result.period_b) == ('base', 'head')
    text = str(result)
    waterfall = text.split('Waterfall')[1].split('Method')[0].splitlines()
    assert waterfall[1].split()[0] == 'base' and waterfall[-2].split()[0] == 'head'
    closes(result)
    assert 'null' not in ' '.join(f for c in result.contributors for f in c.facts).lower()


def test_base_mode_names_the_changed_join_before_the_segments_that_only_correlate_with_it(
    tmp_path: Path,
) -> None:
    root = tmp_path / 'join'
    project, _ = mini(root, ORDERS, m=PLAIN_TOTAL)
    project = committed(
        root,
        'm',
        'create or replace table m as select sum(amount) as total from orders;\n',
        'create or replace table m as select sum(o.amount) as total from orders o '
        "join customers c on c.customer_id = o.customer_id where c.tier <> 'basic';\n",
    )
    result = project.whymoved('m.total', base='HEAD~1', warehouse=root / 'w.duckdb')
    text = str(result)
    before, _, after = text.partition('Waterfall')
    assert 'customers.tier' in before and 'not its cause' in before
    assert 'customers.tier' not in after


def test_base_mode_does_not_take_a_key_for_a_period(tmp_path: Path) -> None:
    root = tmp_path / 'keys'
    project, _ = mini(root, ORDERS, m=PLAIN_TOTAL)
    project = committed(
        root,
        'm',
        'create or replace table m as select sum(amount) as total from orders;\n',
        "create or replace table m as select sum(amount) as total from orders where region = 'north';\n",
    )
    result = project.whymoved('m.total', base='HEAD~1', warehouse=root / 'w.duckdb')
    south = float(sum(100 + i for i in range(1, 31) if i % 2 == 0))
    assert result.change == -south
    assert result.contributors[0].where == [('orders.region', 'south')]
    assert result.contributors[0].contribution == -south
    assert result.time is None and not result.facts
    assert not any('latest' in f or 'stopped' in f for c in result.contributors for f in c.facts)


# What the metric adds up is the measurement, not a way to split it


def test_a_measured_column_is_never_a_dimension(tmp_path: Path) -> None:
    # Every amount went from 10 to 1: reporting sales.amount = '10', gone in the second period, says
    # nothing. The movement is in the rows, whose kinds did not change.
    rows = [(DAY_A, kind, 10, i % 2) for i, kind in enumerate('abab' * 6)]
    rows += [(DAY_B, kind, 1, i % 2) for i, kind in enumerate('abab' * 6)]
    setup = (
        'create table sales (day date, kind varchar, amount int, flag int);\n'
        f'insert into sales values {sql_values(rows)};\n'
    )
    project, warehouse = mini(tmp_path / 'measured', setup, m=BY_DAY)
    result = project.whymoved('m.total', DAY_A, DAY_B, warehouse=warehouse)
    assert (result.value_a, result.value_b, result.change) == (240, 24, -216)
    assert 'sales.amount' not in result.dimensions
    assert not any('amount' in column for c in result.contributors for column, _ in c.where)
    # An integer that is a flag, two values, still splits the rows.
    assert 'sales.flag' in result.dimensions
    assert result.contributors and sum(c.contribution for c in result.contributors) == pytest.approx(-216)
    closes(result)


def test_an_integer_with_many_values_is_not_a_category(tmp_path: Path) -> None:
    rows = [(DAY_A if i < 40 else DAY_B, 'k', i % 2, i) for i in range(80)]
    setup = (
        'create table sales (day date, kind varchar, flag int, amount int);\n'
        f'insert into sales values {sql_values(rows)};\n'
    )
    # A column of 80 distinct integers (a code, not a category) next to a flag.
    setup = setup.replace('amount int', 'amount int, code int').replace(
        sql_values(rows), sql_values([(*r, r[3]) for r in rows])
    )
    project, warehouse = mini(tmp_path / 'codes', setup, m=BY_DAY)
    result = project.whymoved('m.total', DAY_A, DAY_B, warehouse=warehouse)
    assert 'sales.code' not in result.dimensions and 'sales.flag' in result.dimensions


# "Nulls appeared" is about the source column, among the rows that pass the filters


def test_a_filter_that_leaves_rows_out_is_not_nulls_appearing(tmp_path: Path) -> None:
    # Nothing is a gift card in the first week, so every row of the first week is left out of the
    # FILTER: that is not a null, and there is no first period to have lost values against.
    rows = [*weeks({'card': 10, 'cash': 20}, {'card': 12, 'cash': 15}), (DAY_B, 'gift', 30)]
    model = (
        "create table g as select day, coalesce(sum(amount) filter (where kind = 'gift'), 0) as total "
        'from sales group by day;\n'
    )
    project, warehouse = mini(tmp_path / 'filtered', sales_with(rows), g=model)
    result = project.whymoved('g.total', DAY_A, DAY_B, warehouse=warehouse)
    assert (result.value_a, result.value_b) == (0, 30)
    assert result.contributors
    assert not any('nulls' in f for c in result.contributors for f in c.facts)


def test_nulls_in_the_source_column_are_reported_when_they_appear(tmp_path: Path) -> None:
    rows: list[tuple[Any, ...]] = [(DAY_A, 'a', 5)] * 4 + [(DAY_A, 'b', 5)] * 4
    rows += [(DAY_B, 'a', 5)] * 4 + [(DAY_B, 'b', None)] * 4
    project, warehouse = mini(tmp_path / 'nulls', sales_with(rows), m=BY_DAY)
    result = project.whymoved('m.total', DAY_A, DAY_B, warehouse=warehouse)
    assert result.change == -20
    assert result.contributors[0].where == [('sales.kind', 'b')]
    assert result.contributors[0].contribution == -20
    assert any(
        'nulls appeared in the measured column: 100% of rows, from 0%' in f
        for f in result.contributors[0].facts
    )


# Facts are stated only for rows that were read whole


def test_a_segment_that_comes_once_a_week_has_not_stopped_between_its_weeks(tmp_path: Path) -> None:
    # Retail rows arrive every day; wholesale on Mondays, twice in the first week and once in the
    # second. Its last row in the second week is six days before the data's, as it was in the first.
    days = [f'2026-01-{d:02d}' for d in list(range(5, 12)) + list(range(12, 19))]
    rows: list[tuple[Any, ...]] = [(day, 'retail', 10) for day in days]
    rows += [(DAY_A, 'wholesale', 100), (DAY_A, 'wholesale', 100), (DAY_B, 'wholesale', 100)]
    project, warehouse = mini(tmp_path / 'weekly', sales_with(rows), m=BY_DAY)
    result = project.whymoved('m.total', WEEK_A, WEEK_B, warehouse=warehouse)
    wholesale = result.contributors[0]
    assert wholesale.where == [('sales.kind', 'wholesale')]
    assert not any('stopped arriving' in f for f in wholesale.facts)


def test_a_source_too_big_for_the_periods_is_refused_not_read_in_part(tmp_path: Path) -> None:
    # 3010 rows in the first week and none in the second: the first 300 rows are all of the first
    # period, and a headline from them would say the metric fell to nothing.
    rows = [(DAY_A, 'a', 1)] * 3010 + [(DAY_B, 'a', 1)] * 3010
    project, warehouse = mini(tmp_path / 'big', sales_with(rows), m=BY_DAY)
    with pytest.raises(QueryError, match='more than 300 rows in the periods'):
        project.whymoved('m.total', DAY_A, DAY_B, warehouse=warehouse, max_rows=300)
    shop = make_shop(tmp_path / 'cut')
    with pytest.raises(QueryError, match='more than 20 rows'):
        shop.whymoved('order_revenue.revenue', WEEK_A, WEEK_B, max_rows=20)


def test_a_source_of_exactly_the_row_limit_is_read_whole(tmp_path: Path) -> None:
    rows = weeks({'a': 5, 'b': 7}, {'a': 4, 'b': 7})
    project, warehouse = mini(tmp_path / 'exact', sales_with(rows), m=BY_DAY)
    result = project.whymoved('m.total', DAY_A, DAY_B, warehouse=warehouse, max_rows=4)
    assert (result.value_a, result.value_b) == (12, 11)
    with pytest.raises(QueryError, match='more than 3 rows'):
        project.whymoved('m.total', DAY_A, DAY_B, warehouse=warehouse, max_rows=3)


def test_the_periods_are_pushed_into_the_copy_so_a_big_table_is_read_for_what_is_compared(
    tmp_path: Path,
) -> None:
    # 120 rows over four days, 30 on each of the two compared; a limit of 70 would cut the table short,
    # but not the 60 rows of the periods.
    days = ['2026-01-05', '2026-01-12', '2026-01-19', '2026-01-26']
    rows = [(days[i % 4], 'ab'[i % 2], 5 + (i % 3)) for i in range(120)]
    project, warehouse = mini(tmp_path / 'pushed', sales_with(rows), m=BY_DAY)
    result = project.whymoved('m.total', DAY_A, DAY_B, warehouse=warehouse, max_rows=70)
    truth = {d: sum(r[2] for r in rows if r[0] == d) for d in days}
    assert not any('only the first' in n for n in result.notes)
    assert (result.value_a, result.value_b) == (truth[DAY_A], truth[DAY_B])
    closes(result)


def test_a_first_order_is_still_the_first_when_the_rows_before_the_periods_are_not_read(
    tmp_path: Path,
) -> None:
    # Forty customers ordered in December and again in both weeks, and five are new in the second:
    # a copy cut to the two weeks would make the forty new in the first.
    old = [(c, '2025-12-01') for c in range(1, 41)]
    again = [(c, d) for c in range(1, 41) for d in (DAY_A, DAY_B)]
    fresh = [(c, DAY_B) for c in range(41, 46)]
    setup = (
        'create table orders (customer_id int, day date, amount int);\n'
        f'insert into orders values {sql_values([(c, d, 10) for c, d in old + again + fresh])};\n'
    )
    model = (
        'create table m as select day, sum(case when rn = 1 then 1 else 0 end) as new_customers from '
        '(select customer_id, day, row_number() over (partition by customer_id order by day) as rn '
        'from orders) as numbered group by day;\n'
    )
    project, warehouse = mini(tmp_path / 'first', setup, m=model)
    truth = dict(query_in(warehouse, 'select cast(day as varchar), new_customers from m'))
    result = project.whymoved('m.new_customers', DAY_A, DAY_B, warehouse=warehouse)
    assert (result.value_a, result.value_b) == (truth.get(DAY_A, 0), truth[DAY_B]) == (0, 5)
    closes(result)


def test_the_latest_version_of_an_order_is_still_the_latest_when_it_is_dated_outside_the_periods(
    tmp_path: Path,
) -> None:
    # 280 orders of 10, 140 in each week; 20 of each week were rescheduled by a version 2 dated in
    # February, and the model keeps the latest version of each.
    orders = [(i, 1, DAY_A if i <= 140 else DAY_B, 'app' if i % 2 else 'web', 10) for i in range(1, 281)]
    moved = [(i, 2, '2026-02-02', 'app' if i % 2 else 'web', 10) for i in [*range(1, 21), *range(141, 161)]]
    setup = (
        'create table orders (order_id int, version int, day date, channel varchar, amount int);\n'
        f'insert into orders values {sql_values(orders + moved)};\n'
    )
    model = (
        'create table m as select day, sum(amount) as total from (select distinct on (order_id) order_id, '
        'day, channel, amount from orders order by order_id, version desc) as latest group by day;\n'
    )
    project, warehouse = mini(tmp_path / 'latest', setup, m=model)
    truth = dict(query_in(warehouse, 'select cast(day as varchar), total from m'))
    result = project.whymoved('m.total', DAY_A, DAY_B, warehouse=warehouse)
    assert (result.value_a, result.value_b) == (truth[DAY_A], truth[DAY_B]) == (1200, 1200)


def test_a_grouping_holds_the_date_only_when_the_date_is_the_sources_own() -> None:
    import sqlglot
    from sqlglot import exp

    from konstruct.analysis.whymoved import _reads_only_its_period

    def safe(sql: str) -> bool:
        tree = sqlglot.parse_one(sql, dialect='duckdb')
        assert isinstance(tree, exp.Expr)
        return _reads_only_its_period(tree, '__kp_src0', {'order_date'})

    own = 'select o.order_date, sum(o.amount) from __kp_src0 as o join __kp_src1 as c on c.id = o.id '
    assert safe(own + 'group by o.order_date')
    # The calendar's column of the same name holds nothing of the source's rows.
    assert not safe(own + 'group by c.order_date')
    assert safe('select order_date, sum(amount) from __kp_src0 group by order_date')
    assert safe(
        'select d.day, sum(d.amount) from (select order_date as day, amount from __kp_src0) as d group by d.day'
    )
    assert not safe(
        'select d.day, sum(d.amount) from (select region as day, amount, order_date '
        'from __kp_src0) as d group by d.day'
    )


def test_a_difference_from_the_reading_before_is_still_one_when_that_reading_is_before_the_periods(
    tmp_path: Path,
) -> None:
    readings = [
        (m, d, base + 10 * m * step)
        for m in (1, 2, 3)
        for step, (d, base) in enumerate(
            [('2026-01-04', 100), (DAY_A, 200), ('2026-01-11', 300), (DAY_B, 400)]
        )
    ]
    setup = (
        'create table readings (meter int, day date, total_kwh int);\n'
        f'insert into readings values {sql_values(readings)};\n'
    )
    model = (
        'create table m as select day, sum(used) as kwh from (select meter, day, total_kwh - '
        'lag(total_kwh) over (partition by meter order by day) as used from readings) as d group by day;\n'
    )
    project, warehouse = mini(tmp_path / 'lag', setup, m=model)
    truth = dict(query_in(warehouse, 'select cast(day as varchar), kwh from m'))
    result = project.whymoved('m.kwh', DAY_A, DAY_B, warehouse=warehouse)
    assert (result.value_a, result.value_b) == (truth[DAY_A], truth[DAY_B])
    closes(result)


def test_the_region_that_fell_is_named_not_the_method_most_of_its_fall_is_in(tmp_path: Path) -> None:
    # Only the EU fell, its cards by 420 and its cash by 80; the US did not move.
    def rows_of(eu_card: int, eu_cash: int) -> list[tuple[Any, ...]]:
        return [
            (DAY_A if eu_card == 600 else DAY_B, region, method, amount)
            for region, method, amount in (
                ('EU', 'card', eu_card),
                ('EU', 'cash', eu_cash),
                ('US', 'card', 1000),
                ('US', 'cash', 3000),
            )
        ]

    rows = rows_of(600, 2000) + rows_of(180, 1920)
    project, warehouse = mini(
        tmp_path / 'eu', sales_with(rows, columns='region varchar, method varchar'), m=BY_DAY
    )
    result = project.whymoved('m.total', DAY_A, DAY_B, warehouse=warehouse)
    assert [c.where for c in result.contributors] == [[('sales.region', 'EU')]]
    assert result.contributors[0].contribution == -500
    closes(result)


def test_the_cause_inside_a_status_that_nearly_every_row_has_is_named(tmp_path: Path) -> None:
    # Every row is completed but a few; the gift cards fell inside them.
    rows = []
    for day, gift in ((DAY_A, 500), (DAY_B, 100)):
        rows += [
            (day, 'completed', 'gift', gift),
            (day, 'completed', 'card', 2000),
            (day, 'returned', 'gift', 5),
            (day, 'returned', 'card', 30),
        ]
    project, warehouse = mini(
        tmp_path / 'completed', sales_with(rows, columns='status varchar, method varchar'), m=BY_DAY
    )
    result = project.whymoved('m.total', DAY_A, DAY_B, warehouse=warehouse)
    assert result.contributors[0].where == [('sales.method', 'gift')]
    assert result.contributors[0].contribution == -400
    closes(result)


def test_only_the_date_column_the_metric_is_dated_by_makes_a_fact(tmp_path: Path) -> None:
    rows = [(d, 'a', 5, '2020-01-01') for d in (DAY_A, '2026-01-06')] + [(DAY_B, 'a', 4, '2020-01-01')]
    setup = (
        'create table sales (day date, kind varchar, amount int, valid_to date);\n'
        f'insert into sales values {sql_values(rows)};\n'
    )
    project, warehouse = mini(tmp_path / 'dates', setup, m=BY_DAY)
    # The data ends on the 12th, and the second period runs to the 18th.
    result = project.whymoved('m.total', DAY_A + '..2026-01-11', DAY_B + '..2026-01-18', warehouse=warehouse)
    assert any('the latest day in sales is 2026-01-12, before the end of' in f for f in result.facts)
    assert not any('valid_to' in f for f in result.facts)


# The path of each column a segment fixes, and the instances of a table joined to itself


def test_a_segment_of_two_sources_has_one_path_for_each(tmp_path: Path) -> None:
    # Payments of web card and of store cash fall, those of web cash and of store card rise by as
    # much: no one column holds any of it, so the segments fix a channel and a method together.
    orders = [(i, 'web' if i % 2 else 'store') for i in range(1, 21)]
    pays: list[tuple[Any, ...]] = []
    for i, channel in orders:
        for day in (DAY_A, DAY_B):
            for method in ('card', 'cash'):
                same = (channel == 'web') == (method == 'card')
                pays.append((i, day, method, 10 if day == DAY_A else 5 if same else 15))
    setup = (
        'create table orders (id int, channel varchar);\n'
        f'insert into orders values {sql_values(orders)};\n'
        'create table payments (order_id int, day date, method varchar, amount int);\n'
        f'insert into payments values {sql_values(pays)};\n'
    )
    model = (
        'create table m as select p.day, sum(p.amount) as total from payments p '
        'join orders o on o.id = p.order_id group by p.day;\n'
    )
    project, warehouse = mini(tmp_path / 'two', setup, m=model)
    result = project.whymoved('m.total', DAY_A, DAY_B, warehouse=warehouse)
    top = result.contributors[0]
    assert len(top.where) == 2 and abs(top.contribution) == 50
    assert {column for column, _ in top.where} == {'orders.channel', 'payments.method'}
    assert len(top.paths) == 2
    assert [path[0] for path in top.paths] == [column for column, _ in top.where]
    assert all(path[-1] == 'm.total' for path in top.paths)
    assert str(result).count('      path ') >= 2
    closes(result)


def test_a_table_joined_to_itself_has_a_dimension_for_each_instance(tmp_path: Path) -> None:
    # Each row e points at a row f of its own week; the amount is lost where f is of kind x.
    rows = []
    for day, base in ((DAY_A, 0), (DAY_B, 20)):
        for i in range(20):
            kind = 'x' if i % 4 == 0 else 'y'
            rows.append((base + i + 1, base + (i * 7 + 3) % 20 + 1, day, kind, 10))
    amounts = {r[0]: r for r in rows}
    full = []
    for r in rows:
        ref_kind = amounts[r[1]][3]
        full.append((*r[:4], 0 if (r[2] == DAY_B and ref_kind == 'x') else r[4]))
    setup = (
        'create table s (id int, ref_id int, day date, kind varchar, amount int);\n'
        f'insert into s values {sql_values(full)};\n'
    )
    model = (
        'create table m as select e.day, sum(e.amount) as total from s e join s f on f.id = e.ref_id '
        'group by e.day;\n'
    )
    project, warehouse = mini(tmp_path / 'selfjoin', setup, m=model)
    result = project.whymoved('m.total', DAY_A, DAY_B, warehouse=warehouse)
    lost = -float(sum(10 for r in rows if r[2] == DAY_B and amounts[r[1]][3] == 'x'))
    assert result.change == lost
    # Each instance is named by the alias the query gives it.
    assert 's.kind (as e)' in result.dimensions and 's.kind (as f)' in result.dimensions
    assert result.contributors[0].where == [('s.kind (as f)', 'x')]
    assert result.contributors[0].contribution == lost
    closes(result)


# Limits are checked, never allowed to overflow


@pytest.mark.parametrize(
    ('options', 'message'),
    [
        ({'segments': -1}, 'segments is between 1 and'),
        ({'segments': 0}, 'segments is between 1 and'),
        ({'segments': 10**9}, 'segments is between 1 and'),
        ({'depth': -2}, 'depth is between 1 and'),
        ({'budget': -1.0}, 'time budget'),
        ({'budget': float('nan')}, 'time budget'),
        ({'budget': 10**9}, 'time budget'),
        ({'max_rows': -5}, 'rows is between'),
        ({'max_rows': 0}, 'rows is between'),
    ],
)
def test_a_limit_out_of_range_is_a_query_error_not_an_overflow(
    shop: Project, options: dict[str, Any], message: str
) -> None:
    with pytest.raises(QueryError, match=message):
        shop.whymoved('order_revenue.revenue', WEEK_A, WEEK_B, **options)


def test_the_cli_refuses_a_negative_limit_with_a_message(
    shop: Project, capsys: pytest.CaptureFixture[str]
) -> None:
    base = [
        '--no-color',
        '-C',
        str(shop.root),
        'whymoved',
        'order_revenue.revenue',
        '--from',
        WEEK_A,
        '--to',
        WEEK_B,
    ]
    for flag, value in (('--segments', '-3'), ('--budget', '-1'), ('--rows', '-1')):
        assert main([*base, f'{flag}={value}']) == 1
        err = capsys.readouterr().err
        assert ('Traceback' not in err and 'between' in err) or 'budget' in err


def test_the_core_refuses_options_out_of_range_and_a_formula_with_no_sum() -> None:
    from konstruct._core import why_moved

    columns: list[list[float | None]] = [[1.0], [1.0], [0.0], [0.0], [1.0]]
    kwargs: dict[str, Any] = {'dimensions': [], 'a': [[1.0]], 'b': [[2.0]], 'counts': columns}
    last: list[list[str | None]] = [[None], [None], [None]]
    formula = [('var', 0.0)]
    for bad in ((-1, 3, 0.9, 10, 2, True), (5, -3, 0.9, 10, 2, True), (5, 3, 0.9, -10, 2, True)):
        with pytest.raises(ValueError, match='between'):
            why_moved('m', formula, last=last, paths=[], facts=[], options=bad, **kwargs)
    with pytest.raises(ValueError, match='reads no sum'):
        why_moved(
            'm', [('const', 2.0)], last=last, paths=[], facts=[], options=(5, 3, 0.9, 10, 2, True), **kwargs
        )


def test_the_mcp_tool_caps_the_rows_it_copies_and_refuses_a_negative_count(shop: Project) -> None:
    import anyio
    from mcp import Client

    from konstruct.interfaces.mcp_server import build_server

    async def call(**arguments: Any) -> tuple[bool, str]:
        async with Client(build_server(shop.root)) as client:
            reply = await client.call_tool(
                'why_moved',
                {'metric': 'order_revenue.revenue', 'period_a': WEEK_A, 'period_b': WEEK_B, **arguments},
            )
            return reply.is_error, str(reply.content)

    assert anyio.run(lambda: call(rows=10**9))[0]
    assert anyio.run(lambda: call(segments=-1))[0]
    failed, content = anyio.run(lambda: call(rows=20))
    assert failed and 'more than 20 rows' in content


# Arithmetic the formulas can reach


def test_a_percentage_is_a_ratio_with_a_constant_factor(tmp_path: Path) -> None:
    # 100.0 * SUM(ok) / COUNT(*) parses as (100 * N) / D.
    rows = [(DAY_A, 'a', i % 4 != 0) for i in range(8)] + [(DAY_B, 'a', i % 2 == 0) for i in range(8)]
    rows += [(DAY_A, 'b', True)] * 4 + [(DAY_B, 'b', i % 4 == 0) for i in range(4)]
    setup = (
        'create table checks (day date, kind varchar, ok boolean);\n'
        f'insert into checks values {sql_values(rows)};\n'
    )
    model = (
        'create table pct as select day, 100.0 * sum(cast(ok as int)) / count(*) as rate '
        'from checks group by day;\n'
    )
    project, warehouse = mini(tmp_path / 'pct', setup, pct=model)
    result = project.whymoved('pct.rate', DAY_A, DAY_B, warehouse=warehouse)
    first, second = [r for r in rows if r[0] == DAY_A], [r for r in rows if r[0] == DAY_B]
    assert result.method == 'rate_mix'
    assert result.value_a == pytest.approx(100.0 * sum(r[2] for r in first) / len(first))
    assert result.value_b == pytest.approx(100.0 * sum(r[2] for r in second) / len(second))
    assert result.rate_effect is not None and result.mix_effect is not None
    assert result.rate_effect + result.mix_effect == pytest.approx(result.change)
    closes(result)


def test_a_quotient_whose_divisor_is_zero_in_some_orders_is_split_over_the_rest(tmp_path: Path) -> None:
    # a / (b - c): 10 / 3 to -10. Moving b first divides by zero; moving c first does not.
    setup = (
        'create table t (day date, kind varchar, a int, b int, c int);\n'
        f'insert into t values {sql_values([(DAY_A, "x", 10, 5, 2), (DAY_B, "x", 20, 2, 4)])};\n'
    )
    model = (
        'create table q as select day, sum(a) / nullif(sum(b) - sum(c), 0) as ratio from t group by day;\n'
    )
    project, warehouse = mini(tmp_path / 'divide', setup, q=model)
    result = project.whymoved('q.ratio', DAY_A, DAY_B, warehouse=warehouse)
    assert result.method == 'shapley'
    assert result.value_a == pytest.approx(10 / 3) and result.value_b == -10
    assert any('divides by zero' in n for n in result.notes)
    assert math.fsum(f.effect for f in result.factors) == pytest.approx(result.change)
    closes(result)


def test_a_filtered_average_is_a_rate_and_a_mix(tmp_path: Path) -> None:
    rows = [(DAY_A, 'a', 10 + i) for i in range(6)] + [(DAY_A, 'b', 40)] * 2
    rows += [(DAY_B, 'a', 8 + i) for i in range(4)] + [(DAY_B, 'b', 44)] * 4
    model = "create table f as select day, avg(amount) filter (where kind in ('a', 'b')) as mean from sales group by day;\n"
    project, warehouse = mini(tmp_path / 'filtered_avg', sales_with(rows), f=model)
    result = project.whymoved('f.mean', DAY_A, DAY_B, warehouse=warehouse)
    first, second = [r[2] for r in rows if r[0] == DAY_A], [r[2] for r in rows if r[0] == DAY_B]
    assert result.method == 'rate_mix'
    assert result.value_a == pytest.approx(sum(first) / len(first))
    assert result.value_b == pytest.approx(sum(second) / len(second))
    assert not any('nulls' in f for c in result.contributors for f in c.facts)
    closes(result)


def test_a_ratio_segment_shows_its_rate_and_its_weight(tmp_path: Path) -> None:
    rows = [(DAY_A, 'a', 10)] * 6 + [(DAY_A, 'b', 20)] * 2 + [(DAY_B, 'a', 9)] * 3 + [(DAY_B, 'b', 24)] * 5
    model = 'create table f as select day, avg(amount) as mean from sales group by day;\n'
    project, warehouse = mini(tmp_path / 'ratio_text', sales_with(rows), f=model)
    result = project.whymoved('f.mean', DAY_A, DAY_B, warehouse=warehouse)
    b = next(c for c in result.contributors if c.where == [('sales.kind', 'b')])
    assert (b.rate_a, b.rate_b) == (20.0, 24.0)
    assert (b.weight_a, b.weight_b) == (0.25, 5 / 8)
    text = str(result)
    assert 'rate 20 to 24; weight 25.0% to 62.5%' in text
    assert '% of the first value' in text and ' points' not in text
    assert b.to_dict()['weight_b'] == 5 / 8 and 'percent_of_first' in b.to_dict()


# Names and values that are not tame, nulls, negatives


def test_hostile_names_and_values_are_quoted_not_run(tmp_path: Path) -> None:
    kind = 'ki"nd; drop table sales'
    value = "x'); drop table sales; --"
    rows = [(DAY_A, value, 30), (DAY_A, 'plain', 5), (DAY_B, value, 10), (DAY_B, 'plain', 5)]
    setup = (
        f'create table sales (day date, "{kind.replace(chr(34), chr(34) * 2)}" varchar, amount int);\n'
        f'insert into sales values {sql_values(rows)};\n'
    )
    project, warehouse = mini(tmp_path / 'hostile', setup, m=BY_DAY)
    result = project.whymoved('m.total', DAY_A, DAY_B, warehouse=warehouse)
    assert result.contributors[0].where == [(f'sales.{kind}', value)]
    assert result.contributors[0].contribution == -20
    json.dumps(document(result))
    assert 'plain' not in {v for c in result.contributors for _, v in c.where} or result.change == -20
    con = duckdb.connect(str(warehouse), read_only=True)
    try:
        assert con.execute('select count(*) from sales').fetchone() == (4,)
    finally:
        con.close()


def test_a_null_is_a_value_a_segment_can_fix(tmp_path: Path) -> None:
    rows = [(DAY_A, None, 50), (DAY_A, 'a', 10), (DAY_B, 'a', 12)]
    project, warehouse = mini(tmp_path / 'null_dim', sales_with(rows), m=BY_DAY)
    result = project.whymoved('m.total', DAY_A, DAY_B, warehouse=warehouse)
    assert result.contributors[0].where == [('sales.kind', None)]
    assert result.contributors[0].contribution == -50
    assert result.contributors[0].label() == 'sales.kind = NULL'
    assert any('is null in these rows' in f for f in result.contributors[0].facts)
    closes(result)


def test_negative_amounts_are_split_exactly(tmp_path: Path) -> None:
    rows = weeks({'sale': 100, 'refund': -20, 'fee': -5}, {'sale': 90, 'refund': -60, 'fee': -5})
    project, warehouse = mini(tmp_path / 'negative', sales_with(rows), m=BY_DAY)
    result = project.whymoved('m.total', DAY_A, DAY_B, warehouse=warehouse)
    assert (result.value_a, result.value_b, result.change) == (75, 25, -50)
    assert [(c.where[0][1], c.contribution) for c in result.contributors] == [('refund', -40), ('sale', -10)]
    closes(result)


# Too many cells: the column of most values goes, and the query is not fetched whole


def test_too_many_cells_drop_the_column_of_the_most_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import konstruct.analysis.whymoved as module

    rows = []
    for day in (DAY_A, DAY_B):
        for i in range(300):
            rows.append((day, f'k{i % 3}', f'r{i % 20}', 5 + (day == DAY_B) * (i % 3 == 0)))
    setup = (
        'create table sales (day date, kind varchar, region varchar, amount int);\n'
        f'insert into sales values {sql_values(rows)};\n'
    )
    project, warehouse = mini(tmp_path / 'cells', setup, m=BY_DAY)
    whole = project.whymoved('m.total', DAY_A, DAY_B, warehouse=warehouse)
    assert set(whole.dimensions) == {'sales.kind', 'sales.region'}
    monkeypatch.setattr(module, 'MAX_CELLS', 30)
    cut = project.whymoved('m.total', DAY_A, DAY_B, warehouse=warehouse)
    # Three kinds and twenty regions make up to 60 cells: the twenty-valued column goes.
    assert cut.dimensions == ['sales.kind']
    assert cut.cells <= 30
    assert cut.change == whole.change
    closes(cut)

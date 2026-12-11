"""konstruct explain: column formulas composed down to sources, and checked against the data."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import duckdb
import pytest

from konstruct import Project, QueryError
from konstruct.interfaces.cli import main


@pytest.fixture
def project(jaffle_built_graph: Path, tmp_path: Path) -> Project:
    copy = tmp_path / 'jaffle_shop'
    shutil.copytree(jaffle_built_graph / 'konstruct-out', copy / 'konstruct-out')
    return Project(copy)


@pytest.mark.dbt
def test_a_dbt_column_composes_through_staging_to_the_seed(project: Project) -> None:
    result = project.explain('orders.credit_card_amount')
    assert result.expression == (
        "SUM(CASE WHEN stg_payments.payment_method = 'credit_card' THEN stg_payments.amount ELSE 0 END)"
    )
    assert result.composed == (
        "SUM(CASE WHEN raw_payments.payment_method = 'credit_card' THEN raw_payments.amount / 100 ELSE 0 END)"
    )
    assert result.sources == ['raw_payments.amount', 'raw_payments.payment_method']
    assert result.complete
    steps = {s.label: s for s in result.steps}
    assert steps['orders.credit_card_amount'].conditions == [
        'GROUP BY: stg_payments.order_id',
        'LEFT JOIN ON: stg_orders.order_id = stg_payments.order_id',
    ]
    assert steps['stg_payments.amount'].expression == 'raw_payments.amount / 100'


@pytest.mark.dbt
def test_composition_crosses_from_an_airflow_sql_file_into_dbt(project: Project) -> None:
    result = project.explain('customer_ltv.lifetime_value')
    assert result.expression == 'customers.customer_lifetime_value'
    assert result.composed == 'SUM(raw_payments.amount / 100)'
    assert result.steps[0].conditions == ['WHERE: customers.customer_lifetime_value > 0']
    text = str(result)
    assert 'In terms of sources\n  = SUM(raw_payments.amount / 100)' in text
    assert '\n      filtered by  customers.customer_lifetime_value > 0\n' in text
    data = result.to_dict()
    assert data['composed'] == 'SUM(raw_payments.amount / 100)'
    assert json.loads(json.dumps(data)) == data


@pytest.mark.dbt
def test_a_source_column_has_no_formula(project: Project) -> None:
    result = project.explain('raw_payments.amount')
    assert result.expression is None and result.composed is None
    assert 'No expression recorded' in str(result)


@pytest.mark.dbt
def test_explain_takes_a_column(project: Project) -> None:
    with pytest.raises(QueryError, match=r'explain takes a column such as orders\.<column>'):
        project.explain('orders')


@pytest.mark.dbt
def test_describe_shows_the_expression_and_the_conditions(project: Project) -> None:
    column = project.describe('orders.amount')
    assert column.expression == 'SUM(stg_payments.amount)'
    assert 'expression' not in column.attrs
    model = project.describe('orders')
    assert model.conditions == [
        'GROUP BY: stg_payments.order_id',
        'LEFT JOIN ON: stg_orders.order_id = stg_payments.order_id',
    ]
    assert 'Joins, filters and grouping (2)' in str(model)


@pytest.mark.dbt
def test_cli_explain(project: Project, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(['explain', 'orders.amount', '-C', str(project.path), '--json']) == 0
    assert json.loads(capsys.readouterr().out)['composed'] == 'SUM(raw_payments.amount / 100)'


# Composed formulas checked against the data

CHAIN = [
    'create table raw.events (id int, price_cents int, qty int, discount double, kind varchar)',
    'create view mart.priced as select id, price_cents / 100.0 as price, qty, coalesce(discount, 0) as discount,'
    ' kind from raw.events',
    'create view mart.lines as with base as (select id, price * qty as gross, discount, kind from mart.priced)'
    " select id, gross * (1 - discount) as net, case when kind = 'refund' then -1 else 1 end as sign from base",
    'create view mart.signed as select l.id, l.net * l.sign as amount from mart.lines as l',
]


def _chain_warehouse(root: Path) -> Path:
    path = root / 'w.duckdb'
    con = duckdb.connect(str(path))
    con.execute('create schema raw')
    con.execute('create schema mart')
    for statement in CHAIN:
        con.execute(statement)
    con.execute(
        'insert into raw.events select i, (i * 37) % 1000, i % 7, case when i % 5 = 0 then null'
        " else (i % 4) / 10.0 end, case when i % 3 = 0 then 'refund' else 'sale' end from range(200) t(i)"
    )
    con.close()
    return path


def test_the_composed_formula_gives_the_same_values_as_the_model(tmp_path: Path) -> None:
    """Row-level chains (no joins, filters or aggregation) must compose exactly: evaluating the
    composed formula over the source table gives the final view's values, row for row."""
    path = _chain_warehouse(tmp_path)
    project = Project(tmp_path)
    project.build()
    result = project.explain('signed.amount')
    assert result.complete
    assert result.sources == [
        'events.discount',
        'events.kind',
        'events.price_cents',
        'events.qty',
    ]
    assert result.composed is not None and 'mart.' not in result.composed
    con = duckdb.connect(str(path), read_only=True)
    formula = result.composed.replace('events.', 'e.')
    composed = con.execute(f'select e.id, {formula} from raw.events as e order by e.id').fetchall()
    actual = con.execute('select id, amount from mart.signed order by id').fetchall()
    con.close()
    assert len(actual) == 200
    assert [(i, round(v, 9)) for i, v in composed] == [(i, round(v, 9)) for i, v in actual]


def test_steps_list_each_column_on_the_way(tmp_path: Path) -> None:
    _chain_warehouse(tmp_path)
    project = Project(tmp_path)
    project.build()
    steps = {s.label: s.expression for s in project.explain('signed.amount').steps}
    assert steps['signed.amount'] == 'lines.net * lines.sign'
    assert steps['lines.net'] == '(priced.price * priced.qty) * (1 - priced.discount)'
    assert steps['priced.price'] == 'events.price_cents / 100.0'
    assert steps['events.qty'] is None


def _viewer_formulas(project: Project) -> dict[str, dict[str, object]]:
    import re

    page = (project.out_dir / 'graph.html').read_text()
    match = re.search(r'<script type="application/json" id="konstruct-explain">(.*?)</script>', page, re.S)
    assert match is not None
    return dict(json.loads(match.group(1))['columns'])


def test_viewer_formulas_are_cached_and_recomputed_downstream_of_a_change(tmp_path: Path) -> None:
    path = _chain_warehouse(tmp_path)
    project = Project(tmp_path)
    project.build()
    amount = 'table.w.mart.signed#amount'
    before = _viewer_formulas(project)[amount]
    assert 'events.price_cents / 100.0' in str(before['c'])
    again = project.build(update=True)
    assert again.cache_misses == 0
    assert _viewer_formulas(project)[amount] == before
    # Change a view two steps upstream: the formula of every column below it must follow.
    con = duckdb.connect(str(path))
    con.execute(CHAIN[1].replace('create view', 'create or replace view').replace('100.0', '1000.0'))
    con.close()
    project.build(update=True)
    after = _viewer_formulas(project)
    assert 'events.price_cents / 1000.0' in str(after[amount]['c'])
    assert after['table.w.mart.priced#qty'] == _viewer_formulas(project)['table.w.mart.priced#qty']


def test_a_composed_formula_does_not_depend_on_what_was_explained_first(tmp_path: Path) -> None:
    from konstruct.analysis.explain import Explainer

    con = duckdb.connect(str(tmp_path / 'w.duckdb'))
    for statement in (
        'create schema raw',
        'create schema mart',
        'create table raw.t (id int, a int)',
        'create view mart.v1_g as select id, coalesce((a / 100), 0) + 1 as g from raw.t',
        'create view mart.v2_c as select id, g as c from mart.v1_g',
    ):
        con.execute(statement)
    con.close()
    project = Project(tmp_path)
    project.build()
    graph = project.graph
    upstream, downstream = graph.nodes['table.w.mart.v1_g#g'], graph.nodes['table.w.mart.v2_c#c']
    alone = Explainer(graph).explain(downstream).composed
    explainer = Explainer(graph)
    explainer.summary(upstream)
    explainer.explain(upstream)
    assert explainer.summary(downstream) == Explainer(graph).summary(downstream)
    assert explainer.explain(downstream).composed == alone


def test_a_formula_cut_short_by_depth_is_not_reused_where_it_could_go_deeper(tmp_path: Path) -> None:
    """A column composed deep inside another's formula stops at the depth limit; composed on
    its own, it goes as far as the limit allows from there, whatever was composed first."""
    from konstruct.analysis.explain import MAX_DEPTH, Explainer

    length = MAX_DEPTH + 15
    for index in range(length):
        source = 'raw.t' if index == 0 else f'main.z{index - 1:02}'
        (tmp_path / f'z{index:02}.sql').write_text(
            f'create table main.z{index:02} as select v + 1 as v from {source}'
        )
    project = Project(tmp_path)
    graph = project.build(dialect='duckdb', warehouses=False, run_dbt=False).graph
    middle = graph.nodes['table.main.z20#v']
    last = graph.nodes[f'table.main.z{length - 1:02}#v']
    alone = Explainer(graph)
    expected = (alone.compose(middle), alone.composed_text(middle))
    assert expected[0].complete and expected[1] is not None and 't.v' in expected[1]
    explainer = Explainer(graph)
    explainer.composed_text(last)
    explainer.compose(last)
    found = explainer.compose(middle)
    assert (found.sources, found.complete) == (expected[0].sources, expected[0].complete)
    assert explainer.composed_text(middle) == expected[1]


def test_a_free_expression_composes_as_a_column_would(tmp_path: Path) -> None:
    """A condition is composed as a column's expression is, and says which columns it reads; a
    boundary column is composed as a source, as the build that stopped there saw it."""
    from konstruct.analysis.explain import Explainer
    from konstruct.core.graph import Node

    (tmp_path / 'a.sql').write_text('create table main.a as select v - 1 as w from raw.t')
    (tmp_path / 'b.sql').write_text('create table main.b as select w * 2 as x from main.a')
    graph = Project(tmp_path).build(dialect='duckdb', warehouses=False, run_dbt=False).graph
    explainer = Explainer(graph, qualified=True)
    tree = explainer.namer.parse('main.b.x > 0 AND raw.t.v IS NOT NULL')
    assert tree is not None
    read: list[Node] = []
    composed = explainer.compose_sql(tree, read.append)
    assert composed.sql(dialect='duckdb') == '((raw.t.v - 1) * 2) > 0 AND NOT raw.t.v IS NULL'
    assert read == [graph.nodes['table.main.b#x'], graph.nodes['table.raw.t#v']]
    stopped = Explainer(graph, qualified=True, boundary=['table.main.a#w'])
    x = graph.nodes['table.main.b#x']
    assert stopped.composed_text(x) == 'main.a.w * 2'
    assert (stopped.compose(x).sources, stopped.compose(x).complete) == (frozenset({'table.main.a#w'}), True)


def test_tidying_brackets_keeps_meaning_and_is_the_same_alone_or_inside() -> None:
    import sqlglot
    from sqlglot import exp

    from konstruct.analysis.explain import _unparen

    xor = exp.and_(exp.Paren(this=exp.Xor(this=exp.column('a'), expression=exp.column('b'))), exp.column('c'))
    assert _unparen(xor).sql('mysql') == '(a XOR b) AND c'
    assert _unparen(sqlglot.parse_one('(a || b) || c')).sql() == '(a || b) || c'
    assert _unparen(sqlglot.parse_one('((a + b)) * c')).sql() == '(a + b) * c'
    alone = _unparen(sqlglot.parse_one('coalesce((a / 100), 0) + 1')).sql()
    inside = _unparen(sqlglot.parse_one('(coalesce((a / 100), 0) + 1)')).sql()
    assert alone == inside == 'COALESCE(a / 100, 0) + 1'


def test_brackets_that_still_matter_are_kept() -> None:
    import sqlglot

    from konstruct.analysis.explain import _unparen

    assert _unparen(sqlglot.parse_one('(addr).city', read='duckdb')).sql('duckdb') == '(addr).city'
    assert (
        _unparen(sqlglot.parse_one('((a > 0) OR (b > 0))', read='duckdb')).sql('duckdb') == 'a > 0 OR b > 0'
    )
    # Built directly: sqlglot's own parser recurses too deeply for such a formula on Python 3.11.
    from sqlglot import exp

    deep: exp.Expr = exp.column('a')
    for i in range(1500):
        deep = exp.Paren(this=exp.Add(this=deep, expression=exp.column(f'c{i}')))
    tidied = _unparen(deep)
    assert isinstance(tidied, exp.Add) and tidied.expression.name == 'c1499'


def test_an_or_composed_into_an_and_keeps_its_brackets(tmp_path: Path) -> None:
    con = duckdb.connect(str(tmp_path / 'w.duckdb'))
    for statement in (
        'create schema raw',
        'create schema mart',
        'create table raw.t (id int, a int, b int, c int)',
        'create view mart.v1 as select id, a > 0 or b > 0 as flag, c from raw.t',
        'create view mart.v2 as select id, flag and c > 0 as both_ from mart.v1',
    ):
        con.execute(statement)
    con.close()
    project = Project(tmp_path)
    project.build()
    assert project.explain('v2.both_').composed == '(t.a > 0 OR t.b > 0) AND t.c > 0'


def _tree_text(explainer: Any, node: Any) -> str | None:
    from konstruct.analysis.explain import _unparen

    composed = explainer.compose(node)
    if composed.tree is None:
        return None
    text: str = _unparen(composed.tree.copy()).sql(dialect=explainer.namer.sqlglot, copy=False)
    return text


def test_composed_text_is_the_composed_tree_printed(tmp_path: Path) -> None:
    from konstruct.analysis.explain import Explainer
    from tests.test_scale import make_project

    con = duckdb.connect(str(tmp_path / 'w.duckdb'))
    for statement in (
        'create schema raw',
        'create schema mart',
        'create table raw.t (id int, a int, b int, c int, s struct(city varchar))',
        'create view mart.v1 as select id, (a + b) as total, a > 0 or b > 0 as flag, (s) as s, '
        'coalesce((a / 100), 0) + 1 as g, -(a - b) as neg, ((a)) as a, c from raw.t',
        'create view mart.v2 as select id, total * 2 as twice, flag and c > 0 as both_, (s).city as city, '
        '(g) * (total) as product, neg + 1 as n1, a - neg as diff, (((total))) as again from mart.v1',
        'create view mart.v3 as select twice / product as ratio, not both_ as neither, '
        'case when (diff > 0) then (again) else (twice) end as pick from mart.v2',
    ):
        con.execute(statement)
    con.close()
    (tmp_path / 'big').mkdir()
    make_project(tmp_path / 'big', 60, 6)
    (tmp_path / 'quoted').mkdir()
    make_project(tmp_path / 'quoted', 40, 6, database='wh-1')
    # Readings of a model joined to itself, over a database whose name needs quotes and over a
    # table function with a lambda in a formula.
    pairs = tmp_path / 'pairs'
    pairs.mkdir()
    (pairs / 'stg.sql').write_text(
        'create table main.stg as select price * 2 as price, id, '
        'list_transform(tags, x -> x || \'a\') as tags from "ds6-module-2".ingestion.items'
    )
    (pairs / 'fn.sql').write_text(
        "create table main.fn as select id, amount * 2 as amount from read_parquet(getvariable('x'))"
    )
    (pairs / 'pairs.sql').write_text(
        'create table main.pairs as select a.id, sum(a.price - b.price) as gap, a.tags, '
        'max(f.amount - g.amount) as spread from main.stg a join main.stg b on b.id = a.id '
        'join main.fn f on f.id = a.id join main.fn g on g.id = b.id group by a.id, a.tags'
    )
    (pairs / 'top.sql').write_text(
        'create table main.top as select p.gap + q.gap as total, p.tags, p.spread from main.pairs p '
        'join main.pairs q on q.id = p.id'
    )
    for root in (tmp_path, tmp_path / 'big', tmp_path / 'quoted', pairs):
        project = Project(root)
        project.build(run_dbt=False, warehouses=False, dialect='duckdb')
        columns = [n for n in project.graph.nodes.values() if n.kind == 'column']
        assert columns
        for qualified in (False, True):
            explainer = Explainer(project.graph, qualified=qualified)
            for column in columns:
                expected = _tree_text(Explainer(project.graph, qualified=qualified), column)
                assert explainer.composed_text(column) == expected, column.id
    texts = [Explainer(project.graph).composed_text(c) for c in columns]
    assert any(t is not None and '#(stg#1)(pairs#2)' in t for t in texts), texts


TEXT_INPUTS = {
    'col': 'db.s.r0.a',
    'lit': '1',
    'add': 'db.s.r0.a + db.s.r0.b',
    'fn': 'UPPER(db.s.r0.a)',
    'cmp': 'db.s.r0.a > 0',
    'or': 'db.s.r0.a > 0 OR db.s.r0.b > 0',
    'cast': 'CAST(db.s.r0.a AS INT)',
    'mod': 'db.s.r0.a % 7',
}
TEXT_CONTEXTS = [
    'x + y',
    'x * (y - 1)',
    'MOD(x, 7)',
    'x % y',
    'COALESCE(x, y)',
    'CASE WHEN x > 0 THEN y ELSE 0 END',
    'CASE WHEN x THEN y END',
    'COUNTIF(x)',
    'UPPER(x)',
    'x = ANY(ARRAY[y])',
    'x + INTERVAL x DAY',
    'NOT x',
    'x AND y',
    'SUM(x) OVER (PARTITION BY y)',
    'x IN (y)',
    'x BETWEEN y AND 1',
    'ROUND(x / y, 2)',
]


@pytest.mark.parametrize(
    'dialect', ['duckdb', 'bigquery', 'snowflake', 'databricks', 'postgres', 'tsql', 'oracle']
)
def test_composed_text_matches_the_tree_in_every_context(dialect: str) -> None:
    """Each input shape in each context gives the text the composed tree prints, in dialects
    whose printers look at an operand's kind (BigQuery's MOD, T-SQL's conditions)."""
    import re

    import sqlglot

    from konstruct.analysis.explain import Explainer
    from konstruct.core.graph import Graph, Node
    from konstruct.core.sql import _unbracket

    graph = Graph()
    graph.meta['dialect'] = dialect
    r0 = graph.add_node(Node(id='table.db.s.r0', kind='table', name='r0', relation='db.s.r0'))
    r1 = graph.add_node(Node(id='table.db.s.r1', kind='table', name='r1', relation='db.s.r1'))
    r2 = graph.add_node(Node(id='table.db.s.r2', kind='table', name='r2', relation='db.s.r2'))
    graph.add_column(r0, 'a')
    graph.add_column(r0, 'b')

    def written(sql: str) -> str | None:
        try:
            return _unbracket(sqlglot.parse_one(sql, read=dialect).sql(dialect=dialect))
        except Exception:  # a form this dialect does not have
            return None

    for name, sql in TEXT_INPUTS.items():
        expression = written(sql)
        if expression is not None:
            column = graph.add_column(r1, name, attrs={'expression': expression})
            graph.add_edge(column.id, 'table.db.s.r0#a', 'derived_from')
            graph.add_edge(column.id, 'table.db.s.r0#b', 'derived_from')
    count = 0
    for context in TEXT_CONTEXTS:
        for x in TEXT_INPUTS:
            sql = re.sub(r'\by\b', 'db.s.r1.col', re.sub(r'\bx\b', f'db.s.r1.{x}', context))
            expression = written(sql)
            if expression is None or f'table.db.s.r1#{x}' not in graph.nodes:
                continue
            count += 1
            column = graph.add_column(r2, f'z{count}', attrs={'expression': expression})
            graph.add_edge(column.id, f'table.db.s.r1#{x}', 'derived_from')
            if 'table.db.s.r1#col' in graph.nodes:
                graph.add_edge(column.id, 'table.db.s.r1#col', 'derived_from')
    assert count > 50
    for column in [n for n in graph.nodes.values() if n.kind == 'column']:
        assert Explainer(graph).composed_text(column) == _tree_text(Explainer(graph), column), (
            column.attrs.get('expression')
        )


def test_a_placeholder_in_the_sql_text_is_not_mistaken_for_one(tmp_path: Path) -> None:
    from konstruct.analysis.explain import Explainer

    con = duckdb.connect(str(tmp_path / 'w.duckdb'))
    con.execute('create table t (s varchar, a int, b int)')
    con.execute('create view v1 as select upper(s) as su, a + b as total from t')
    con.execute("create view v2 as select case when su = 'KSLOT1KSLOT' then total end as pick from v1")
    con.close()
    project = Project(tmp_path)
    project.build(run_dbt=False)
    graph = project.graph
    [pick] = [n for n in graph.nodes.values() if n.kind == 'column' and n.name == 'pick']
    text = Explainer(graph).composed_text(pick)
    assert text == _tree_text(Explainer(graph), pick)
    assert text is not None and "'KSLOT1KSLOT'" in text


def test_conflicts_see_one_formula_written_two_ways_in_bigquery(tmp_path: Path) -> None:
    # MOD over a derived input prints as the composed tree does, so the two are one formula.
    (tmp_path / 'konstruct.toml').write_text('dialect = "bigquery"\n')
    (tmp_path / 'a.sql').write_text('create table p.s.base as select gross, refunds from p.s.raw')
    (tmp_path / 'b.sql').write_text(
        'create table p.s.net as select gross - refunds as net_cents from p.s.base'
    )
    (tmp_path / 'c.sql').write_text(
        'create table p.s.finance as select mod(gross - refunds, 100) as revenue_remainder from p.s.base'
    )
    (tmp_path / 'd.sql').write_text(
        'create table p.s.marketing as select mod(net_cents, 100) as revenue_remainder from p.s.net'
    )
    project = Project(tmp_path)
    project.build(run_dbt=False, warehouses=False)
    assert project.conflicts().conflicts == []


@pytest.mark.parametrize('dialect', ['bigquery', 'tsql'])
def test_a_cycle_through_a_context_composed_as_a_tree_stops_where_the_text_does(dialect: str) -> None:
    from konstruct.analysis.explain import Explainer
    from konstruct.core.graph import Graph, Node

    graph = Graph()
    graph.meta['dialect'] = dialect
    tables = {
        n: graph.add_node(Node(id=f'table.db.s.{n}', kind='table', name=n, relation=f'db.s.{n}'))
        for n in ('r0', 'r1', 'r2', 'r3')
    }
    graph.add_column(tables['r0'], 'x')
    graph.add_column(tables['r0'], 'k')
    inner = 'MOD(db.s.r1.a, db.s.r3.k)' if dialect == 'bigquery' else 'IIF(db.s.r1.a, 1, db.s.r3.k)'
    columns = {
        'r1.a': ('db.s.r2.b + db.s.r0.x', ['r2.b', 'r0.x']),
        'r2.b': (inner, ['r1.a', 'r3.k']),
        'r3.k': ('db.s.r0.k', ['r0.k']),
    }
    for ref, (expression, _) in columns.items():
        table, name = ref.split('.')
        graph.add_column(tables[table], name, attrs={'expression': expression})
    for ref, (_, inputs) in columns.items():
        for source in inputs:
            graph.add_edge(
                f'table.db.s.{ref.replace(".", "#")}',
                f'table.db.s.{source.replace(".", "#")}',
                'derived_from',
            )
    for ref in columns:
        node = graph.nodes[f'table.db.s.{ref.replace(".", "#")}']
        assert Explainer(graph).composed_text(node) == _tree_text(Explainer(graph), node), ref


def test_distinct_limit_and_order_conditions_have_short_names(tmp_path: Path) -> None:
    con = duckdb.connect(str(tmp_path / 'w.duckdb'))
    con.execute('create schema raw')
    con.execute('create schema mart')
    con.execute('create table raw.events (customer_id int, amount int)')
    con.execute(
        'create view mart.top_amounts as select distinct customer_id, amount from raw.events'
        ' order by amount desc, customer_id limit 10 offset 5'
    )
    con.close()
    project = Project(tmp_path)
    project.build()
    assert project.explain('top_amounts.amount').steps[0].conditions == [
        'DISTINCT BEFORE LIMIT: events.amount, events.customer_id',
        'LIMIT: 10',
        'OFFSET: 5',
        'ORDER BY: events.amount DESC, events.customer_id',
    ]


@pytest.mark.parametrize(
    ('text', 'label', 'clause', 'terms'),
    [
        (
            'ORDER BY BEFORE LIMIT: db.t.a DESC, db.t.b',
            'ORDER BY BEFORE LIMIT',
            'ORDER BY',
            ['db.t.a DESC', 'db.t.b'],
        ),
        ('GROUP BY: db.t.a, UPPER(db.t.b)', 'GROUP BY', 'GROUP BY', ['db.t.a', 'UPPER(db.t.b)']),
        (
            'LEFT JOIN WHERE: db.t.a > 1 AND db.t.b = 2',
            'LEFT JOIN WHERE',
            'WHERE',
            ['db.t.a > 1 AND db.t.b = 2'],
        ),
        ('UNION: DISTINCT', 'UNION', 'UNION', None),
        ('LIMIT: 10', 'LIMIT', 'LIMIT', None),
        ('db.t.a = 1', '', '', ['db.t.a = 1']),
    ],
)
def test_a_condition_is_split_into_its_terms_one_way(
    text: str, label: str, clause: str, terms: list[str] | None
) -> None:
    from sqlglot import parse_one

    from konstruct.analysis.explain import condition_terms

    found = condition_terms(text, parse_one)
    assert (found.label, found.clause) == (label, clause)
    assert (None if found.terms is None else [t.sql() for t in found.terms]) == terms


def test_each_reading_of_a_model_read_twice_composes_down_as_its_own(tmp_path: Path) -> None:
    """A self-join of a model reads two rows of it, so its formula says which reading each column is
    from, and so does that formula composed down to the source the model reads once."""
    (tmp_path / 'base.sql').write_text(
        'create table main.base as select id, customer_id, amount * 2 as amount from raw.orders'
    )
    (tmp_path / 'pairs.sql').write_text(
        'create table main.pairs as select o.id, max(o.amount - p.amount) as gap from main.base o '
        'join main.base p on p.customer_id = o.id group by o.id'
    )
    project = Project(tmp_path)
    project.build(warehouses=False, run_dbt=False)
    result = project.explain('pairs.gap')
    assert result.expression == 'MAX("base#1".amount - "base#2".amount)'
    # Each reading of base reads orders once more: named through that reading, not as a reading the
    # query makes of orders itself.
    assert result.composed == 'MAX(("orders#(base#1)".amount * 2) - ("orders#(base#2)".amount * 2))'
    assert result.sources == ['orders.amount']
    [pairs] = [s for s in result.steps if s.label == 'pairs.gap']
    assert pairs.conditions == ['GROUP BY: "base#1".id', 'JOIN ON: "base#2".customer_id = "base#1".id']


def test_readings_and_clauses_are_worded_in_the_text(tmp_path: Path) -> None:
    """The text explain prints names a reading of a relation in words, not by the label that tells
    readings apart in the formula (``"orders#(base#1)"``), and each clause plainly; the formula
    itself, which locks and identities compare, keeps the label."""
    (tmp_path / 'base.sql').write_text(
        'create table main.base as select id, customer_id, amount * 2 as amount from raw.orders'
    )
    (tmp_path / 'pairs.sql').write_text(
        'create table main.pairs as select o.id, max(o.amount - p.amount) as gap from main.base o '
        'join main.base p on p.customer_id = o.id group by o.id'
    )
    (tmp_path / 'ranked.sql').write_text(
        'create table main.ranked as select o.id, sum(o.amount) as total, '
        'row_number() over (order by sum(o.amount)) as place from raw.orders o '
        'left join raw.customers c on c.id = o.customer_id group by o.id'
    )
    project = Project(tmp_path)
    project.build(warehouses=False, run_dbt=False)
    result = project.explain('pairs.gap')
    assert result.composed == 'MAX(("orders#(base#1)".amount * 2) - ("orders#(base#2)".amount * 2))'
    text = str(result)
    assert '#' not in text and 'BY' not in text and 'JOIN' not in text, text
    assert (
        '= MAX((orders.amount (read through the first reading of base) * 2) - '
        '(orders.amount (read through the second reading of base) * 2))'
    ) in text
    assert 'grouped by  base.id (first reading)' in text
    assert 'joined on   base.customer_id (second reading) = base.id (first reading)' in text
    text = str(project.explain('ranked.place'))
    assert 'BEFORE' not in text and 'WINDOW' not in text, text
    assert 'grouped by      orders.id  (before the window functions)' in text
    assert 'left joined on  customers.id = orders.customer_id  (before the window functions)' in text


@pytest.mark.parametrize(
    ('text', 'worded'),
    [
        ('"base#1".id > 0', 'base.id (first reading) > 0'),
        (
            'ecom."raw_orders#(stg_orders)".order_total',
            'ecom.raw_orders.order_total (read through stg_orders)',
        ),
        ('`t#2`.amount', 't.amount (second reading)'),
        # A string that holds what reads like a label, a column whose quoted name holds ``#``, and
        # a name with ``#`` that is not quoted are not labels: Konstruct quotes each label it writes,
        # and a label always qualifies a column.
        ("x = 'abc#1'", None),
        ('x = \'"base#1".id\' and "base#1".id = 2', 'x = \'"base#1".id\' and base.id (first reading) = 2'),
        ('orders."ADDR#2" = 1', None),
        ('ADDR#2 + 1', None),
        ('orders.ADDR#2.x', None),
    ],
)
def test_only_a_label_konstruct_wrote_is_worded(text: str, worded: str | None) -> None:
    from konstruct.analysis.explain import readable

    assert readable(text) == (text if worded is None else worded)


def test_a_database_whose_name_needs_quotes_composes_down_to_its_source(tmp_path: Path) -> None:
    """A database named ``ds6-module-2`` is quoted wherever the formula names it: printed bare, it
    reads back as a subtraction, which names no column, so the formula has no sources."""
    from konstruct.analysis.explain import Explainer

    (tmp_path / 'stg.sql').write_text(
        'create table main.stg as select price * 2 as price, id from "ds6-module-2".ingestion.items'
    )
    (tmp_path / 'pairs.sql').write_text(
        'create table main.pairs as select a.id, sum(a.price - b.price) as gap from main.stg a '
        'join main.stg b on b.id = a.id group by a.id'
    )
    project = Project(tmp_path)
    graph = project.build(dialect='duckdb', warehouses=False, run_dbt=False).graph
    result = project.explain('pairs.gap')
    assert result.composed == 'SUM(("items#(stg#1)".price * 2) - ("items#(stg#2)".price * 2))'
    assert result.sources == ['items.price']
    composed = Explainer(graph, qualified=True).composed_text(graph.nodes['table.main.pairs#gap'])
    assert composed == (
        'SUM(("ds6-module-2".ingestion."items#(main.stg#1)".price * 2)'
        ' - ("ds6-module-2".ingestion."items#(main.stg#2)".price * 2))'
    )


@pytest.mark.parametrize('dialect', ['duckdb', 'snowflake', 'bigquery', 'tsql'])
def test_a_quoted_name_is_read_as_the_parser_reads_it(dialect: str) -> None:
    """The fast path that builds a qualified column without the parser reads quoted parts too, and
    reads them as the parser does."""
    import sqlglot

    from konstruct.analysis.explain import _Namer
    from konstruct.core.graph import Graph
    from konstruct.core.sql import _sql_name

    namer = _Namer(Graph(), dialect)
    for name in ['ds6-module-2.ingestion.orders#1.order-id', 'db.main.a"b.x', 'db.main.t.2024', 'm.t.x']:
        text = _sql_name(name, dialect)
        assert namer.parse(text) == sqlglot.parse_one(text, read=dialect), text


def test_a_reading_of_a_relation_built_from_a_table_function_is_not_put_on_its_schema(
    tmp_path: Path,
) -> None:
    """A table function's column is of no relation where it reads no files by a literal path: it
    is named by the call, so composing through a reading of the model that reads it names no schema
    as that reading (``main#(base#1)``), and each reading still names its own rows: the gap is not
    a column less itself. A lambda's parameter is no column read."""
    (tmp_path / 'base.sql').write_text(
        'create table main.base as select id, amount * 2 as amount, '
        "list_transform(tags, x -> x || 'a') as tags from read_parquet(getvariable('x'))"
    )
    (tmp_path / 'pairs.sql').write_text(
        'create table main.pairs as select o.id, max(o.amount - p.amount) as gap, o.tags from main.base o '
        'join main.base p on p.id = o.id group by o.id, o.tags'
    )
    project = Project(tmp_path)
    project.build(dialect='duckdb', warehouses=False, run_dbt=False)
    rows = "read_parquet(getvariable('x'))"
    assert project.explain('pairs.gap').composed == (
        f'MAX(("{rows}#(base#1)".amount * 2) - ("{rows}#(base#2)".amount * 2))'
    )
    assert (
        project.explain('pairs.tags').composed
        == f'LIST_TRANSFORM("{rows}#(base#1)".tags, LAMBDA x : x || \'a\')'
    )


def test_a_formula_composes_down_to_the_files_a_model_reads(tmp_path: Path) -> None:
    """Files read by a literal path are a relation, so a formula built on a model that reads them
    composes to their columns, which are its sources; a self-join of a model names each reading."""
    (tmp_path / 'sales.sql').write_text(
        "create table main.sales as select id, country, sum(amount) as amount from read_parquet('data/sales/*.parquet') "
        'group by 1, 2'
    )
    (tmp_path / 'pairs.sql').write_text(
        'create table main.pairs as select o.id, o.amount - p.amount as gap from main.sales o '
        'join main.sales p on p.id = o.id'
    )
    project = Project(tmp_path)
    graph = project.build(dialect='duckdb', warehouses=False, run_dbt=False).graph
    # Qualified, as a review and a diff print it: the path as written, not the key's escapes.
    from konstruct.analysis.explain import Explainer

    assert Explainer(graph, qualified=True).composed_text(graph.nodes['table.main.sales#amount']) == (
        'SUM(file.parquet."data/sales/*.parquet".amount)'
    )
    amount = project.explain('sales.amount')
    assert amount.composed == 'SUM("data/sales/*.parquet".amount)'
    assert amount.sources == ['data/sales/*.parquet.amount']
    gap = project.explain('pairs.gap')
    assert gap.composed == (
        'SUM("data/sales/*.parquet#(sales#2)".amount) - SUM("data/sales/*.parquet#(sales#1)".amount)'
    )
    assert gap.sources == ['data/sales/*.parquet.amount']


JOINED_ON_TRUE = (
    'create table main.pairs as select a.id, b.amount from raw.orders a left join raw.orders b on true '
    'left join raw.orders c on c.customer_id = b.customer_id'
)


def _joined_on_true(root: Path) -> Path:
    """A project whose model joins a reading on an ON that does not name it, which the build lists
    once more naming the reading."""
    root.mkdir(parents=True, exist_ok=True)
    (root / 'konstruct.toml').write_text('dialect = "duckdb"\n')
    (root / 'pairs.sql').write_text(JOINED_ON_TRUE)
    assert main(['build', str(root), '--no-warehouse', '-q']) == 0
    return root


def test_a_join_named_for_its_reading_is_shortened_as_other_names_are(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _joined_on_true(tmp_path / 'project')
    for args in (['describe', 'pairs'], ['explain', 'pairs.amount']):
        capsys.readouterr()
        assert main(['--no-color', '-C', str(root), *args]) == 0
        out = capsys.readouterr().out
        assert 'left joined to orders (first reading) on' in out, out
        assert 'raw.orders' not in out


def test_a_relation_named_in_four_parts_is_named_without_error() -> None:
    """A relation in a project, a catalog and a schema (``proj.cat.sch.orders``) has four parts:
    its columns are named with every part, the first two as one catalog."""
    from konstruct.analysis.explain import _Namer
    from konstruct.core.graph import Graph, Node

    graph = Graph()
    relation = Node(
        id='table.proj.cat.sch.orders', kind='table', name='orders', relation='proj.cat.sch.orders'
    )
    graph.add_node(relation)
    namer = _Namer(graph, 'bigquery')
    namer.qualified = True
    assert namer.column('amount', relation).sql(dialect='bigquery') == 'proj.cat.sch.orders.amount'
    namer.qualified = False
    assert namer.column('amount', relation).sql(dialect='bigquery') == 'orders.amount'

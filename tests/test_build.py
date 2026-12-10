from __future__ import annotations

import json
import os
import re
import shutil
import uuid
from pathlib import Path
from typing import Any

import duckdb
import pytest

from konstruct.analysis.diff import Context
from konstruct.analysis.explain import Explainer
from konstruct.analysis.lock import Pinner
from konstruct.core.graph import Graph, Node
from konstruct.engine.build import Cache, RelationIndex, build
from konstruct.engine.config import ConfigError, load_config

from .conftest import cpu_seconds
from .test_warehouse import require


@pytest.fixture
def jaffle_graph(jaffle_built_graph: Path) -> Graph:
    return Graph.read(jaffle_built_graph / 'konstruct-out' / 'graph.json')


def edges(graph: Graph, kind: str) -> set[tuple[str, str]]:
    return {(e.source, e.target) for e in graph.edges if e.kind == kind}


# The jaffle_shop example, end to end


@pytest.mark.dbt
def test_example_builds_every_output(jaffle_built_graph: Path, jaffle_graph: Graph) -> None:
    out = jaffle_built_graph / 'konstruct-out'
    assert {p.name for p in out.iterdir()} == {
        'graph.json',
        'REPORT.md',
        'graph.html',
        'explain.json',
        'ontology.yml',
        'BRIEF.md',
        'cache.json',
    }
    assert jaffle_graph.warnings == []
    assert jaffle_graph.meta['dialect'] == 'duckdb'
    assert jaffle_graph.meta['inputs'] == {
        'dbt_projects': 1,
        'warehouses': 1,
        'dbt_models': 6,
        'airflow_dags': 1,
        'dagster_assets': 0,
        'dagster_ops': 0,
        'definitions': 6,
        'sql_files': 0,
    }
    # The build is timed against its minute in the end-to-end CI job, alone on its runner; here it
    # shares the machine with the other test workers.
    assert jaffle_graph.meta['build_seconds'] > 0


@pytest.mark.dbt
def test_example_column_lineage(jaffle_graph: Graph) -> None:
    derived = {
        (e.source, e.target): e.attrs.get('transform') for e in jaffle_graph.edges if e.kind == 'derived_from'
    }
    assert (
        derived[('model.jaffle_shop.orders#amount', 'model.jaffle_shop.stg_payments#amount')] == 'transformed'
    )
    assert (
        derived[('model.jaffle_shop.stg_payments#amount', 'seed.jaffle_shop.raw_payments#amount')]
        == 'transformed'
    )
    assert derived[('model.jaffle_shop.stg_orders#order_id', 'seed.jaffle_shop.raw_orders#id')] == 'direct'
    assert (
        derived[('model.jaffle_shop.customers#first_name', 'model.jaffle_shop.stg_customers#first_name')]
        == 'direct'
    )
    # Every column of every model has lineage.
    for model in (n for n in jaffle_graph.nodes.values() if n.kind == 'model'):
        for column in jaffle_graph.columns_of(model.id):
            if not column.attrs.get('documented_only'):
                assert jaffle_graph.out_edges(column.id, 'derived_from'), column.id


@pytest.mark.dbt
def test_example_join_keys_are_references(jaffle_graph: Graph) -> None:
    references = {
        (e.source, e.target)
        for e in jaffle_graph.edges
        if e.kind == 'feeds' and e.attrs.get('role') == 'reference'
    }
    assert ('model.jaffle_shop.stg_payments#order_id', 'model.jaffle_shop.orders') in references
    assert ('model.jaffle_shop.stg_orders#customer_id', 'model.jaffle_shop.customers') in references


@pytest.mark.dbt
def test_example_warehouse_merges_into_dbt_nodes(jaffle_graph: Graph) -> None:
    orders = jaffle_graph.nodes['model.jaffle_shop.orders']
    assert orders.origins == ['dbt', 'duckdb']
    assert orders.attrs['in_warehouse'] is True
    stg = jaffle_graph.nodes['model.jaffle_shop.stg_orders']
    assert stg.attrs['table_type'] == 'view'
    # dbt views are not analysed a second time from the warehouse definition.
    assert not any(e.attrs.get('origin') == 'warehouse' for e in jaffle_graph.edges)
    missing = jaffle_graph.column('model.jaffle_shop.customers', 'total_order_amount')
    assert missing is not None and missing.attrs.get('documented_only')


@pytest.mark.dbt
def test_example_airflow_tasks_run_dbt_nodes(jaffle_graph: Graph) -> None:
    runs = edges(jaffle_graph, 'runs')
    task = 'task.jaffle_shop_daily.'
    assert (task + 'dbt_seed', 'seed.jaffle_shop.raw_orders') in runs
    assert (task + 'dbt_run_staging', 'model.jaffle_shop.stg_payments') in runs
    assert (task + 'dbt_run_staging', 'model.jaffle_shop.orders') not in runs
    assert (task + 'dbt_run_marts', 'model.jaffle_shop.orders') in runs
    tested = {target for source, target in runs if source == task + 'dbt_test'}
    assert len(tested) == 26
    assert ('dag.jaffle_shop_daily', task + 'notify_crm') in runs
    assert (task + 'dbt_test', task + 'build_customer_ltv') in edges(jaffle_graph, 'precedes')


@pytest.mark.dbt
def test_example_airflow_sql_task_lineage(jaffle_graph: Graph) -> None:
    ltv = jaffle_graph.node_for_relation('jaffle_shop.reporting.customer_ltv')
    assert ltv is not None and ltv.kind == 'table'
    assert sorted(ltv.origins) == ['airflow', 'duckdb']
    task = 'task.jaffle_shop_daily.build_customer_ltv'
    feeds = edges(jaffle_graph, 'feeds')
    assert (task, ltv.id) in feeds
    assert ('model.jaffle_shop.customers', task) in feeds
    assert ('model.jaffle_shop.customers', ltv.id) in feeds
    lineage = jaffle_graph.out_edges(f'{ltv.id}#lifetime_value', 'derived_from')
    assert [(e.target, e.attrs['transform'], e.attrs['via']) for e in lineage] == [
        ('model.jaffle_shop.customers#customer_lifetime_value', 'direct', task)
    ]
    segment = [e.target for e in jaffle_graph.out_edges(f'{ltv.id}#segment', 'derived_from')]
    assert segment == ['model.jaffle_shop.customers#number_of_orders']
    # The asset URI in the TaskFlow outlet resolves to the same table.
    assert ('task.jaffle_shop_daily.notify_crm', ltv.id) in feeds


# --update


@pytest.mark.dbt
def test_update_reuses_unchanged_work_and_redoes_changed_models(jaffle: Path, dbt_on_path: None) -> None:
    first = build(load_config(jaffle), update=False)
    assert first.cache_hits == 0
    again = build(load_config(jaffle), update=True)
    assert again.cache_misses == 0
    assert again.cache_hits == first.cache_misses
    assert again.graph.to_dict()['edges'] == first.graph.to_dict()['edges']

    model = jaffle / 'models' / 'orders.sql'
    model.write_text(
        model.read_text().replace(
            'order_payments.total_amount as amount', 'order_payments.total_amount as amount_total'
        )
    )
    changed = build(load_config(jaffle), update=True)
    # orders changed, and customers is unaffected; dbt regenerated the manifest because it was stale.
    assert 1 <= changed.cache_misses <= 2
    assert changed.graph.column('model.jaffle_shop.orders', 'amount_total') is not None


def test_cache_ignores_other_versions(tmp_path: Path) -> None:
    path = tmp_path / 'cache.json'
    path.write_text(json.dumps({'version': 1, 'konstruct': '0.0.0', 'entries': {'k': 1}}))
    assert Cache(path, enabled=True).entries == {}
    path.write_text('not json')
    assert Cache(path, enabled=True).entries == {}
    cache = Cache(path, enabled=False)
    assert cache.get_or_compute('a', lambda: 5) == 5
    cache.save()
    reloaded = Cache(path, enabled=True)
    assert reloaded.get_or_compute('a', lambda: 6) == 5
    assert (reloaded.hits, reloaded.misses) == (1, 0)


# Projects without dbt, and configuration


def make_warehouse(path: Path) -> None:
    con = duckdb.connect(str(path))
    con.execute('create schema raw')
    con.execute('create table raw.events (id int, user_id int, kind varchar, occurred_at timestamp)')
    con.execute('create table raw.users (id int, email varchar)')
    con.execute(
        'create view main.user_events as select u.email, count(*) as events '
        'from raw.events e join raw.users u on u.id = e.user_id group by 1'
    )
    con.close()


def guessed_project(root: Path) -> Graph:
    """Without a warehouse, raw.src has the columns m1 reads, and m2's star selects only those."""
    (root / 'm1.sql').write_text('create table main.m1 as select id, amount from raw.src')
    (root / 'm2.sql').write_text('create table main.m2 as select * from raw.src')
    (root / 'm3.sql').write_text(
        'create table main.m3 as\n'
        'with q as (select * from main.m2 a join raw.other o on a.id = o.a_id) select region from q'
    )
    return build(load_config(root)).graph


def test_a_build_records_the_relations_whose_columns_it_only_guessed(tmp_path: Path) -> None:
    graph = guessed_project(tmp_path)
    # raw.other is only read. m3's star over guessed columns reads region, which its output names
    # alone, so region is every column m3 has.
    assert graph.guessed_relations() == ['main.m2', 'raw.other', 'raw.src']
    assert {e.target for e in graph.out_edges('table.main.m3#region', 'derived_from')} == {
        'table.main.m2#region',
        'table.raw.other#region',
    }
    # diff analyses SQL with the same relations' columns taken as guessed.
    assert Context(graph, tmp_path).guessed == graph.guessed_relations()
    # The lockfile takes a relation's columns as all it has exactly when the build did.
    pinner = Pinner(graph, tmp_path, None)
    assert [pinner.known(graph.nodes[f'table.{r}']) for r in ('main.m1', 'main.m2', 'raw.src')] == [
        True,
        False,
        False,
    ]


@pytest.mark.parametrize(
    'first',
    [
        'create table m.x as select p.dept from raw.pay p',
        'create table m.x as select p.dept from raw.pay p join raw.users u on p.payment_id = u.id',
    ],
    ids=['alone', 'joined'],
)
def test_the_graph_of_sql_files_does_not_depend_on_the_order_they_are_read(
    tmp_path: Path, first: str
) -> None:
    """A relation's columns, known only from the SQL that reads it, are not all those the first
    file to read it names: a later file that reads another is traced all the same."""
    models = 'create table crm.copy as select p.dept, p.salary from raw.pay p'

    def graph_of(files: dict[str, str]) -> tuple[Graph, dict[str, Any]]:
        root = tmp_path / str(len(list(tmp_path.iterdir())))
        root.mkdir()
        for name, sql in files.items():
            (root / name).write_text(sql)
        graph = build(load_config(root)).graph
        # The same graph but for which file each relation came from, as the files swap contents.
        text = json.dumps({k: v for k, v in graph.to_dict().items() if k != 'meta'}, sort_keys=True)
        if files['a.sql'] == models:
            text = text.replace('a.sql', '<b>').replace('b.sql', 'a.sql').replace('<b>', 'b.sql')
        return graph, {
            k: sorted(map(repr, v)) if isinstance(v, list) else v for k, v in json.loads(text).items()
        }

    graph, before = graph_of({'a.sql': first, 'b.sql': models})
    _, after = graph_of({'a.sql': models, 'b.sql': first})
    assert before == after
    assert graph.warnings == []
    assert [e.target for e in graph.out_edges('table.crm.copy#salary', 'derived_from')] == [
        'table.raw.pay#salary'
    ]


def test_an_insert_of_some_columns_leaves_the_relations_columns_guessed(tmp_path: Path) -> None:
    (tmp_path / 'a.sql').write_text('insert into main.t (id) select id from raw.src')
    (tmp_path / 'b.sql').write_text(
        'create table main.u as with x as (select * from main.t a join raw.other o on a.id = o.t_id) select region from x'
    )
    graph = build(load_config(tmp_path)).graph
    assert 'main.t' in graph.guessed_relations()
    assert 'table.main.t#region' in {e.target for e in graph.out_edges('table.main.u#region', 'derived_from')}


@pytest.mark.parametrize('order', [('a.sql', 'b.sql'), ('b.sql', 'a.sql')])
def test_a_relation_two_statements_write_has_both_conditions_and_its_columns_hold_neither(
    tmp_path: Path, order: tuple[str, str]
) -> None:
    """An unfiltered INSERT adds rows the CREATE's filter never saw: the relation has the
    conditions of both statements, and each of its columns holds only those both hold."""
    statements = {
        'a.sql': "create table main.t as select id, amount from raw.src where status <> 'returned'",
        'b.sql': 'insert into main.t select id, amount from raw.src',
    }
    first, second = order
    (tmp_path / first).write_text(statements['a.sql'] if first == 'a.sql' else statements['b.sql'])
    (tmp_path / second).write_text(statements['a.sql'] if second == 'a.sql' else statements['b.sql'])
    one = tmp_path / 'one'
    one.mkdir()
    (one / 'both.sql').write_text(';\n'.join(statements.values()))
    for root in (tmp_path, one):
        graph = build(load_config(root)).graph
        table = graph.nodes['table.main.t']
        assert table.attrs['conditions'] == ["WHERE: raw.src.status <> 'returned'"]
        for column in graph.columns_of(table.id):
            assert column.attrs['row_conditions'] == [], (root, column.name)
            held = [table.attrs.get('conditions', [])[i] for i in column.attrs.get('row_conditions', [])]
            assert not any("status <> 'returned'" in c for c in held), (root, column.name)


@pytest.mark.parametrize('order', [('a.sql', 'b.sql'), ('b.sql', 'a.sql')])
def test_a_relation_two_statements_write_says_where_either_reads_its_relations(
    tmp_path: Path, order: tuple[str, str]
) -> None:
    """Each statement reads a relation on the side of a LEFT JOIN that can find no row, before a
    LIMIT, and another through a star it cannot expand: the relation records what each statement
    reads where, whichever comes last, as either writes its rows."""
    statements = {
        'a.sql': (
            'create table main.t as select e.*, r.amount from raw.extra e '
            'left join (select * from raw.refunds limit 10) r on r.order_id = e.id'
        ),
        'b.sql': (
            'insert into main.t select f.*, c.amount from raw.further f '
            'left join (select * from raw.credits limit 5) c on c.order_id = f.id'
        ),
    }
    for name in order:
        (tmp_path / name).write_text(statements[name])
    table = build(load_config(tmp_path)).graph.nodes['table.main.t']
    assert {'raw.refunds', 'raw.credits'} <= set(table.attrs['nullable'])
    assert table.attrs['read_before']['raw.refunds'] == table.attrs['read_before']['raw.credits'] == ['LIMIT']
    assert {'raw.extra', 'raw.further'} <= set(table.attrs['star_reads'])


@pytest.mark.parametrize('order', [('a.sql', 'b.sql'), ('b.sql', 'a.sql')])
def test_a_column_says_its_value_aggregates_rows_where_any_statement_writing_it_does(
    tmp_path: Path, order: tuple[str, str]
) -> None:
    """A filter in another relation that reads an aggregate or a window chooses among values made
    from rows it never saw: the graph marks the column whose SQL makes such a value, in any of the
    statements that write it, and not a column that only passes it on."""
    statements = {
        'a.sql': 'create table main.t as select id, sum(amount) over (partition by id) as total, amount from raw.src',
        'b.sql': 'insert into main.t select id, amount, amount from raw.src',
    }
    for name, sql in zip(order, (statements[order[0]], statements[order[1]]), strict=True):
        (tmp_path / name).write_text(sql)
    (tmp_path / 'c.sql').write_text('create table main.u as select id, total, amount from main.t')
    graph = build(load_config(tmp_path)).graph
    assert graph.nodes['table.main.t#total'].attrs.get('aggregates_rows') is True
    assert 'aggregates_rows' not in graph.nodes['table.main.t#amount'].attrs
    assert 'aggregates_rows' not in graph.nodes['table.main.u#total'].attrs
    # A column both statements write is read from the one reading of raw.src in each, named as
    # canonical text names it.
    assert graph.nodes['table.main.t#amount'].attrs['row_reading'] == 'raw.src'
    assert graph.nodes['table.main.u#total'].attrs['row_reading'] == 'main.t'


def test_an_update_reanalyses_sql_when_the_columns_it_reads_change(tmp_path: Path) -> None:
    (tmp_path / 'a.sql').write_text('create table main.a as select id, amount from raw.src')
    (tmp_path / 'b.sql').write_text('create table main.b as select * from main.a')
    build(load_config(tmp_path))
    (tmp_path / 'a.sql').write_text('create table main.a as select id, amount, region from raw.src')
    graph = build(load_config(tmp_path), update=True).graph
    assert {c.name for c in graph.columns_of('table.main.b')} == {'id', 'amount', 'region'}


@pytest.mark.parametrize(
    ('dialect', 'name', 'key'),
    [
        ('duckdb', 'main."order items"', 'main.order items'),
        ('duckdb', 'main.t$x', 'main.t$x'),
        ('duckdb', 'main."order-items"', 'main.order-items'),
        ('bigquery', '`shop.order-items`', 'shop.order-items'),
        ('bigquery', '`my-project.shop.items`', 'my-project.shop.items'),
        ('spark', 'delta.`/lake/order-items`', 'delta./lake/order-items'),
    ],
    ids=['space', 'dollar', 'dash', 'bigquery-dash', 'bigquery-project', 'spark-path'],
)
def test_sql_reads_the_columns_of_a_relation_whose_name_is_not_a_word(
    tmp_path: Path, dialect: str, name: str, key: str
) -> None:
    # The columns another file's SQL gave the relation are those a star over it selects.
    (tmp_path / 'a.sql').write_text(f'create table {name} as select id, amount from raw.src')
    (tmp_path / 'b.sql').write_text(f'create table main.r as select * from {name}')
    (tmp_path / 'konstruct.toml').write_text(f'dialect = "{dialect}"\n')
    graph = build(load_config(tmp_path)).graph
    assert {c.name for c in graph.columns_of('table.main.r')} == {'id', 'amount'}
    assert [e.target for e in graph.out_edges('table.main.r#amount', 'derived_from')] == [
        f'table.{key}#amount'
    ]


def test_snowflake_sql_reads_the_columns_a_build_lists(tmp_path: Path) -> None:
    # The build lists names in lower case; Snowflake folds the SQL's unquoted names to upper case.
    (tmp_path / 'a.sql').write_text('create table main.orders as select id, amount, status from raw.src')
    (tmp_path / 'b.sql').write_text(
        "create table main.paid as with o as (select * from main.orders) select * from o where status = 'paid'"
    )
    (tmp_path / 'konstruct.toml').write_text('dialect = "snowflake"\n')
    graph = build(load_config(tmp_path)).graph
    assert {c.name for c in graph.columns_of('table.main.paid')} == {'id', 'amount', 'status'}
    assert [e.target for e in graph.out_edges('table.main.paid#amount', 'derived_from')] == [
        'table.main.orders#amount'
    ]
    assert graph.nodes['table.main.paid'].attrs['conditions'] == ["WHERE: main.orders.status = 'paid'"]


def test_sql_files_and_views_without_dbt(tmp_path: Path) -> None:
    make_warehouse(tmp_path / 'app.duckdb')
    (tmp_path / 'sql').mkdir()
    (tmp_path / 'sql' / 'daily.sql').write_text(
        "create table main.daily as select date_trunc('day', occurred_at) as day, kind, count(*) as n "
        "from raw.events where kind <> 'test' group by all"
    )
    result = build(load_config(tmp_path))
    graph = result.graph
    assert result.inputs['sql_files'] == 1 and result.inputs['warehouses'] == 1
    view = graph.node_for_relation('app.main.user_events')
    assert view is not None and view.attrs['table_type'] == 'view'
    assert [e.target for e in graph.out_edges(f'{view.id}#email', 'derived_from')] == [
        'table.app.raw.users#email'
    ]
    daily = graph.node_for_relation('app.main.daily')
    assert daily is not None and daily.path == 'sql/daily.sql' and daily.attrs.get('inferred')
    assert {e.target for e in graph.out_edges(f'{daily.id}#day', 'derived_from')} == {
        'table.app.raw.events#occurred_at'
    }
    assert ('table.app.raw.events#kind', daily.id) in {
        (e.source, e.target) for e in graph.edges if e.attrs.get('role') == 'reference'
    }


@pytest.mark.usefixtures('trust_config')
def test_konstruct_toml_configures_inputs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / 'data').mkdir()
    make_warehouse(tmp_path / 'data' / 'app.duckdb')
    (tmp_path / 'ignored.duckdb').write_bytes(b'')
    (tmp_path / 'jobs').mkdir()
    (tmp_path / 'jobs' / 'a.sql').write_text('create table main.a as select id from raw.users')
    (tmp_path / 'jobs' / 'scratch.sql').write_text('this is not sql')
    monkeypatch.setenv('APP_DB', 'data/app.duckdb')
    (tmp_path / 'konstruct.toml').write_text(
        """
dialect = "duckdb"
exclude = ["jobs/scratch.sql"]
out_dir = "out"

[sql]
paths = ["jobs/*.sql"]

[[warehouse]]
type = "duckdb"
path = "${APP_DB}"
schemas = ["raw"]
"""
    )
    config = load_config(tmp_path)
    assert config.out_dir == tmp_path / 'out'
    result = build(config)
    graph = result.graph
    assert result.outputs[0] == tmp_path / 'out' / 'graph.json'
    assert graph.node_for_relation('app.main.user_events') is None
    assert graph.node_for_relation('app.raw.users') is not None
    a = graph.node_for_relation('app.main.a')
    assert a is not None
    assert [e.target for e in graph.out_edges(f'{a.id}#id', 'derived_from')] == ['table.app.raw.users#id']
    # The explicit SQL path list still honours nothing but itself, so scratch.sql is analysed and warned about.
    assert any('jobs/scratch.sql' in w for w in graph.warnings) or result.inputs['sql_files'] == 2


def test_pyproject_tool_table_and_bad_warehouse(tmp_path: Path) -> None:
    (tmp_path / 'pyproject.toml').write_text(
        '[tool.konstruct]\n[[tool.konstruct.warehouse]]\ntype = "duckdb"\npath = "missing.duckdb"\n'
    )
    result = build(load_config(tmp_path))
    assert result.inputs['warehouses'] == 0
    assert any(w.startswith('warehouse duckdb missing.duckdb') for w in result.graph.warnings)


def test_broken_dag_file_is_a_warning(tmp_path: Path) -> None:
    (tmp_path / 'dag.py').write_text("from airflow import DAG\nwith DAG('x') as dag:\n    oops(\n")
    result = build(load_config(tmp_path))
    assert any('syntax error' in w for w in result.graph.warnings)


# A repository under review can hold any file; none of these may stop the build.
UNREADABLE_PYTHON = {
    # Folding the concatenation recurses once per term.
    'concatenation': 'sql = "select 1"' + ' + " "' * 3000 + '\n',
    # Python's own parser gives up.
    'sum': 'total = ' + ' + '.join(['1'] * 100_000) + '\n',
    # A ValueError on Python 3.11, a SyntaxError later.
    'nul': 'x = 1\x00\n',
    # Unary minus signs exhaust the parser's memory rather than its recursion limit.
    'minus': 'x = ' + '-' * 200_000 + '1\n',
}


@pytest.mark.parametrize('body', UNREADABLE_PYTHON.values(), ids=UNREADABLE_PYTHON.keys())
def test_python_that_cannot_be_read_is_a_warning(tmp_path: Path, body: str) -> None:
    (tmp_path / 'dag.py').write_text('from airflow import DAG\n' + body)
    (tmp_path / 'assets.py').write_text('from dagster import asset\n' + body)
    (tmp_path / 'job.py').write_text('from pyspark.sql import SparkSession\nspark.sql("select 1")\n' + body)
    (tmp_path / 'konstruct.toml').write_text(
        '[dagster]\npaths = ["assets.py"]\n[spark]\npaths = ["job.py"]\n'
    )
    warnings = build(load_config(tmp_path)).graph.warnings
    assert any(w.startswith('airflow: dag.py: syntax error') for w in warnings)
    assert any(w.startswith('dagster: assets.py: syntax error') for w in warnings)
    assert any(w.startswith('spark: job.py:') and 'not valid Python' in w for w in warnings)


def test_yaml_nested_too_deeply_is_reported(tmp_path: Path) -> None:
    nested = '[' * 5000 + ']' * 5000
    (tmp_path / 'definitions.yml').write_text(f'terms: {nested}\n')
    (tmp_path / 'model.ossie.yaml').write_text(f'semantic_model: {nested}\n')
    (tmp_path / 'x.sql').write_text('create table b as select a from t')
    warnings = build(load_config(tmp_path)).graph.warnings
    assert any('definitions.yml:1: not valid YAML: nested too deeply' in w for w in warnings)
    assert any('model.ossie.yaml: not valid YAML: nested too deeply' in w for w in warnings)


def test_dbt_artefacts_and_profiles_nested_too_deeply_do_not_stop_the_build(tmp_path: Path) -> None:
    (tmp_path / 'dbt_project.yml').write_text("name: shop\nprofile: shop\nversion: '1.0'\n")
    (tmp_path / 'models').mkdir()
    (tmp_path / 'models' / 'a.sql').write_text('select 1 as x')
    (tmp_path / 'target').mkdir()
    (tmp_path / 'target' / 'manifest.json').write_text('[' * 100000 + ']' * 100000)
    (tmp_path / 'profiles.yml').write_text('shop: ' + '[' * 5000 + ']' * 5000 + '\n')
    config = load_config(tmp_path)
    config.run_dbt = False
    # The manifest is reported as unreadable and the profile is skipped; the build finishes.
    result = build(config)
    assert (tmp_path / 'konstruct-out' / 'graph.json').is_file() and result.graph is not None


@pytest.mark.usefixtures('trust_config')  # dbt would run if it were on PATH
def test_dbt_project_without_artefacts_or_dbt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    shutil.copytree(
        Path(__file__).resolve().parents[1] / 'examples' / 'jaffle_shop',
        tmp_path / 'shop',
        ignore=shutil.ignore_patterns('target', '*.duckdb', 'konstruct-out', 'logs'),
    )
    monkeypatch.setenv('PATH', str(tmp_path))
    result = build(load_config(tmp_path))
    assert any('dbt is not on PATH' in w for w in result.graph.warnings)
    # Without a manifest the models are read from their files, rendered by Konstruct's sandbox,
    # so the DAG's dbt tasks resolve to them.
    assert result.inputs['airflow_dags'] == 1
    assert not any('matched no dbt nodes' in w for w in result.graph.warnings)
    assert {'customers', 'orders', 'stg_orders'} <= {
        n.name for n in result.graph.nodes.values() if n.kind == 'model'
    }


# fivetran_utils.fill_staging_columns, as the project's own macro: a NULL of its type for each
# column the relation lacks, which is every column when the warehouse gives none.
FILL_STAGING = """\
{% macro fill_staging_columns(source_columns, staging_columns) -%}
{%- set names = source_columns|map(attribute='name')|list -%}
{%- for column in staging_columns %}
    {% if column.name in names %}{{ column.name }}{% else %}{{ column.null }}{% endif %}
    as {{ column.name }}{% if not loop.last %},{% endif %}
{%- endfor %}
{%- endmacro %}
"""
FILLED_STAGING = """\
with fields as (
    select
        {{
            fill_staging_columns(
                source_columns=adapter.get_columns_in_relation(source('raw', 'accounts')),
                staging_columns=[
                    {'name': 'id', 'null': 'cast(null as varchar(255))'},
                    {'name': 'amount', 'null': 'cast(null as decimal(28, 6))'},
                    {'name': 'synced', 'null': 'cast(null as ' ~ dbt.type_timestamp() ~ ')'},
                    {'name': 'note', 'null': 'null::text'},
                    {'name': 'tags', 'null': 'cast((null) as text[])'},
                    {'name': 'deleted', 'null': 'try_cast(cast(null as int) as boolean)'},
                    {'name': 'first_name', 'null': 'cast(null as text)'},
                    {'name': 'last_name', 'null': 'null'},
                    {'name': 'middle_name', 'null': '(null)'},
                ]
            )
        }}
    from {{ source('raw', 'accounts') }}
)
select
    id,
    amount,
    cast(synced as timestamp) as synced,
    note,
    tags,
    coalesce(deleted, false) as deleted,
    trim(first_name || ' ' || last_name) as full_name,
    middle_name,
    'raw' as source_relation,
    coalesce(null, 5) as fallback,
    'x' is null as checked,
    case when true then 1 else null end as chosen,
    cast(null as int) + 1 as summed
from fields
"""


def test_no_null_a_template_wrote_for_a_column_it_could_not_find_is_a_known_expression(
    tmp_path: Path,
) -> None:
    """A template that asks the warehouse for a relation's columns gets none from the sandbox, so
    Fivetran's fill_staging_columns writes a NULL of each column's type, in whatever shape the
    type and the dialect give it: a column built from those NULLs, through casts and parentheses,
    or a coalesce, trim or concatenation of them, has no expression, as its value is unknown,
    while a constant the SQL writes keeps its own, NULL in it or not."""
    (tmp_path / 'dbt_project.yml').write_text("name: shop\nprofile: shop\nversion: '1.0'\n")
    (tmp_path / 'macros').mkdir()
    (tmp_path / 'macros' / 'fill.sql').write_text(FILL_STAGING)
    (tmp_path / 'models').mkdir()
    (tmp_path / 'models' / 'sources.yml').write_text(
        'version: 2\nsources:\n  - name: raw\n    tables: [{name: accounts}]\n'
    )
    (tmp_path / 'models' / 'stg_accounts.sql').write_text(FILLED_STAGING)
    config = load_config(tmp_path)
    config.run_dbt = False
    graph = build(config).graph
    staging = graph.nodes['model.shop.stg_accounts']
    assert staging.attrs['partial_lineage'] == 'columns_unknown'
    expressions = {
        name: graph.nodes[f'model.shop.stg_accounts#{name}'].attrs.get('expression')
        for name in (
            *('id', 'amount', 'synced', 'note', 'tags', 'deleted', 'full_name', 'middle_name'),
            *('source_relation', 'fallback', 'checked', 'chosen', 'summed'),
        )
    }
    assert expressions == dict.fromkeys(expressions, None) | {
        'source_relation': "'raw'",
        'fallback': 'COALESCE(NULL, 5)',
        'checked': "'x' IS NULL",
        'chosen': 'CASE WHEN TRUE THEN 1 ELSE NULL END',
        'summed': 'CAST(NULL AS INT) + 1',
    }


def test_a_seed_header_lists_all_its_columns_without_a_catalog(tmp_path: Path) -> None:
    """With no catalog, a seed's CSV header is every column it has, so ``select *`` over it, and
    over the models reading it, expands to known columns, and lifetime value composes down to the
    seed as it does with dbt's artefacts."""
    shutil.copytree(
        Path(__file__).resolve().parents[1] / 'examples' / 'jaffle_shop',
        tmp_path / 'shop',
        ignore=shutil.ignore_patterns('target', '*.duckdb', 'konstruct-out', 'logs'),
    )
    config = load_config(tmp_path)
    config.run_dbt = False
    graph = build(config).graph
    assert not [w for w in graph.warnings if 'SELECT * over relations with unknown columns' in w]
    assert not any(n.attrs.get('columns_guessed') for n in graph.relations() if n.kind in ('seed', 'model'))
    found = Explainer(graph).explain(graph.nodes['model.jaffle_shop.customers#customer_lifetime_value'])
    assert (found.composed, found.sources, found.complete) == (
        'SUM(raw_payments.amount / 100)',
        ['raw_payments.amount'],
        True,
    )


def small_shop(root: Path) -> Path:
    """A dbt project with no artefacts: a source, a staging model that reads it and a model over
    the staging model."""
    (root / 'dbt_project.yml').write_text("name: shop\nprofile: shop\nversion: '1.0'\n")
    (root / 'models' / 'staging').mkdir(parents=True)
    (root / 'models' / 'staging' / '__sources.yml').write_text(
        'version: 2\nsources:\n  - name: ecom\n    schema: raw\n    tables:\n      - name: raw_customers\n'
        '        columns:\n          - name: id\n          - name: name\n'
    )
    (root / 'models' / 'staging' / 'stg_customers.sql').write_text(
        "with source as (select * from {{ source('ecom', 'raw_customers') }}),\n"
        'renamed as (select id as customer_id, name as customer_name from source)\n'
        'select * from renamed\n'
    )
    (root / 'models' / 'customers.sql').write_text("select * from {{ ref('stg_customers') }}\n")
    return root


def small_shop_graph(root: Path) -> Graph:
    """The graph a build from the files of :func:`small_shop`'s project gives."""
    config = load_config(small_shop(root))
    config.run_dbt = False
    return build(config).graph


def test_a_model_read_from_its_files_depends_on_the_source_it_reads(tmp_path: Path) -> None:
    """Without a manifest, a model that reads a source of the project's YAML depends on it, as in
    dbt's manifest, so the YAML that declares the source is among the files the model follows from."""
    from konstruct.inputs import dbt
    from konstruct.inputs.dbt_commit import files_manifest

    project = dbt.read_project(small_shop(tmp_path))
    assert project is not None
    manifest = files_manifest(project, list)
    model = manifest['nodes']['model.shop.stg_customers']
    assert model['depends_on']['nodes'] == ['source.shop.ecom.raw_customers']
    assert tmp_path / 'models' / 'staging' / '__sources.yml' in dbt.files_behind(tmp_path, manifest, model)


def test_a_model_read_from_its_files_has_the_columns_of_the_source_it_reads(tmp_path: Path) -> None:
    """Without a manifest, the source a model reads feeds it, and the columns its YAML documents
    are what the model's SQL is read with: a window over every column of the source gives the model
    each of them, derived from the source's own."""
    small_shop(tmp_path)
    (tmp_path / 'models' / 'staging' / 'stg_ranked.sql').write_text(
        "select *, rank() over (partition by name order by id) as position from {{ source('ecom', 'raw_customers') }}\n"
    )
    config = load_config(tmp_path)
    config.run_dbt = False
    graph = build(config).graph
    source, model = 'source.shop.ecom.raw_customers', 'model.shop.stg_ranked'
    assert [e.source for e in graph.in_edges(model, 'feeds')] == [source]
    assert {
        c.name: sorted(e.target for e in graph.out_edges(c.id, 'derived_from'))
        for c in graph.columns_of(model)
    } == {
        'id': [f'{source}#id'],
        'name': [f'{source}#name'],
        'position': [f'{source}#id', f'{source}#name'],
    }


def test_a_macro_that_does_not_parse_is_named_with_the_models_that_call_it(tmp_path: Path) -> None:
    """A macro file is read block by block, as dbt reads it: a separator tag between two macros
    costs nothing, and a macro that does not parse costs only itself, named once with its file and
    the number of models that call it."""
    small_shop(tmp_path)
    (tmp_path / 'macros').mkdir()
    (tmp_path / 'macros' / 'names.sql').write_text(
        '{% macro label(c) %}{{ c }} as label{% endmacro %}\n{% ################ %}\n'
        '{% macro broken(c) %}{{ c + }}{% endmacro %}\n'
    )
    source = "{{ source('ecom', 'raw_customers') }}"
    (tmp_path / 'models' / 'labelled.sql').write_text(f"select {{{{ label('name') }}}} from {source}\n")
    for name in ('first', 'second'):
        (tmp_path / 'models' / f'{name}.sql').write_text(f"select id, {{{{ broken('id') }}}} from {source}\n")
    config = load_config(tmp_path)
    config.run_dbt = False
    graph = build(config).graph
    assert [c.name for c in graph.columns_of('model.shop.labelled')] == ['label']
    assert [w for w in graph.warnings if 'names.sql' in w] == [
        'dbt: shop: macros/names.sql: the macro broken does not parse; 2 models call it and are read '
        'without it'
    ]


def test_an_override_of_source_konstruct_cannot_follow_resolves_as_dbt_s_own(tmp_path: Path) -> None:
    """The usual override of ``source`` ends by calling ``builtins.source``; where it reads what
    the sandbox does not have (a method of dbt's Relation), each call resolves as dbt's own
    ``source()``, with a warning, so the model still reads the source."""
    small_shop(tmp_path)
    (tmp_path / 'macros').mkdir()
    (tmp_path / 'macros' / 'source.sql').write_text(
        "{% macro source(source_name, table_name, database='delta') %}"
        '{% set rel = builtins.source(source_name, table_name) %}'
        "{% if target.name == 'prod' %}{% do return(rel.replace_path(database=database)) %}{% endif %}"
        '{% do return(rel) %}{% endmacro %}'
    )
    config = load_config(tmp_path)
    config.run_dbt = False
    graph = build(config).graph
    source, model = 'source.shop.ecom.raw_customers', 'model.shop.stg_customers'
    assert [e.source for e in graph.in_edges(model, 'feeds')] == [source]
    assert {
        c.name: sorted(e.target for e in graph.out_edges(c.id, 'derived_from'))
        for c in graph.columns_of(model)
    } == {'customer_id': [f'{source}#id'], 'customer_name': [f'{source}#name']}
    assert (
        "dbt: shop: the project's macro source() reads what Konstruct cannot know, so 1 call of it "
        "resolves as dbt's own source()"
    ) in graph.warnings


def _overriding_shop(root: Path, macros: str) -> Graph:
    """:func:`small_shop` with the source ``s.legacy``, models ``mid`` and ``orders`` over the
    shop's source and ``b`` over ``s.legacy``, and ``macros`` as the project's macros: the graph a
    build of its files gives."""
    small_shop(root)
    (root / 'models' / 'legacy.yml').write_text(
        'version: 2\nsources:\n  - name: s\n    schema: old\n    tables:\n      - name: legacy\n'
        '        columns:\n          - name: id\n'
    )
    for name in ('mid', 'orders'):
        (root / 'models' / f'{name}.sql').write_text("select id from {{ source('ecom', 'raw_customers') }}\n")
    (root / 'models' / 'b.sql').write_text("select id from {{ source('s', 'legacy') }}\n")
    (root / 'macros').mkdir()
    (root / 'macros' / 'overrides.sql').write_text(macros)
    config = load_config(root)
    config.run_dbt = False
    return build(config).graph


def test_an_override_s_call_of_the_other_override_is_followed_with_the_template_s_call(
    tmp_path: Path,
) -> None:
    """An override of ``source`` that sends a name on to the project's ``ref``, whose override
    reads what the sandbox does not have, is not followed as a whole: the model reads the source
    it named, as dbt's own ``source()`` gives it, with one warning naming ``source()``, not the
    model ``ref('mid')`` resolves to alone."""
    graph = _overriding_shop(
        tmp_path,
        "{% macro source(a, b) %}{% if b == 'legacy' %}{{ return(ref('mid')) }}{% endif %}"
        '{{ return(builtins.source(a, b)) }}{% endmacro %}\n'
        "{% macro ref(m) %}{% if m == 'mid' %}"
        "{{ return(builtins.ref('orders').include(database=false)) }}{% endif %}"
        '{{ return(builtins.ref(m)) }}{% endmacro %}\n',
    )
    model = 'model.shop.b'
    assert [e.source for e in graph.in_edges(model, 'feeds')] == ['source.shop.s.legacy']
    assert sorted(e.target for e in graph.out_edges(f'{model}#id', 'derived_from')) == [
        'source.shop.s.legacy#id'
    ]
    assert [w for w in graph.warnings if 'resolve' in w] == [
        "dbt: shop: the project's macro source() reads what Konstruct cannot know, so 1 call of it "
        "resolves as dbt's own source()"
    ]


@pytest.mark.parametrize(
    ('macros', 'warnings'),
    [
        (
            # ref and source send each call on to the other with other arguments, without end.
            '{% macro ref(m, n=0) %}{{ return(source("s", m, n + 1)) }}{% endmacro %}\n'
            '{% macro source(a, m, n=0) %}{{ return(ref(m, n + 1)) }}{% endmacro %}\n',
            [
                "dbt: shop: the project's macro ref() calls an override of ref() or source() more than 8 "
                'deep, as one that sends each name on to another without end does, so 1 call of it '
                "resolves as dbt's own ref()",
                "dbt: shop: the project's macro source() calls an override of ref() or source() more "
                'than 8 deep, as one that sends each name on to another without end does, so 4 calls of '
                "it resolve as dbt's own source()",
            ],
        ),
        (
            # source sends each call on to itself with a list, which is not compared.
            '{% macro source(a, b, seen=none) %}{% if seen is none %}'
            '{{ return(source(a, b, [a])) }}{% endif %}{{ return(builtins.source(a, b)) }}{% endmacro %}\n',
            [
                "dbt: shop: the project's macro source() calls an override of ref() or source() with "
                'more than 8 arguments, or one that is not text of up to 1,024 bytes, a number, a '
                "boolean or none, so 4 calls of it resolve as dbt's own source()"
            ],
        ),
    ],
)
def test_a_warning_says_why_an_override_s_calls_were_not_followed(
    tmp_path: Path, macros: str, warnings: list[str]
) -> None:
    """The warning about the calls of an override that resolve as dbt's own says why: here a call
    beneath them too deep or with arguments not compared, and the model still reads its source."""
    graph = _overriding_shop(tmp_path, macros)
    assert [w for w in graph.warnings if 'resolve' in w] == warnings
    assert [e.source for e in graph.in_edges('model.shop.b', 'feeds')] == ['source.shop.s.legacy']


def _labelled_shop(root: Path, macro_paths: str) -> Path:
    """:func:`small_shop` with ``macro-paths`` as given, and models that call the macros ``label``
    and ``secret``."""
    root.mkdir(parents=True, exist_ok=True)
    small_shop(root)
    (root / 'dbt_project.yml').write_text(f'name: shop\nprofile: shop\nmacro-paths: {macro_paths}\n')
    source = "{{ source('ecom', 'raw_customers') }}"
    (root / 'models' / 'labelled.sql').write_text(f"select {{{{ label('name') }}}} from {source}\n")
    (root / 'models' / 'told.sql').write_text(f"select {{{{ secret('name') }}}} from {source}\n")
    return root


def test_macro_paths_may_lead_elsewhere_in_the_built_repository_but_never_out_of_it(tmp_path: Path) -> None:
    """A project in a folder of the repository a build reads (a clone, as a build from GitHub has)
    may read macros from another folder of it (``../../dbt_macros``), as monorepos of dbt
    projects do; a path that leads out of the repository, named or through a link, is still not
    read, and nor is a macro file that is a link out of it, which is not watched either."""
    from konstruct.inputs import dbt

    repository = tmp_path / 'repository'
    (repository / '.git').mkdir(parents=True)
    (repository / 'dbt_macros').mkdir()
    (repository / 'dbt_macros' / 'label.sql').write_text('{% macro label(c) %}{{ c }} as label{% endmacro %}')
    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / 'secret.sql').write_text('{% macro secret(c) %}{{ c }} as secret{% endmacro %}')
    (repository / 'dbt_macros' / 'linked.sql').symlink_to(outside / 'secret.sql')
    (repository / 'escape').symlink_to(outside, target_is_directory=True)
    root = _labelled_shop(
        repository / 'projects' / 'shop', "[macros, '../../dbt_macros', '../../../outside', '../../escape']"
    )
    project = dbt.read_project(root, repository)
    assert project is not None and project.macro_paths == [root / 'macros', root / '../../dbt_macros']
    config = load_config(repository)
    config.run_dbt = False
    graph = build(config).graph
    assert [c.name for c in graph.columns_of('model.shop.labelled')] == ['label']
    assert 'secret' not in {c.name for c in graph.columns_of('model.shop.told')}
    for entry in ('../../../outside', '../../escape'):
        assert (
            f'dbt: shop: macro-paths names {entry}, outside the project, so it is not read' in graph.warnings
        )
    watched = [f['path'] for f in graph.meta['watched_files']]
    assert 'dbt_macros/label.sql' in watched
    assert not [p for p in watched if 'outside' in p or 'secret' in p or 'linked' in p], watched


def test_a_link_an_untrusted_build_leaves_out_of_a_folder_is_no_changed_input(tmp_path: Path) -> None:
    """A macro file that is a link leading outside an untrusted project is neither read nor
    watched, and the graph is not out of date for it: it is a changed input only once it no
    longer leads outside."""
    from konstruct import Project
    from konstruct.engine.watch import changed_inputs

    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / 'shared.sql').write_text('{% macro secret(c) %}{{ c }} as secret{% endmacro %}')
    root = _labelled_shop(tmp_path / 'shop', '[macros]')
    (root / 'macros').mkdir(exist_ok=True)
    (root / 'macros' / 'shared.sql').symlink_to(outside / 'shared.sql')
    config = load_config(root, trusted=False)
    config.run_dbt = False
    graph = build(config).graph
    assert 'secret' not in {c.name for c in graph.columns_of('model.shop.told')}
    assert graph.meta['watched_links_outside'] == ['macros/shared.sql']
    assert 'shared.sql' not in json.dumps(graph.meta['watched_files'])
    assert Project(root).changed_inputs() == []
    (root / 'macros' / 'shared.sql').unlink()
    (root / 'macros' / 'shared.sql').write_text('{% macro secret(c) %}{{ c }}{% endmacro %}')
    assert changed_inputs(root / 'konstruct-out' / 'graph.json', graph) == ['macros/shared.sql']


def test_the_links_an_untrusted_build_records_as_left_out_are_the_first_in_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Past as many as it may note, the links left out that a build records are the first by name,
    whatever order the folder lists them in, so graph.json is the same from one build to the next."""
    import konstruct.engine.build as build_module

    monkeypatch.setattr(build_module, 'MAX_WATCHED', 2)
    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / 'x.sql').write_text('{% macro x() %}1{% endmacro %}')
    root = _labelled_shop(tmp_path / 'shop', '[macros]')
    (root / 'macros').mkdir(exist_ok=True)
    for name in ('d', 'b', 'c', 'a'):
        (root / 'macros' / f'{name}.sql').symlink_to(outside / 'x.sql')
    config = load_config(root, trusted=False)
    config.run_dbt = False
    graph = build(config).graph
    assert graph.meta['watched_links_outside'] == ['macros/a.sql', 'macros/b.sql']


@pytest.mark.parametrize('trusted', [False, True])
def test_only_a_trusted_project_reads_macro_paths_above_the_folder_built(
    tmp_path: Path, trusted: bool
) -> None:
    """A project with no repository of its own, inside a folder that is one (a home folder kept in
    git), does not read macros above the folder the build was asked to read until it is trusted:
    nothing about the files there reaches graph.json, and the build says what it left out."""
    home = tmp_path / 'home'
    (home / '.git').mkdir(parents=True)
    (home / 'private' / 'macros').mkdir(parents=True)
    (home / 'private' / 'macros' / 'secret.sql').write_text(
        '{% macro secret(c) %}{{ c }} as secret{% endmacro %}'
    )
    (home / 'private' / 'notes.txt').write_text('not for the graph\n')
    root = _labelled_shop(home / 'Downloads' / 'stranger', "[macros, '../../private/macros']")
    config = load_config(root, trusted=trusted)
    config.run_dbt = False
    graph = build(config).graph
    text = (root / 'konstruct-out' / 'graph.json').read_text()
    assert ('secret' in {c.name for c in graph.columns_of('model.shop.told')}) is trusted
    assert ('secret.sql' in text) is trusted
    assert 'notes.txt' not in text
    warning = (
        'dbt: shop: macro-paths names ../../private/macros, above the folder Konstruct builds, so it is '
        'read only once the project is trusted'
    )
    assert (warning in graph.warnings) is not trusted
    # A diff or a review renders a model with the macros the build read it with.
    from konstruct.engine.trust import trusting

    with trusting(trusted):
        renderer = Context(graph, root).renderers['model.shop.told']
    assert ('name as secret' in renderer.render("select {{ secret('name') }}")) is trusted


def test_a_build_from_github_says_it_does_not_fetch_macro_paths_above_the_project(tmp_path: Path) -> None:
    """A build from GitHub fetches the dbt project's folder alone, so a macro path above it is not
    there, and the warning says so rather than advise trust, which such a build cannot have."""
    clone = tmp_path / 'clone'
    (clone / '.git').mkdir(parents=True)
    root = _labelled_shop(clone / 'projects' / 'shop', "[macros, '../../dbt_macros']")
    config = load_config(root, trusted=False)
    config.run_dbt = False
    config.repository = {'url': 'https://github.com/o/r', 'name': 'o/r', 'project': 'projects/shop'}
    graph = build(config).graph
    assert (
        'dbt: shop: macro-paths names ../../dbt_macros, above the dbt project, which a build from GitHub '
        'does not fetch, so it is not read'
    ) in graph.warnings
    assert not [w for w in graph.warnings if 'trust' in w and 'macro' in w], graph.warnings


def test_a_macro_file_of_many_tags_that_never_end_is_read_in_linear_time(tmp_path: Path) -> None:
    """A macro file of ten megabytes of ``{% macro %}`` tags that never end costs a build no more
    than reading it, and the warning names only the first of its macros."""
    small_shop(tmp_path)
    (tmp_path / 'macros').mkdir()
    tags = ''.join(f'{{% macro m{n}(a) %}}\n' for n in range(600_000))
    assert len(tags) > 10_000_000
    (tmp_path / 'macros' / 'hostile.sql').write_text(tags)
    (tmp_path / 'models' / 'calls.sql').write_text(
        "select {{ m7('id') }}, {{ m8('id') }} from {{ ref('customers') }}\n"
    )
    config = load_config(tmp_path)
    config.run_dbt = False
    started = cpu_seconds()
    graph = build(config).graph
    assert cpu_seconds() - started < 5
    names = ', '.join(f'm{n}' for n in range(10))
    assert (
        f'dbt: shop: macros/hostile.sql: the macros {names} and 599,990 more do not parse; 1 model calls '
        'them and is read without them'
    ) in graph.warnings


def test_a_model_that_does_not_parse_is_named_by_its_file_in_words(tmp_path: Path) -> None:
    """The warning names the model's file, the line and the dialect, not the parser's classes."""
    small_shop(tmp_path)
    (tmp_path / 'models' / 'broken.sql').write_text(
        "select\n  cast( as int) as x\nfrom {{ ref('stg_customers') }}\n"
    )
    config = load_config(tmp_path)
    config.run_dbt = False
    config.dialect = 'bigquery'
    warnings = build(config).graph.warnings
    assert (
        'dbt model broken: could not parse the SQL rendered from models/broken.sql at line 2, column 15 '
        '(dialect bigquery): CAST is missing a required part'
    ) in warnings
    assert not [w for w in warnings if 'sqlglot' in w or 'Required keyword' in w]


def test_a_model_whose_lineage_fails_is_named_by_its_file_without_its_sql(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The warning names the model's file and the reason, not the query sqlglot's message quotes."""
    import sqlglot

    import konstruct.core.sql as sql_module

    def fail(*args: object) -> None:
        raise sqlglot.errors.SqlglotError(
            "Cannot find column's source with index 1 in query: SELECT 'hunter2'"
        )

    monkeypatch.setattr(sql_module, '_column_lineage', fail)
    warnings = small_shop_graph(tmp_path).warnings
    assert (
        'dbt model customers: column lineage failed in models/customers.sql: '
        "Cannot find column's source with index 1 in the query"
    ) in warnings
    assert not [w for w in warnings if 'hunter2' in w]


def test_relation_index_suffixes_and_placeholders() -> None:
    graph = Graph()
    graph.add_node(Node('a', 'table', 'orders', relation='db.sales.orders'))
    graph.add_node(Node('b', 'table', 'orders', relation='db.archive.orders'))
    graph.add_node(Node('c', 'table', 'users', relation='db.sales.users'))
    index = RelationIndex(graph)
    assert index.find('sales.orders') is graph.nodes['a']
    assert index.find('orders') is None
    assert index.find('users') is graph.nodes['c']
    assert index.find('__konstruct__.users') is graph.nodes['c']
    assert index.find('other.sales.users') is None
    assert index.find('host.db.sales.users', drop_leading=True) is graph.nodes['c']


# Services


@pytest.mark.usefixtures('trust_config')
@pytest.mark.postgres
def test_postgres_warehouse_end_to_end(tmp_path: Path) -> None:
    import psycopg

    dsn = require('KONSTRUCT_TEST_PG_DSN')
    schema = f'kp_{uuid.uuid4().hex[:8]}'
    with psycopg.connect(dsn, autocommit=True) as con:
        con.execute(f'create schema {schema}')
        con.execute(f'create table {schema}.orders (id int, amount numeric, customer_id int)')
        con.execute(f"comment on column {schema}.orders.amount is 'Order value'")
        con.execute(
            f'create view {schema}.customer_totals as select customer_id, sum(amount) as total '
            f'from {schema}.orders group by customer_id'
        )
    try:
        os.environ['KP_TEST_DSN'] = dsn
        (tmp_path / 'konstruct.toml').write_text(
            f'[[warehouse]]\ntype = "postgres"\ndsn = "${{KP_TEST_DSN}}"\nschemas = ["{schema}"]\n'
        )
        graph = build(load_config(tmp_path)).graph
        totals = next(n for n in graph.relations() if n.name == 'customer_totals')
        orders = next(n for n in graph.relations() if n.name == 'orders')
        assert graph.column(orders.id, 'amount') is not None
        assert graph.column(orders.id, 'amount').description == 'Order value'  # type: ignore[union-attr]
        assert [
            (e.target, e.attrs['transform']) for e in graph.out_edges(f'{totals.id}#total', 'derived_from')
        ] == [(f'{orders.id}#amount', 'transformed')]
        assert graph.warnings == []
    finally:
        os.environ.pop('KP_TEST_DSN', None)
        with psycopg.connect(dsn, autocommit=True) as con:
            con.execute(f'drop schema {schema} cascade')


@pytest.mark.usefixtures('trust_config')
@pytest.mark.iceberg
def test_iceberg_tables_join_sql_lineage(tmp_path: Path) -> None:
    from pyiceberg.catalog.sql import SqlCatalog
    from pyiceberg.schema import Schema
    from pyiceberg.types import DoubleType, LongType, NestedField

    catalog = SqlCatalog('lake', uri=f'sqlite:///{tmp_path}/catalog.db', warehouse=f'file://{tmp_path}')
    catalog.create_namespace('sales')
    catalog.create_table(
        'sales.orders',
        schema=Schema(
            NestedField(1, 'id', LongType(), required=True), NestedField(2, 'amount', DoubleType())
        ),
    )
    (tmp_path / 'report.sql').write_text(
        'create table lake.marts.big as select id, amount * 2 as doubled from lake.sales.orders'
    )
    (tmp_path / 'konstruct.toml').write_text(
        f"""
dialect = "trino"
[[warehouse]]
type = "iceberg"
name = "lake"
[warehouse.properties]
type = "sql"
uri = "sqlite:///{tmp_path}/catalog.db"
warehouse = "file://{tmp_path}"
"""
    )
    graph = build(load_config(tmp_path)).graph
    orders = graph.node_for_relation('lake.sales.orders')
    assert orders is not None and orders.origins == ['iceberg', 'sql']
    big = graph.node_for_relation('lake.marts.big')
    assert big is not None
    assert [
        (e.target, e.attrs['transform']) for e in graph.out_edges(f'{big.id}#doubled', 'derived_from')
    ] == [(f'{orders.id}#amount', 'transformed')]


def test_struct_fields_from_duckdb_trace_and_verify(tmp_path: Path) -> None:
    from konstruct import Project

    con = duckdb.connect(str(tmp_path / 'shop.duckdb'))
    con.execute('create schema raw')
    con.execute(
        'create table raw.orders as select i as id, '
        "{'country': ['UK','FR','DE'][1 + i % 3], 'address': {'city': 'c' || i, 'postcode': 'p' || i}} as customer "
        'from range(1, 50) t(i)'
    )
    con.close()
    (tmp_path / 'eu.sql').write_text(
        'create table main.eu as select id, o.customer.country as country, upper(o.customer.address.city) as city '
        "from raw.orders o where o.customer['country'] <> 'DE'"
    )
    project = Project(tmp_path)
    project.build()
    orders = project.describe('raw.orders')
    assert [c.name for c in orders.columns] == [
        'id',
        'customer',
        'customer.country',
        'customer.address',
        'customer.address.city',
        'customer.address.postcode',
    ]
    trace = project.trace('eu.city')
    assert [(c.label, c.transform) for c in trace.columns] == [
        ('orders.customer.address.city', 'transformed')
    ]
    impact = project.impact('orders.customer.country')
    assert 'eu.country' in {c.label for c in impact.columns}
    assert 'eu' in {r.label for r in impact.joins_and_filters}
    result = project.verify(warehouse=tmp_path / 'shop.duckdb')
    assert result.totals()['unexplained'] == 0
    assert result.totals()['confirmed'] == result.totals()['claimed'] == 3


def test_lists_of_structs_and_maps_from_duckdb(tmp_path: Path) -> None:
    from konstruct import Project

    con = duckdb.connect(str(tmp_path / 'shop.duckdb'))
    con.execute('create schema raw')
    con.execute(
        'create table raw.orders as select i as id, '
        "[{'sku': 'a' || i, 'qty': i % 4 + 1}, {'sku': 'b' || i, 'qty': 2}] as items, "
        "map(['colour'], ['red' || (i % 3)]) as attrs from range(1, 40) t(i)"
    )
    con.close()
    (tmp_path / 'lines.sql').write_text(
        'create table main.lines as select o.id, o.items[1].sku as first_sku, o.items[1].qty * 10 as first_qty, '
        "o.attrs['colour'] as colour from raw.orders o"
    )
    project = Project(tmp_path)
    project.build()
    names = [c.name for c in project.describe('raw.orders').columns]
    assert names == ['id', 'items', 'items.sku', 'items.qty', 'attrs']
    assert [(c.label, c.transform) for c in project.trace('lines.first_sku').columns] == [
        ('orders.items.sku', 'direct')
    ]
    assert [(c.label, c.transform) for c in project.trace('lines.first_qty').columns] == [
        ('orders.items.qty', 'transformed')
    ]
    # attrs is a map: its keys are read at run time, so lineage stops at the map column.
    assert [c.label for c in project.trace('lines.colour').columns] == ['orders.attrs']
    result = project.verify(warehouse=tmp_path / 'shop.duckdb')
    totals = result.totals()
    assert totals['unexplained'] == 0
    assert totals['confirmed'] == totals['claimed'] == 4


def test_repositories_must_be_a_list_of_paths(tmp_path: Path) -> None:
    (tmp_path / 'konstruct.toml').write_text('[repositories]\npaths = ["../other"]\n')
    with pytest.raises(ConfigError, match='repositories is a list of paths'):
        load_config(tmp_path)


@pytest.mark.parametrize(
    ('written', 'read'), [('target = "ci"', 'ci'), ('target = " prod "', 'prod'), ('', None)]
)
def test_dbt_target_names_the_target_models_are_read_for(
    tmp_path: Path, written: str, read: str | None
) -> None:
    (tmp_path / 'konstruct.toml').write_text(f'[dbt]\n{written}\n')
    assert load_config(tmp_path).dbt_target == read


@pytest.mark.parametrize('written', ['target = ""', 'target = 3', 'target = ["prod"]'])
def test_dbt_target_must_name_a_target(tmp_path: Path, written: str) -> None:
    (tmp_path / 'konstruct.toml').write_text(f'[dbt]\n{written}\n')
    with pytest.raises(ConfigError, match=r'\[dbt\] target is the name of a dbt target'):
        load_config(tmp_path)


def test_dbt_vars_are_read_from_konstruct_toml_and_the_options_go_over_them(tmp_path: Path) -> None:
    (tmp_path / 'konstruct.toml').write_text(
        '[dbt]\nvars = { claims_enabled = true, start = 2024-01-01, regions = ["eu"] }\n'
    )
    config = load_config(tmp_path)
    assert config.dbt_vars == {'claims_enabled': True, 'start': '2024-01-01', 'regions': ['eu']}
    config.override(vars={'claims_enabled': False})
    assert config.dbt_vars == {'claims_enabled': False, 'start': '2024-01-01', 'regions': ['eu']}
    assert config.options['vars'] == {'claims_enabled': False}
    (tmp_path / 'konstruct.toml').write_text('[dbt]\nrun = false\n')
    assert load_config(tmp_path).dbt_vars == {}


@pytest.mark.parametrize(
    'written', ['vars = 3', 'vars = ["claims_enabled"]', 'vars = "claims_enabled: true"']
)
def test_dbt_vars_must_be_a_table(tmp_path: Path, written: str) -> None:
    (tmp_path / 'konstruct.toml').write_text(f'[dbt]\n{written}\n')
    with pytest.raises(ConfigError, match=r'\[dbt\] vars is a mapping of names to values'):
        load_config(tmp_path)


@pytest.mark.parametrize(
    ('text', 'read'),
    [
        ('{"claims_enabled": true, "rate": 2}', {'claims_enabled': True, 'rate': 2}),
        ('{claims_enabled: true, regions: [eu, us]}', {'claims_enabled': True, 'regions': ['eu', 'us']}),
        ('start: 2024-01-01\nend: null', {'start': '2024-01-01', 'end': None}),
        ('', {}),
    ],
)
def test_vars_are_yaml_or_json_as_dbt_takes_them(text: str, read: dict[str, Any]) -> None:
    from konstruct.engine.config import parse_vars

    assert parse_vars(text) == read


_ALIASES = 'a: &a [x, x, x, x, x, x, x, x, x, x]\n' + ''.join(
    f'{n}: &{n} [{", ".join([f"*{p}"] * 10)}]\n' for p, n in zip('abcd', 'bcde', strict=True)
)


@pytest.mark.parametrize(
    ('text', 'error'),
    [
        ('{claims_enabled: [', r'^the value is not YAML or JSON: .+ \(line 1, column \d+\)$'),
        ('[claims_enabled]', 'the value is a mapping of names to values'),
        ('claims_enabled', 'the value is a mapping of names to values'),
        ('{1: true}', 'a var is named by text, not 1'),
        ('a: ' + '[' * 40 + ']' * 40, 'nests deeper than 32 levels'),
        ('a: ' + 'x' * 70_000, 'it may be at most 65536'),
        (_ALIASES, 'holds more than 10000 values'),
    ],
)
def test_vars_that_are_not_a_mapping_or_too_large_are_refused(text: str, error: str) -> None:
    from konstruct.engine.config import parse_vars

    with pytest.raises(ConfigError, match=error):
        parse_vars(text)


@pytest.mark.parametrize(
    ('text', 'error'),
    [
        ('a: 9223372036854775808', r'the value: a holds 9223372036854775808, outside'),
        ('a: [1, -9223372036854775809]', r'the value: a holds -9223372036854775809, outside'),
        ('a: {b: .nan}', r'the value: a holds nan, which JSON cannot hold'),
        ('a: .inf', r'the value: a holds inf, which JSON cannot hold'),
        ('a: -1.0e+400', r'the value: a holds -inf, which JSON cannot hold'),
        # Within 64 KiB as text, but larger once its aliases are written out.
        ('a: &a ' + 'x' * 20_000 + '\nb: [*a, *a, *a, *a]', r'the value is more than 65536 bytes as JSON'),
        # 60 KB that its aliases would make 200 MB: refused as it is read, before it is written.
        ('a: &a ' + 'x' * 40_000 + '\nb: [' + ', '.join(['*a'] * 5_000) + ']', r'is more than 65536 bytes'),
        # Numbers, not text, that take it past the bound once written out.
        (
            'a: &a [' + ', '.join(['123456789'] * 1_000) + ']\nb: [' + ', '.join(['*a'] * 7) + ']',
            r'the value is \d+ bytes as JSON; it may be at most 65536',
        ),
    ],
)
def test_vars_json_cannot_hold_are_refused(text: str, error: str) -> None:
    """graph.json records the vars as JSON, which holds no number beyond 64 bits and no NaN or
    infinity, so such a value is refused where it is given rather than failing the build."""
    from konstruct.engine.config import parse_vars

    with pytest.raises(ConfigError, match=error):
        parse_vars(text)
    assert parse_vars('a: [9223372036854775807, -9223372036854775808, 1.5e+300]') == {
        'a': [2**63 - 1, -(2**63), 1.5e300]
    }


@pytest.mark.parametrize(
    ('written', 'error'),
    [
        ('vars = { big = 9223372036854775808 }', r'\[dbt\] vars: big holds 9223372036854775808, outside'),
        ('vars = { rate = nan }', r'\[dbt\] vars: rate holds nan, which JSON cannot hold'),
        ('vars = { rate = { top = -inf } }', r'\[dbt\] vars: rate holds -inf, which JSON cannot hold'),
        (
            f'vars = {{ text = "{"x" * 70_000}" }}',
            r'\[dbt\] vars is more than 65536 bytes as JSON',
        ),
    ],
)
def test_a_repositorys_vars_json_cannot_hold_are_refused(tmp_path: Path, written: str, error: str) -> None:
    """A repository's konstruct.toml, which `konstruct build OWNER/REPO` reads untrusted, is held
    to the same bounds as --vars: an error that names the setting, not a failed write of graph.json."""
    (tmp_path / 'konstruct.toml').write_text(f'[dbt]\n{written}\n')
    with pytest.raises(ConfigError, match=error):
        load_config(tmp_path, trusted=False)


def _gated_project(root: Path) -> None:
    """A dbt project without a manifest whose ``claims`` model a var enables, reading the column
    another var names."""
    (root / 'models').mkdir(parents=True)
    (root / 'dbt_project.yml').write_text('name: shop\nprofile: shop\n')
    (root / 'models' / 'orders.sql').write_text('select 1 as id, 2 as amount, 3 as tax')
    (root / 'models' / 'claims.sql').write_text(
        "{{ config(enabled=var('claims_enabled', false)) }}\n"
        "select id, {{ var('measure', 'amount') }} as total from {{ ref('orders') }}"
    )


def test_vars_given_to_the_build_enable_a_model_and_change_its_lineage(tmp_path: Path) -> None:
    from konstruct import Project

    _gated_project(tmp_path)
    project = Project(tmp_path)
    graph = project.build(run_dbt=False, warehouses=False, update=True).graph
    assert 'model.shop.orders' in graph.nodes and 'model.shop.claims' not in graph.nodes
    assert 'dbt_vars' not in graph.meta
    for measure in ('amount', 'tax'):
        # Built with the cache of the last build: a var that changes the SQL is analysed afresh.
        given = {'claims_enabled': True, 'measure': measure}
        graph = project.build(run_dbt=False, warehouses=False, update=True, vars=given).graph
        column = graph.column('model.shop.claims', 'total')
        assert column is not None
        assert [e.target for e in graph.out_edges(column.id, 'derived_from')] == [
            f'model.shop.orders#{measure}'
        ]
        assert graph.meta['dbt_vars'] == given
    # konstruct.toml's vars, and those given over them.
    (tmp_path / 'konstruct.toml').write_text('[dbt]\nvars = { claims_enabled = true }\n')
    assert 'model.shop.claims' in Project(tmp_path).build(run_dbt=False, warehouses=False).graph.nodes
    graph = Project(tmp_path).build(run_dbt=False, warehouses=False, vars={'claims_enabled': False}).graph
    assert 'model.shop.claims' not in graph.nodes


def test_the_vars_reach_every_repository_alike_at_the_head_and_the_base(tmp_path: Path) -> None:
    """dbt's vars are those of one invocation, so the vars a build reads its own dbt projects with
    (``[dbt] vars`` with ``--vars`` over them) reach the dbt projects of every repository it lists,
    over that repository's own, and a base built from a commit reads them alike."""
    import subprocess

    from konstruct import Project
    from konstruct.analysis.sensitivity import base_graph
    from konstruct.inputs.dbt import built_vars

    root = tmp_path / 'repo'
    _gated_project(root / 'inner')
    (root / 'inner' / 'dbt_project.yml').write_text('name: inner\nprofile: inner\n')
    # The project's own dbt project is another, so the inner one is read as a repository it lists.
    (root / 'shop' / 'models').mkdir(parents=True)
    (root / 'shop' / 'dbt_project.yml').write_text('name: shop\n')
    (root / 'shop' / 'models' / 'kept.sql').write_text('select 1 as id')
    (root / 'konstruct.toml').write_text(
        'repositories = ["inner"]\n[dbt]\nprojects = ["shop"]\nvars = { claims_enabled = true }\n'
    )
    (root / '.gitignore').write_text('konstruct-out/\n')
    identity = ['-c', 'user.name=t', '-c', 'user.email=t@example.com', '-c', 'commit.gpgsign=false']
    for args in (['init', '-q', '-b', 'main'], ['add', '-A'], ['commit', '-qm', 'base']):
        subprocess.run(['git', '-C', str(root), *identity, *args], check=True, capture_output=True)
    for given in ({}, {'measure': 'tax'}):
        head = Project(root).build(run_dbt=False, warehouses=False, vars=given).graph
        assert head.meta.get('dbt_vars', {}) == given
        base = base_graph(root, 'HEAD', vars=built_vars(head))
        assert base is not None
        for graph in (head, base):
            column = graph.column('model.inner.claims', 'total')
            assert column is not None, given
            assert [e.target for e in graph.out_edges(column.id, 'derived_from')] == [
                f'model.inner.orders#{given.get("measure", "amount")}'
            ]


def test_a_base_reads_its_own_dbt_vars_under_the_vars_given(tmp_path: Path) -> None:
    """graph.json records only the vars the build was given (--vars), not the working tree's
    [dbt] vars, so a base built from a commit reads that commit's own [dbt] vars with the vars
    given over them, as the build read the working tree's."""
    import subprocess

    from konstruct import Project
    from konstruct.analysis.sensitivity import base_graph
    from konstruct.inputs.dbt import built_vars

    root = tmp_path / 'repo'
    _gated_project(root)
    (root / '.gitignore').write_text('konstruct-out/\n')
    toml = root / 'konstruct.toml'
    toml.write_text('[dbt]\nvars = { measure = "tax" }\n')
    identity = ['-c', 'user.name=t', '-c', 'user.email=t@example.com', '-c', 'commit.gpgsign=false']
    for args in (['init', '-q', '-b', 'main'], ['add', '-A'], ['commit', '-qm', 'base']):
        subprocess.run(['git', '-C', str(root), *identity, *args], check=True, capture_output=True)
    toml.write_text('[dbt]\nvars = { measure = "amount" }\n')

    def total(graph: Any) -> list[str]:
        column = graph.column('model.shop.claims', 'total')
        assert column is not None
        return [e.target for e in graph.out_edges(column.id, 'derived_from')]

    head = Project(root).build(run_dbt=False, warehouses=False, vars={'claims_enabled': True}).graph
    assert head.meta['dbt_vars'] == {'claims_enabled': True}
    assert total(head) == ['model.shop.orders#amount']
    base = base_graph(root, 'HEAD', vars=built_vars(head))
    assert base is not None
    assert total(base) == ['model.shop.orders#tax']
    # The vars given go over the base's own, as over the working tree's.
    head = (
        Project(root)
        .build(run_dbt=False, warehouses=False, vars={'claims_enabled': True, 'measure': 'id'})
        .graph
    )
    base = base_graph(root, 'HEAD', vars=built_vars(head))
    assert base is not None and total(head) == total(base) == ['model.shop.orders#id']


def _vars_dbt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A `dbt` on PATH that writes a manifest of the ``orders`` model, and of ``claims`` when its
    ``--vars`` enable it, as dbt leaves a disabled model out, and records each run's arguments."""
    import stat
    import sys

    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    log = tmp_path / 'dbt-runs'
    fake = bin_dir / 'dbt'
    fake.write_text(
        f'#!{sys.executable}\n'
        'import json, pathlib, sys, uuid\n'
        'args = sys.argv[1:]\n'
        f'with open({str(log)!r}, "a") as f:\n'
        '    f.write(json.dumps(args) + "\\n")\n'
        'given = json.loads(args[args.index("--vars") + 1]) if "--vars" in args else {}\n'
        'names = ["orders"] + (["claims"] if given.get("claims_enabled") else [])\n'
        'nodes = {f"model.shop.{n}": {"unique_id": f"model.shop.{n}", "resource_type": "model",\n'
        '    "name": n, "alias": n, "package_name": "shop", "database": "db", "schema": "main",\n'
        '    "relation_name": f\'"db"."main"."{n}"\', "original_file_path": f"models/{n}.sql",\n'
        '    "fqn": ["shop", n], "raw_code": "select 1 as id", "compiled_code": "select 1 as id",\n'
        '    "language": "sql", "depends_on": {"nodes": [], "macros": []}, "config": {},\n'
        '    "columns": {}} for n in names}\n'
        'pathlib.Path("target").mkdir(exist_ok=True)\n'
        'pathlib.Path("target/manifest.json").write_text(json.dumps(\n'
        '    {"metadata": {"invocation_id": str(uuid.uuid4()), "adapter_type": "duckdb",\n'
        '        "project_name": "shop"}, "nodes": nodes}))\n'
    )
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv('PATH', f'{bin_dir}{os.pathsep}{os.environ["PATH"]}')
    monkeypatch.setenv('KONSTRUCT_TRUST_CONFIG', '1')
    # The vars dbt was run with are recorded in the user's cache, which CI does not keep.
    for variable in ('CI', 'GITHUB_ACTIONS'):
        monkeypatch.delenv(variable, raising=False)
    return log


def test_a_manifest_made_with_other_vars_is_made_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """dbt decides which models a var enables when it writes the manifest, so a manifest made with
    other vars than the build's is stale: dbt runs again with the build's, and a later build
    without vars no longer keeps the model the earlier vars enabled."""
    from konstruct import Project

    log = _vars_dbt(tmp_path, monkeypatch)
    root = tmp_path / 'repo'
    _gated_project(root)
    project = Project(root)

    def runs() -> list[list[str]]:
        return [json.loads(line) for line in log.read_text().splitlines()] if log.is_file() else []

    graph = project.build(warehouses=False, vars={'claims_enabled': True}).graph
    assert 'model.shop.claims' in graph.nodes
    assert runs()[-1][-2:] == ['--vars', '{"claims_enabled":true}']
    graph = project.build(warehouses=False, vars={'claims_enabled': True}).graph
    assert len(runs()) == 1 and 'model.shop.claims' in graph.nodes
    graph = project.build(warehouses=False).graph
    assert len(runs()) == 2 and '--vars' not in runs()[-1]
    assert 'model.shop.claims' not in graph.nodes
    project.build(warehouses=False)
    assert len(runs()) == 2
    # A record of other vars than those a manifest dbt wrote since was made with does not apply.
    log.unlink()
    project.build(warehouses=False, vars={'claims_enabled': True})
    assert len(runs()) == 1
    manifest = root / 'target' / 'manifest.json'
    manifest.write_text(manifest.read_text().replace('"invocation_id": "', '"invocation_id": "0'))
    project.build(warehouses=False)
    assert len(runs()) == 1


def _dbt_runs(log: Path) -> list[list[str]]:
    return [json.loads(line) for line in log.read_text().splitlines()] if log.is_file() else []


def test_the_vars_a_manifest_was_made_with_follow_it_into_any_output_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The record of the vars dbt was run with is the manifest's, not an output directory's: a
    build into another directory, without the vars, finds the manifest made with them and runs
    dbt again, so the model they enabled is gone."""
    from konstruct.interfaces.cli import main

    log = _vars_dbt(tmp_path, monkeypatch)
    root = tmp_path / 'repo'
    _gated_project(root)
    assert main(['build', str(root), '-q', '--no-warehouse', '--vars', '{claims_enabled: true}']) == 0
    assert len(_dbt_runs(log)) == 1
    graph = json.loads((root / 'konstruct-out' / 'graph.json').read_text())
    assert 'model.shop.claims' in {n['id'] for n in graph['nodes']}
    other = tmp_path / 'o3'
    assert main(['build', str(root), '-q', '--no-warehouse', '--out', str(other)]) == 0
    assert len(_dbt_runs(log)) == 2 and '--vars' not in _dbt_runs(log)[-1]
    graph = json.loads((other / 'graph.json').read_text())
    assert 'model.shop.claims' not in {n['id'] for n in graph['nodes']}
    assert 'dbt_vars' not in graph['meta']
    assert not (root / 'konstruct-out' / 'dbt_vars.json').exists()


def test_the_vars_are_recorded_as_soon_as_dbt_writes_the_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A build that stops after dbt ran, before it finishes, has already recorded the vars dbt
    wrote the manifest with, so the next build without them runs dbt again."""
    from konstruct import Project
    from konstruct.inputs import dbt

    log = _vars_dbt(tmp_path, monkeypatch)
    root = tmp_path / 'repo'
    _gated_project(root)

    def stop(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError('stopped')

    with monkeypatch.context() as patched:
        patched.setattr(dbt, 'load', stop)
        with pytest.raises(RuntimeError, match='stopped'):
            Project(root).build(warehouses=False, vars={'claims_enabled': True})
    assert len(_dbt_runs(log)) == 1
    graph = Project(root).build(warehouses=False).graph
    assert len(_dbt_runs(log)) == 2 and 'model.shop.claims' not in graph.nodes


def test_a_listed_repository_built_on_its_own_runs_dbt_again_without_the_vars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The vars a build gives the dbt projects of a repository it lists are recorded with their
    manifests, so building that repository on its own, without them, runs dbt again."""
    from konstruct import Project

    log = _vars_dbt(tmp_path, monkeypatch)
    root = tmp_path / 'repo'
    _gated_project(root / 'inner')
    (root / 'konstruct.toml').write_text('repositories = ["inner"]\n')
    graph = Project(root).build(warehouses=False, vars={'claims_enabled': True}).graph
    assert len(_dbt_runs(log)) == 1 and 'model.shop.claims' in graph.nodes
    graph = Project(root / 'inner').build(warehouses=False).graph
    assert len(_dbt_runs(log)) == 2 and 'model.shop.claims' not in graph.nodes
    graph = Project(root / 'inner').build(warehouses=False).graph
    assert len(_dbt_runs(log)) == 2


def test_a_crafted_vars_file_in_the_output_directory_is_not_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Earlier builds kept the vars in konstruct-out/dbt_vars.json, which a repository can commit;
    the file is no longer read or written, so one nested past what JSON can write breaks nothing."""
    from konstruct import Project

    log = _vars_dbt(tmp_path, monkeypatch)
    root = tmp_path / 'repo'
    _gated_project(root)
    crafted = '{"version": 1, "projects": {"other": {"manifest": [0, 0], "vars": {"a": %s}}}}' % (
        '[' * 600 + ']' * 600
    )
    (root / 'konstruct-out').mkdir()
    (root / 'konstruct-out' / 'dbt_vars.json').write_text(crafted)
    graph = Project(root).build(warehouses=False, vars={'claims_enabled': True}).graph
    assert len(_dbt_runs(log)) == 1 and 'model.shop.claims' in graph.nodes
    assert (root / 'konstruct-out' / 'dbt_vars.json').read_text() == crafted


def test_a_manifest_made_with_other_vars_is_a_warning_when_dbt_cannot_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without running dbt the manifest is read as it is, so the models it enables follow the vars
    dbt was run with, not the build's, and the build says so."""
    from konstruct import Project

    _vars_dbt(tmp_path, monkeypatch)
    root = tmp_path / 'repo'
    _gated_project(root)
    project = Project(root)
    project.build(warehouses=False)
    graph = project.build(run_dbt=False, warehouses=False, vars={'claims_enabled': True}).graph
    assert 'model.shop.claims' not in graph.nodes
    [warning] = [w for w in graph.warnings if 'vars' in w]
    assert warning == (
        'dbt: shop: target/manifest.json was not made with the vars this build is given '
        '([dbt] vars and --vars), and running dbt is disabled; the models it enables, and their '
        'compiled SQL, follow the vars dbt was run with: run dbt with the same vars, or let Konstruct run it'
    )
    [source] = [s for s in graph.meta['sources'] if s['input'] == 'dbt']
    assert source['note'] == 'manifest was made with other vars; running dbt is disabled'
    graph = project.build(run_dbt=False, warehouses=False).graph
    assert not any('vars' in w for w in graph.warnings)
    from konstruct.interfaces.status import inspect

    assert inspect(root).dbt_projects[0]['artefacts'].startswith('artefacts up to date')
    (root / 'konstruct.toml').write_text('[dbt]\nvars = { claims_enabled = true }\n')
    assert inspect(root).dbt_projects[0]['artefacts'] == (
        'target/manifest.json was made with other vars than [dbt] vars'
    )


def test_a_manifest_that_links_to_itself_is_read_as_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A repository may commit ``target/manifest.json`` as a link to itself, which cannot be
    resolved: the build reads the models from their files, as for a manifest that is not there,
    and neither the record of its vars nor the check that it is inside the project fails."""
    from konstruct import Project
    from konstruct.interfaces.status import inspect

    for variable in ('CI', 'GITHUB_ACTIONS'):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv('XDG_CACHE_HOME', str(tmp_path / 'cache'))
    root = tmp_path / 'repo'
    (root / 'models').mkdir(parents=True)
    (root / 'dbt_project.yml').write_text("name: shop\nprofile: shop\nmodel-paths: ['models']\n")
    (root / 'models' / 'orders.sql').write_text('select 1 as id\n')
    (root / 'target').mkdir()
    (root / 'target' / 'manifest.json').symlink_to('manifest.json')
    for _ in range(2):  # and again, with the first build's graph.json beside it
        graph = Project(root).build(warehouses=False).graph
        assert 'model.shop.orders' in graph.nodes
        assert any(w.startswith('dbt: shop: target/manifest.json is missing') for w in graph.warnings)
    assert inspect(root).dbt_projects[0]['artefacts'] == 'no target/manifest.json yet'


def test_an_input_changed_while_the_build_runs_is_reported_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """graph.json is written after the build has read its inputs, so a file changed in between
    (an editor saving it, or one caught half-written) must still count as changed afterwards."""
    from konstruct import Project
    from konstruct.engine import build as module

    (tmp_path / 'jobs').mkdir()
    sql = tmp_path / 'jobs' / 'users.sql'
    sql.write_text('create table main.people as select id from raw.users\n')
    project = Project(tmp_path)
    project.build()
    assert project.changed_inputs() == []

    read = module.Builder.load_usage

    def change_after_reading(builder: module.Builder) -> None:
        # Every input has been read by now; the edit lands before graph.json is written.
        sql.write_text('create table main.people as select id, name from raw.users\n')
        read(builder)

    monkeypatch.setattr(module.Builder, 'load_usage', change_after_reading)
    result = project.build(update=True)
    assert 'table.main.people#name' not in result.graph.nodes  # the build read the old file
    assert project.changed_inputs() == ['jobs/users.sql']
    monkeypatch.undo()
    # The next build reads the new file, and nothing is left changed.
    assert 'table.main.people#name' in project.build(update=True).graph.nodes
    assert project.changed_inputs() == []


def test_what_counts_as_a_changed_input(tmp_path: Path) -> None:
    from konstruct import Project
    from konstruct.engine.watch import changed_inputs

    (tmp_path / 'jobs').mkdir()
    sql = tmp_path / 'jobs' / 'users.sql'
    sql.write_text('create table main.people as select id from raw.users\n')
    project = Project(tmp_path)
    graph = project.build().graph
    graph.meta['watched'].append('jobs')  # a directory the build read, as dbt's model paths are
    assert changed_inputs(project.graph_path, graph) == []
    # A new file in it, and a file truncated as write_text truncates before it writes, however
    # soon after the build.
    (tmp_path / 'jobs' / 'orders.sql').write_text('select 1\n')
    sql.write_text('')
    assert changed_inputs(project.graph_path, graph) == ['jobs/orders.sql', 'jobs/users.sql']
    # A graph from before builds recorded what they found: files newer than graph.json.
    del graph.meta['watched_files']
    os.utime(project.graph_path, ns=(0, 0))
    assert changed_inputs(project.graph_path, graph) == ['jobs/orders.sql', 'jobs/users.sql']
    os.utime(project.graph_path, ns=(2**62, 2**62))
    assert changed_inputs(project.graph_path, graph) == []


def _jobs_project(root: Path) -> Path:
    (root / 'jobs').mkdir(parents=True)
    (root / 'jobs' / 'x.sql').write_text('create table main.x as select id from raw.users\n')
    return root / 'jobs' / 'x.sql'


@pytest.mark.parametrize('change', ['delete', 'rename', 'same size, time put back', 'atomic save', 'chmod'])
def test_every_change_to_a_file_read_counts(change: str, tmp_path: Path) -> None:
    """The rule the viewer's SQL uses (konstruct._core.file_identity): size, both times, device
    and inode, and a file that is gone."""
    from konstruct import Project

    x = _jobs_project(tmp_path)
    project = Project(tmp_path)
    project.build()
    assert project.changed_inputs() == []
    before = x.stat()
    same_size = 'create table main.x as select ix from raw.users\n'
    if change == 'delete':
        x.unlink()
    elif change == 'rename':
        x.rename(x.with_name('y.sql'))
    elif change == 'same size, time put back':
        x.write_text(same_size)
        os.utime(x, ns=(before.st_atime_ns, before.st_mtime_ns))
    elif change == 'atomic save':
        temporary = x.with_name('.x.sql.tmp')
        temporary.write_text(same_size)
        os.utime(temporary, ns=(before.st_atime_ns, before.st_mtime_ns))
        temporary.replace(x)
    else:
        x.chmod(0o600)
    # A renamed file is gone under its old name, and new beside it under the other.
    assert project.changed_inputs() == ['jobs/x.sql', *(['jobs/y.sql'] if change == 'rename' else [])]


def test_only_regular_files_are_recorded(tmp_path: Path) -> None:
    from konstruct import Project

    _jobs_project(tmp_path)
    os.mkfifo(tmp_path / 'jobs' / 'pipe')
    project = Project(tmp_path)
    graph = project.build().graph
    graph.meta['watched'].append('jobs')
    project.build()
    assert [f['path'] for f in Project(tmp_path).graph.meta['watched_files']] == ['jobs/x.sql']
    assert set(Project(tmp_path).graph.meta['watched_files'][0]) == {
        'path',
        'size',
        'mtime_ns',
        'ctime_ns',
        'device',
        'inode',
    }


def test_configuration_and_dbt_project_read_before_the_build_count_from_their_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """konstruct.toml is read by load_config and dbt_project.yml when the project is found, both
    before the build could watch them: an edit after those reads still counts."""
    from konstruct import Project
    from konstruct.engine import build as module

    (tmp_path / 'dbt_project.yml').write_text('name: p\nprofile: p\n')
    (tmp_path / 'models').mkdir()
    (tmp_path / 'models' / 'a.sql').write_text('select 1 as a\n')
    (tmp_path / 'konstruct.toml').write_text('[build]\n')
    project = Project(tmp_path)
    project.build(run_dbt=False, warehouses=False)
    assert project.changed_inputs() == []
    from konstruct.engine.config import dbt_projects as found

    def edit_after_reading(config: Any) -> Any:
        projects = found(config)
        (tmp_path / 'konstruct.toml').write_text('[build]\n# edited after it was read\n')
        (tmp_path / 'dbt_project.yml').write_text('name: p\nprofile: p\nmodel-paths: ["src"]\n')
        return projects

    monkeypatch.setattr(module, 'dbt_projects', edit_after_reading)
    project.build(run_dbt=False, warehouses=False, update=True)
    assert project.changed_inputs() == ['dbt_project.yml', 'konstruct.toml']


def test_installed_packages_macros_and_the_repositorys_profiles_are_inputs(tmp_path: Path) -> None:
    from konstruct import Project

    (tmp_path / 'dbt_project.yml').write_text('name: p\nprofile: p\n')
    (tmp_path / 'models').mkdir()
    (tmp_path / 'models' / 'a.sql').write_text('select 1 as a\n')
    (tmp_path / 'profiles.yml').write_text('p:\n  target: dev\n  outputs:\n    dev:\n      type: duckdb\n')
    macros = tmp_path / 'dbt_packages' / 'pkg' / 'macros'
    macros.mkdir(parents=True)
    (macros / 'm.sql').write_text('{% macro m() %}1{% endmacro %}\n')
    project = Project(tmp_path)
    project.build(run_dbt=False, warehouses=False)
    assert project.changed_inputs() == []
    (macros / 'm.sql').write_text('{% macro m() %}2{% endmacro %}\n')
    (macros / 'n.sql').write_text('{% macro n() %}3{% endmacro %}\n')
    (tmp_path / 'profiles.yml').write_text('p:\n  target: prod\n')
    assert project.changed_inputs() == [
        'dbt_packages/pkg/macros/m.sql',
        'dbt_packages/pkg/macros/n.sql',
        'profiles.yml',
    ]


def test_inputs_of_every_repository_are_recorded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from konstruct import Project

    monkeypatch.setenv('KONSTRUCT_TRUST_CONFIG', '1')
    main, other = tmp_path / 'main', tmp_path / 'other'
    _jobs_project(main)
    (other / 'jobs').mkdir(parents=True)
    (other / 'jobs' / 'b.sql').write_text('create table main.b as select id from main.x\n')
    (other / 'dbt_project.yml').write_text('name: o\nprofile: o\n')
    (other / 'models').mkdir()
    (other / 'models' / 'm.sql').write_text('select 1 as m\n')
    (main / 'konstruct.toml').write_text('repositories = ["../other"]\n')
    project = Project(main)
    graph = project.build(run_dbt=False, warehouses=False).graph
    assert [f['path'] for f in graph.meta['watched_files']] == [
        '../other/dbt_project.yml',
        '../other/jobs/b.sql',
        '../other/models/m.sql',
        'jobs/x.sql',
        'konstruct.toml',
    ]
    assert project.changed_inputs() == []
    (other / 'jobs' / 'b.sql').write_text('create table main.b as select id, x from main.x\n')
    (other / 'models' / 'n.sql').write_text('select 1 as n\n')
    (other / 'dbt_project.yml').unlink()
    (other / 'jobs' / 'c.sql').write_text('create table main.c as select id from main.x\n')
    assert project.changed_inputs() == [
        '../other/dbt_project.yml',
        '../other/jobs/b.sql',
        '../other/jobs/c.sql',
        '../other/models/n.sql',
    ]


def test_a_new_file_beside_one_the_build_read_counts(tmp_path: Path) -> None:
    """A file with the extension of one the build read, in the same folder, is one discovery would
    now find; once a build has seen it there, it is not new any more, so --watch does not rebuild
    for it again."""
    from konstruct import Project

    _jobs_project(tmp_path)
    (tmp_path / 'top.sql').write_text('create table main.top as select id from raw.users\n')
    project = Project(tmp_path)
    graph = project.build().graph
    assert [(s['folder'], s['extension'], s['names']) for s in graph.meta['watched_siblings']] == [
        ('.', '.sql', ['top.sql']),
        ('jobs', '.sql', ['x.sql']),
    ]
    assert project.changed_inputs() == []
    (tmp_path / 'jobs' / 'z.sql').write_text('create table main.z as select id from raw.users\n')
    (tmp_path / 'jobs' / 'notes.md').write_text('not an input\n')
    (tmp_path / 'new').mkdir()
    (tmp_path / 'new' / 'w.sql').write_text('select 1\n')  # in a folder no build has read
    assert project.changed_inputs() == ['jobs/z.sql']
    assert 'table.main.z' in project.build(update=True).graph.nodes
    assert project.changed_inputs() == []
    # New once; then read, as every SQL file is, so an edit is a change to an input.
    (tmp_path / 'jobs' / 'helpers.sql').write_text('-- nothing here\n')
    assert project.changed_inputs() == ['jobs/helpers.sql']
    project.build(update=True)
    assert project.changed_inputs() == []
    (tmp_path / 'jobs' / 'helpers.sql').write_text('-- still nothing\n')
    assert project.changed_inputs() == ['jobs/helpers.sql']
    # The build's own output is never beside an input, wherever it is.
    assert not any(p.startswith('konstruct-out') for p in project.changed_inputs())


def test_a_new_dag_beside_one_the_build_read_counts(tmp_path: Path) -> None:
    from konstruct import Project

    (tmp_path / 'dags').mkdir()
    dag = 'from airflow import DAG\nfrom airflow.operators.bash import BashOperator\n'
    (tmp_path / 'dags' / 'a.py').write_text(
        dag + "with DAG('a') as d:\n    BashOperator(task_id='t', bash_command='x')\n"
    )
    project = Project(tmp_path)
    project.build()
    assert project.changed_inputs() == []
    (tmp_path / 'dags' / 'b.py').write_text(
        dag + "with DAG('b') as d:\n    BashOperator(task_id='t', bash_command='y')\n"
    )
    assert project.changed_inputs() == ['dags/b.py']
    assert 'dag.b' in project.build(update=True).graph.nodes
    assert project.changed_inputs() == []


def test_files_beside_an_input_that_are_not_inputs_change_nothing(tmp_path: Path) -> None:
    """Only a new name beside an input counts, as discovery would find it: what is in a file the
    build did not read is not watched, an excluded file is not found, and nothing else with the
    extension of a definitions file is an input."""
    from konstruct import Project

    _jobs_project(tmp_path)
    (tmp_path / 'konstruct.toml').write_text('exclude = ["jobs/scratch_*.sql"]\n')
    (tmp_path / 'jobs' / 'scratch_1.sql').write_text('select 1\n')
    (tmp_path / 'definitions.yml').write_text('terms: []\n')
    (tmp_path / 'docker-compose.yml').write_text('services: {}\n')
    project = Project(tmp_path)
    graph = project.build().graph
    assert {(e['folder'], tuple(e['exclude'])) for e in graph.meta['watched_siblings']} == {
        ('.', ('jobs/scratch_*.sql',)),
        ('jobs', ('jobs/scratch_*.sql',)),
    }
    assert project.changed_inputs() == []
    (tmp_path / 'jobs' / 'scratch_1.sql').write_text('select 2\n')
    (tmp_path / 'jobs' / 'scratch_2.sql').write_text('select 3\n')
    (tmp_path / 'docker-compose.yml').write_text('services: {db: {}}\n')
    assert project.changed_inputs() == []
    # A new YAML file beside definitions.yml is no definitions file.
    (tmp_path / 'glossary.yml').write_text('terms: []\n')
    assert project.changed_inputs() == []


def test_a_helper_module_beside_a_dag_is_not_an_input(tmp_path: Path) -> None:
    from konstruct import Project

    (tmp_path / 'dags').mkdir()
    (tmp_path / 'dags' / 'd.py').write_text(
        'from airflow import DAG\nfrom airflow.operators.bash import BashOperator\n'
        "with DAG('d') as dag:\n    BashOperator(task_id='t', bash_command='echo')\n"
    )
    (tmp_path / 'dags' / 'helpers.py').write_text('X = 1\n')
    project = Project(tmp_path)
    project.build()
    (tmp_path / 'dags' / 'helpers.py').write_text('X = 2\n')
    assert project.changed_inputs() == []


def test_a_folder_of_many_files_beside_an_input_stays_small_and_quick(tmp_path: Path) -> None:
    from konstruct import Project

    (tmp_path / 'dags').mkdir()
    (tmp_path / 'dags' / 'd.py').write_text(
        'from airflow import DAG\nfrom airflow.operators.bash import BashOperator\n'
        "with DAG('d') as dag:\n    BashOperator(task_id='t', bash_command='echo')\n"
    )
    for number in range(5000):
        (tmp_path / 'dags' / f'h{number:05}.py').write_text('X = 1\n')
    project = Project(tmp_path)
    graph = project.build().graph
    assert [f['path'] for f in graph.meta['watched_files']] == ['dags/d.py']
    # Each file beside the DAG by its name and a digest of what says it changed: under 40 bytes.
    (siblings,) = graph.meta['watched_siblings']
    assert len(siblings['found']) == 5001
    assert all(len(found) == 16 and int(found, 16) >= 0 for found in siblings['found'])
    assert len(json.dumps(graph.meta['watched_siblings'])) < 40 * 5001

    def check() -> float:
        started = cpu_seconds()
        assert project.changed_inputs() == []
        return cpu_seconds() - started

    untouched = min(check() for _ in range(5))
    assert untouched < 1.0
    # Every helper rewritten, as a branch switch does: read once, and then each check costs about
    # what one with nothing changed does, not a read of every helper again.
    for number in range(5000):
        (tmp_path / 'dags' / f'h{number:05}.py').write_text('X = 10\n' + '# padding\n' * 100)
    check()
    later = min(check() for _ in range(5))
    assert later < 1.5 * untouched + 0.01, (later, untouched)


DAG_TEXT = (
    'from airflow import DAG\nfrom airflow.operators.bash import BashOperator\n'
    "with DAG('{name}') as dag:\n    BashOperator(task_id='t', bash_command='echo')\n"
)


def _dags_project(root: Path) -> Path:
    (root / 'dags').mkdir(parents=True)
    (root / 'dags' / 'd.py').write_text(DAG_TEXT.format(name='d'))
    return root / 'dags'


def test_a_dag_written_into_a_file_created_empty_counts(tmp_path: Path) -> None:
    """An editor makes the file empty first; the watcher's build finds no DAG in it, and the DAG
    written into it afterwards still starts a build (block F of the review)."""
    from konstruct import Project

    dags = _dags_project(tmp_path)
    project = Project(tmp_path)
    project.build()
    (dags / 'new.py').write_text('')
    assert project.changed_inputs() == []  # empty, so not a DAG: no build for it yet
    project.build(update=True)
    (dags / 'new.py').write_text(DAG_TEXT.format(name='new'))
    assert project.changed_inputs() == ['dags/new.py']
    assert 'dag.new' in project.build(update=True).graph.nodes
    assert project.changed_inputs() == []


def test_a_helper_deleted_and_written_again_as_a_dag_counts(tmp_path: Path) -> None:
    """Block J of the review: a file beside a DAG that was not one, deleted and written again as
    a DAG; and a DAG deleted and written again."""
    from konstruct import Project

    dags = _dags_project(tmp_path)
    (dags / 'h.py').write_text('X = 1\n')
    project = Project(tmp_path)
    project.build()
    (dags / 'h.py').unlink()
    assert project.changed_inputs() == []
    (dags / 'h.py').write_text(DAG_TEXT.format(name='h'))
    assert project.changed_inputs() == ['dags/h.py']
    (dags / 'd.py').unlink()
    (dags / 'd.py').write_text(DAG_TEXT.format(name='d'))
    assert project.changed_inputs() == ['dags/d.py', 'dags/h.py']


def test_files_beside_an_input_follow_the_exclude_rule_discovery_applied(tmp_path: Path) -> None:
    """With [sql] paths, discovery reads what the patterns name and ignores exclude, so a new
    file there counts even when an exclude pattern matches it (block G of the review)."""
    from konstruct import Project

    _jobs_project(tmp_path)
    (tmp_path / 'konstruct.toml').write_text(
        'exclude = ["jobs/scratch_*.sql"]\n[sql]\npaths = ["jobs/*.sql"]\n'
    )
    (tmp_path / 'jobs' / 'scratch_1.sql').write_text('create table main.s1 as select id from raw.users\n')
    project = Project(tmp_path)
    assert 'table.main.s1' in project.build().graph.nodes
    (tmp_path / 'jobs' / 'scratch_2.sql').write_text('create table main.s2 as select id from raw.users\n')
    assert project.changed_inputs() == ['jobs/scratch_2.sql']
    assert 'table.main.s2' in project.build(update=True).graph.nodes


def test_each_repository_keeps_its_own_exclude_patterns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Block H of the review: the main project's exclude patterns are not another repository's."""
    from konstruct import Project

    monkeypatch.setenv('KONSTRUCT_TRUST_CONFIG', '1')
    main, other = tmp_path / 'main', tmp_path / 'other'
    _jobs_project(main)
    (other / 'jobs').mkdir(parents=True)
    (other / 'jobs' / 'b.sql').write_text('create table main.b as select id from main.x\n')
    (other / 'konstruct.toml').write_text('exclude = ["jobs/skip_*.sql"]\n')
    (main / 'konstruct.toml').write_text('repositories = ["../other"]\nexclude = ["*scratch*"]\n')
    project = Project(main)
    project.build(run_dbt=False, warehouses=False)
    (other / 'jobs' / 'scratch.sql').write_text('create table main.c as select id from main.x\n')
    (other / 'jobs' / 'skip_1.sql').write_text('create table main.d as select id from main.x\n')
    (main / 'jobs' / 'scratch.sql').write_text('create table main.e as select id from main.x\n')
    assert project.changed_inputs() == ['../other/jobs/scratch.sql']
    graph = project.build(run_dbt=False, warehouses=False, update=True).graph
    assert 'table.main.c' in graph.nodes and 'table.main.d' not in graph.nodes


def test_removing_an_exclude_pattern_is_a_change(tmp_path: Path) -> None:
    from konstruct import Project

    _jobs_project(tmp_path)
    (tmp_path / 'konstruct.toml').write_text('exclude = ["jobs/s*.sql"]\n')
    (tmp_path / 'jobs' / 's.sql').write_text('create table main.s as select id from raw.users\n')
    project = Project(tmp_path)
    project.build()
    (tmp_path / 'konstruct.toml').write_text('exclude = []\n')
    assert project.changed_inputs() == ['konstruct.toml']


def test_a_helper_rewritten_as_a_dag_of_the_same_size_counts(tmp_path: Path) -> None:
    """Block K of the review: a file beside an input is kept as the build found it, by the rule
    for every file (konstruct._core.file_identity), not by its size alone."""
    from konstruct import Project

    dags = _dags_project(tmp_path)
    dag = DAG_TEXT.format(name='k')
    helper = '#' + 'x' * (len(dag) - 2) + '\n'
    assert len(helper) == len(dag)
    (dags / 'h.py').write_text(helper)
    project = Project(tmp_path)
    project.build()
    (dags / 'h.py').write_text(dag)
    assert project.changed_inputs() == ['dags/h.py']
    assert 'dag.k' in project.build(update=True).graph.nodes
    assert project.changed_inputs() == []


def test_sql_paths_find_new_files_as_discovery_globs_them(tmp_path: Path) -> None:
    """Block L of the review: in ``[sql] paths``, ``**`` matches no folder as well as several, as
    in the glob discovery runs, so a new file at the top counts too."""
    from konstruct import Project

    (tmp_path / 'jobs').mkdir()
    (tmp_path / 'konstruct.toml').write_text('[sql]\npaths = ["**/*.sql"]\n')
    (tmp_path / 'x.sql').write_text('create table main.x as select id from raw.users\n')
    (tmp_path / 'jobs' / 'y.sql').write_text('create table main.y as select id from main.x\n')
    project = Project(tmp_path)
    project.build()
    (tmp_path / 'new.sql').write_text('create table main.n as select id from raw.users\n')
    (tmp_path / 'jobs' / 'new2.sql').write_text('create table main.n2 as select id from raw.users\n')
    assert project.changed_inputs() == ['jobs/new2.sql', 'new.sql']
    assert {'table.main.n', 'table.main.n2'} <= set(project.build(update=True).graph.nodes)
    assert project.changed_inputs() == []


GLOB_FILES = [
    'a.sql',
    '.h.sql',
    'b.SQL',
    'jobs/y.sql',
    'jobs/sub/z.sql',
    'jobs/sub/deep/u.sql',
    'jobs/.d/v.sql',
    '.hid/w.sql',
    'x/jobs/t.sql',
]


@pytest.mark.parametrize(
    'pattern',
    [
        '**/*.sql',
        '*.sql',
        '*.SQL',
        '[ab].sql',
        'jobs/*.sql',
        'jobs/*',
        './jobs/*.sql',
        'jobs//*.sql',
        '*/*.sql',
        'j?bs/**/*.sql',
        'jobs/**/*.sql',
        'jobs/**/sub/*.sql',
        '**/jobs/*.sql',
        '**/sub/*.sql',
        '**/**/*.sql',
        '**/*',
        '**',
        'jobs/**',
        'jobs/',
        'jobs/sub/../y.sql',
    ],
)
def test_the_test_for_sql_paths_takes_what_their_glob_finds(pattern: str, tmp_path: Path) -> None:
    """The check for new files beside an input and discovery agree on ``[sql] paths`` for every
    file, by this Python's pathlib, as discovery globs them and keeps what the test takes."""
    from konstruct.engine.config import FINDS

    for name in GLOB_FILES:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text('select 1\n')
    globbed = {p.relative_to(tmp_path).as_posix() for p in tmp_path.glob(pattern) if p.is_file()}
    globbed = {os.path.normpath(p).replace(os.sep, '/') for p in globbed}
    taken = {name for name in GLOB_FILES if FINDS['globs'](tmp_path / name, name, (pattern,))}
    assert taken == globbed


def test_a_folder_as_the_build_found_it_is_seen_in_one_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A check with nothing changed lists each folder beside an input and hashes the listing
    once, listing no file and keeping nothing; after a change it keeps only the changed file."""
    from konstruct import Project
    from konstruct._core import folder_files

    dags = _dags_project(tmp_path)
    for number in range(100):
        (dags / f'h{number:02}.py').write_text('X = 1\n')
    project = Project(tmp_path)
    project.build()
    listed: list[str] = []

    def counted(folder: str, extension: str) -> object:
        listed.append(str(folder))
        return folder_files(folder, extension)

    monkeypatch.setattr('konstruct.engine.build.folder_files', counted)
    assert project.changed_inputs() == [] and Project(tmp_path).changed_inputs() == []
    assert listed == [] and project._judged == {}
    (dags / 'h03.py').write_text('X = 2\n')
    assert project.changed_inputs() == []
    assert [list(verdicts) for _, verdicts in project._judged.values()] == [['h03.py']]


def test_a_file_beside_an_input_is_read_again_only_when_it_changes_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Block M of the review: helpers beside a DAG all rewritten (a branch switched, say) are no
    inputs and start no build, so they stay changed; each is read once, not at every check."""
    from konstruct import Project
    from konstruct.engine.config import FINDS

    dags = _dags_project(tmp_path)
    for number in range(50):
        (dags / f'h{number:02}.py').write_text('X = 1\n')
    project = Project(tmp_path)
    project.build()
    judged: list[str] = []
    real = FINDS['airflow']

    def counted(path: Path, relative: str, patterns: tuple[str, ...]) -> bool:
        judged.append(relative)
        return real(path, relative, patterns)

    monkeypatch.setitem(FINDS, 'airflow', counted)
    assert project.changed_inputs() == [] and judged == []
    for number in range(50):
        (dags / f'h{number:02}.py').write_text('X = 10\n' + '# padding\n' * 10)
    assert project.changed_inputs() == []
    assert len(judged) == 50
    judged.clear()
    assert project.changed_inputs() == [] and project.changed_inputs() == []
    assert judged == []
    (dags / 'h07.py').write_text(DAG_TEXT.format(name='h07'))
    assert project.changed_inputs() == ['dags/h07.py']
    assert judged == ['dags/h07.py']


def test_a_relation_named_with_a_hash_keeps_its_own_lineage(tmp_path: Path) -> None:
    """A relation named ``events#2`` is that relation wherever it is named, never a reading of
    ``events``."""
    (tmp_path / 'a.sql').write_text(
        'create table main.events as select id, kind from raw.web;\n'
        'create table main."events#2" as select id, kind from raw.app;\n'
    )
    (tmp_path / 'b.sql').write_text('create table main.r as select e.kind from main."events#2" e')
    graph = build(load_config(tmp_path)).graph
    events = graph.node_for_relation('main.events#2')
    assert events is not None and events.relation == 'main.events#2'
    assert graph.node_for_relation('main.events#3') is None
    [edge] = graph.out_edges('table.main.r#kind', 'derived_from')
    assert graph.parent_of(graph.nodes[edge.target]) is events
    assert Explainer(graph).explain(graph.nodes['table.main.r#kind']).sources == ['app.kind']


def test_the_example_names_each_reading_of_a_cte_two_others_read(jaffle_graph: Graph) -> None:
    """customers reads stg_orders through one CTE that two others read, each joined to customers:
    its conditions name each reading through that CTE, as moving a filter from one to the other
    changes its rows."""
    customers = jaffle_graph.nodes['model.jaffle_shop.customers']
    texts = [str(c) for c in customers.attrs['conditions']] + [
        str(c.attrs.get('expression', '')) for c in jaffle_graph.columns_of(customers.id)
    ]
    readings = {m for t in texts for m in re.findall(r'stg_orders#[\d/]+', t)}
    assert len(readings) == 2, texts


def test_an_untrusted_build_watches_a_bounded_number_of_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The files a build records to tell when the graph is out of date are bounded while the
    project is untrusted, so a repository of countless files cannot swell graph.json; reaching
    the bound is a warning."""
    from konstruct.engine import build as building
    from konstruct.engine.config import load_config

    monkeypatch.setattr(building, 'MAX_WATCHED', 3)
    (tmp_path / 'jobs').mkdir()
    for index in range(6):
        (tmp_path / 'jobs' / f'x{index}.sql').write_text(f'create table main.x{index} as select 1 as one\n')
    for trusted in (False, True):
        config = load_config(tmp_path, trusted=trusted)
        config.override(run_dbt=False, warehouses=False)
        graph = building.build(config).graph
        watched = graph.meta['watched_files']
        warned = [w for w in graph.warnings if 'files of an untrusted project' in w]
        if trusted:
            assert len(watched) == 6 and not warned
        else:
            assert len(watched) == 3 and len(graph.meta['watched']) == 3
            assert warned == [
                'the build watches at most 3 files of an untrusted project for changes, so a change '
                'to any other does not mark the graph out of date'
            ]


def test_a_sql_file_that_is_not_utf8_is_skipped_with_a_warning(tmp_path: Path) -> None:
    root = tmp_path / 'p'
    (root / 'sql').mkdir(parents=True)
    (root / 'sql' / 'ok.sql').write_text('CREATE TABLE a.b AS SELECT 1 AS x;\n', encoding='utf-8')
    (root / 'sql' / 'latin.sql').write_bytes(b"CREATE TABLE a.c AS SELECT 'caf\xe9' AS y;\n")
    from konstruct import Project

    project = Project(root)
    project.build(run_dbt=False, warehouses=False)
    assert any('latin.sql' in w and 'not valid UTF-8' in w for w in project.graph.warnings)
    assert any((n.relation or '').endswith('a.b') for n in project.graph.relations())

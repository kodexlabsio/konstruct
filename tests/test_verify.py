"""Perturbation-based verification: it must confirm true lineage and catch false lineage."""

from __future__ import annotations

import datetime as dt
import json
import os
import re
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import duckdb
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from konstruct import Project
from konstruct.analysis.query import QueryError
from konstruct.analysis.verify import (
    BigQuerySource,
    DbApiSource,
    DuckDBEngine,
    PostgresEngine,
    SampledEngine,
    Verification,
    _sample_type,
    annotate,
    claims,
    quote,
    read_only_query,
    rewrite,
    verify,
)
from konstruct.core.graph import Graph, column_id
from konstruct.inputs import warehouse
from konstruct.outputs.html import viewer_data

REPORT_SQL = """
create table main.report as
with base as (
    select o.id, o.customer_id, o.amount, o.status, c.region, o.placed_at
    from raw.orders o join raw.customers c on c.id = o.customer_id
    where o.status <> 'void'
)
select
    id,
    amount * 2 as doubled,
    upper(region) as region,
    case when amount > 50 then 'big' else 'small' end as size,
    coalesce(amount, customer_id) as amount_or_customer,
    row_number() over (partition by customer_id order by placed_at) as order_number
from base
"""


def make_project(root: Path, sql: str = REPORT_SQL) -> Project:
    con = duckdb.connect(str(root / 'shop.duckdb'))
    con.execute('create schema raw')
    con.execute(
        "create table raw.customers as select i as id, ['north','south','east'][1 + i % 3] as region from range(1, 21) t(i)"
    )
    con.execute(
        'create table raw.orders as select i as id, 1 + i % 20 as customer_id, (i * 37) % 100 + 1 as amount, '
        "case when i % 9 = 0 then 'void' else 'ok' end as status, "
        "timestamp '2026-01-01' + to_hours(i * 5) as placed_at from range(1, 201) t(i)"
    )
    con.close()
    (root / 'report.sql').write_text(sql)
    project = Project(root)
    project.build()
    return project


@pytest.fixture
def project(tmp_path: Path) -> Project:
    return make_project(tmp_path)


def run(project: Project, *, seed: int = 1729) -> Verification:
    return verify(project.graph, project.root, project.root / 'shop.duckdb', seed=seed)


def test_true_lineage_is_confirmed(project: Project) -> None:
    result = run(project)
    [model] = result.models
    assert model.skipped is None
    assert model.rows == 178
    totals = result.totals()
    assert totals['unexplained'] == 0
    confirmed = set(model.confirmed)
    assert ('doubled', 'shop.raw.orders.amount') in confirmed
    assert ('region', 'shop.raw.customers.region') in confirmed
    assert ('order_number', 'shop.raw.orders.placed_at') in confirmed
    assert ('order_number', 'shop.raw.orders.customer_id') in confirmed
    references = {s for _, s in model.through_references}
    assert {'shop.raw.orders.status', 'shop.raw.orders.customer_id', 'shop.raw.customers.id'} <= references


MODELS_OVER_GUESSED_COLUMNS = {
    'm1': 'select id, amount from raw.src',
    'm2': 'select * from raw.src',
    'm3': 'with q as (select * from main.m2 a join raw.other o on a.id = o.a_id) select region from q',
}


def test_columns_only_seen_read_are_not_taken_for_all_a_relation_has(tmp_path: Path) -> None:
    # Without the warehouse raw.src is known only by the columns m1 reads, and m2's star over it
    # selects only those: neither lists region, which m2 has.
    con = duckdb.connect(str(tmp_path / 'shop.duckdb'))
    con.execute('create schema raw')
    con.execute(
        "create table raw.src as select i as id, i * 3 as amount, ['north', 'south'][1 + i % 2] as region "
        'from range(1, 21) t(i)'
    )
    con.execute(
        "create table raw.other as select i as id, i as a_id, 'x' || i as label from range(1, 21) t(i)"
    )
    for name, sql in MODELS_OVER_GUESSED_COLUMNS.items():
        con.execute(f'create table main.{name} as {sql}')
        (tmp_path / f'{name}.sql').write_text(f'create table main.{name} as {sql}')
    con.close()
    (tmp_path / 'konstruct.toml').write_text('default_catalog = "shop"\ndefault_schema = "main"\n')
    project = Project(tmp_path)
    project.build(warehouses=False)
    region = project.graph.column('table.shop.main.m3', 'region')
    assert region is not None
    assert 'table.shop.main.m2#region' in {
        e.target for e in project.graph.out_edges(region.id, 'derived_from')
    }
    result = run(project)
    assert [m.skipped for m in result.models] == [None] * 3
    [model] = [m for m in result.models if m.node_id == 'table.shop.main.m3']
    assert model.confirmed == [('region', 'shop.main.m2.region')]
    assert model.unexplained == []


def test_masked_dependencies_are_not_exercised(project: Project) -> None:
    [model] = run(project).models
    # amount is never null, so customer_id never reaches amount_or_customer on this data.
    assert ('amount_or_customer', 'shop.raw.orders.customer_id') in model.not_exercised


def test_a_missing_edge_is_unexplained(project: Project) -> None:
    graph = project.graph
    node = graph.node_for_relation('shop.main.report')
    assert node is not None
    edge = next(
        e
        for e in graph.out_edges(column_id(node.id, 'doubled'), 'derived_from')
        if e.target.endswith('#amount')
    )
    graph.remove_edge(edge)
    [model] = verify(graph, project.root, project.root / 'shop.duckdb').models
    assert ('doubled', 'shop.raw.orders.amount') in model.unexplained


def test_a_false_edge_is_not_exercised(project: Project) -> None:
    graph = project.graph
    node = graph.node_for_relation('shop.main.report')
    orders = graph.node_for_relation('shop.raw.orders')
    assert node is not None and orders is not None
    graph.add_edge(column_id(node.id, 'region'), column_id(orders.id, 'amount'), 'derived_from')
    [model] = verify(graph, project.root, project.root / 'shop.duckdb').models
    assert ('region', 'shop.raw.orders.amount') in model.not_exercised


def test_a_missing_filter_reference_is_unexplained(project: Project) -> None:
    graph = project.graph
    node = graph.node_for_relation('shop.main.report')
    assert node is not None
    for edge in list(graph.in_edges(node.id, 'feeds')):
        if edge.attrs.get('role') == 'reference' and edge.source.endswith('#status'):
            graph.remove_edge(edge)
    [model] = verify(graph, project.root, project.root / 'shop.duckdb').models
    assert ('(row count)', 'shop.raw.orders.status') in model.unexplained


def test_runs_are_reproducible_and_seeded(project: Project) -> None:
    first = run(project, seed=7).to_dict()
    second = run(project, seed=7).to_dict()
    for data in (first, second):
        data.pop('seconds')
        data.pop('ontology_seconds')
        for model in data['models']:
            model.pop('seconds')
    assert first == second
    assert first['seed'] == 7


def test_nondeterministic_and_failing_models_are_skipped(tmp_path: Path) -> None:
    project = make_project(tmp_path, 'create table main.noisy as select id, random() as r from raw.orders')
    [model] = run(project).models
    assert model.skipped and 'not deterministic' in model.skipped


@pytest.mark.parametrize(
    ('sql', 'dialect'),
    [
        ("select 1 as x; copy (select 42) to 'out.csv'", 'duckdb'),
        ("select 1 as x; commit; do $$ begin execute 'create table t(x int)'; end $$", 'postgres'),
        ('with gone as (delete from raw.orders returning *) select * from gone', 'postgres'),
        ('select * into public.copied from raw.orders', 'postgres'),
        ('create table t as select 1 as x', 'duckdb'),
        ('insert into t select 1', 'duckdb'),
        ('drop table raw.orders', 'duckdb'),
    ],
)
def test_only_a_single_query_that_reads_is_run(sql: str, dialect: str) -> None:
    with pytest.raises(ValueError, match='only'):
        read_only_query(sql, dialect)


@pytest.mark.parametrize(
    'sql',
    [
        'select 1 as x',
        'with a as (select 1 as x) select x from a',
        'select 1 as x union all select 2',
        'select x from (select 1 as x) as s where x in (select 1)',
    ],
)
def test_queries_that_only_read_are_run(sql: str) -> None:
    assert read_only_query(sql).sql()


def test_the_candidates_resolve_the_default_schema_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The catalog and schema a SQL file's unqualified names resolve to are the project's, so they
    are found once for every table a SQL file builds, not once for each: each finding walks every
    relation, which made a project of thousands of SQL files take seconds."""
    from konstruct.analysis import verify as module

    (tmp_path / 'sql').mkdir()
    for i in range(20):
        (tmp_path / 'sql' / f't{i}.sql').write_text(f'create table t{i} as select {i} as a')
    project = Project(tmp_path)
    project.build()
    calls: list[int] = []
    found = module.defaults

    def counted(graph: Graph) -> tuple[str | None, str | None]:
        calls.append(1)
        return found(graph)

    monkeypatch.setattr(module, 'defaults', counted)
    assert len(module.candidates(project.graph, tmp_path)) == 20
    assert len(calls) == 1


def test_every_run_goes_through_the_read_only_check() -> None:
    # Every statement verify runs is printed by rewrite, so a second statement never reaches an engine.
    with pytest.raises(ValueError, match='2 statements'):
        rewrite("select id from raw.orders; copy (select 42) to 'out.csv'", {}, None, None)


def test_rewrite_points_inputs_at_copies_and_quote_escapes() -> None:
    """The two helpers other verify modes build on: rewrite keeps each table's alias, and quote
    doubles an embedded double quote."""
    sql, reads = rewrite(
        'with w as (select id from raw.orders o) select * from w join raw.items on true',
        {'raw.orders': 'scratch_0'},
        None,
        None,
    )
    assert sql == 'WITH w AS (SELECT id FROM scratch_0 AS o) SELECT * FROM w JOIN raw.items ON TRUE'
    assert reads == {'raw.orders', 'raw.items'}
    assert quote('a"b') == '"a""b"'


def test_a_copy_can_keep_only_the_rows_a_condition_picks(tmp_path: Path) -> None:
    """A reader that needs one key's rows copies those alone, in every engine."""
    path = tmp_path / 'w.duckdb'
    con = duckdb.connect(str(path))
    con.execute('create table orders as select i as id, i % 3 as customer_id from range(30) t(i)')
    con.close()
    engine = DuckDBEngine(path)
    engine.start()
    scratch, columns = engine.copy('w.main.orders', 0, 100, where='"customer_id" = \'1\'')
    assert columns == [('id', 'BIGINT'), ('customer_id', 'BIGINT')]
    assert engine.run(f'select count(*) from {scratch}')[1] == [(10,)]
    whole, _ = engine.copy('w.main.orders', 1, 100)
    assert engine.run(f'select count(*) from {whole}')[1] == [(30,)]
    engine.close()
    sampled = SampledEngine(DbApiSource(duckdb.connect(str(path), read_only=True), 'databricks'), 'sample')
    sampled.start()
    picked, _ = sampled.copy('w.main.orders', 0, 100, where='customer_id = 2')
    assert sampled.run(f'select count(*) from {picked}')[1] == [(10,)]
    sampled.close()


@pytest.mark.postgres
def test_postgres_statements_are_bounded_in_time() -> None:
    from .test_warehouse import require

    engine = PostgresEngine(require('KONSTRUCT_TEST_PG_DSN'))
    try:
        _, rows = engine.run('SHOW statement_timeout')
        assert rows == [('5min',)]
    finally:
        engine.close()


def test_annotate_marks_edges(project: Project) -> None:
    result = run(project)
    graph = project.graph
    annotate(graph, result)
    states = {e.attrs.get('verified') for e in graph.edges if e.kind == 'derived_from'}
    assert {'confirmed', 'not exercised'} <= states
    assert graph.meta['verification']['unexplained'] == 0


def test_project_verify_writes_its_results_into_the_outputs(project: Project) -> None:
    project.verify(warehouse=project.root / 'shop.duckdb')
    out = project.out_dir
    assert (out / 'VERIFY.md').is_file() and (out / 'verify.json').is_file()
    assert '"verified":"confirmed"' in (out / 'graph.json').read_text().replace(' ', '')
    page = (out / 'graph.html').read_text()
    assert '"verified":"confirmed"' in page
    assert '"verification":' in page


def test_project_verify_rewrites_explain_json_with_graph_html(project: Project) -> None:
    # konstruct serve reloads explain.json with graph.json, so the two must be of one graph.
    explain = project.out_dir / 'explain.json'
    explain.write_text('{"stale": true}', encoding='utf-8')
    project.verify(warehouse=project.root / 'shop.duckdb')
    written = json.loads(explain.read_text(encoding='utf-8'))
    assert 'stale' not in written
    assert written == json.loads(json.dumps(viewer_data(Graph.read(project.graph_path), project.out_dir)))
    page = (project.out_dir / 'graph.html').read_text(encoding='utf-8')
    embedded = re.search(r'<script[^>]*id="konstruct-explain"[^>]*>(.*?)</script>', page, re.S)
    assert embedded and json.loads(embedded.group(1)) == written


def test_claims_ignore_relations_without_names(project: Project) -> None:
    node = project.graph.node_for_relation('shop.main.report')
    assert node is not None
    value, references = claims(project.graph, node)
    assert ('doubled', 'shop.raw.orders.amount') in value
    assert 'shop.raw.orders.status' in references


def test_text_and_markdown(project: Project) -> None:
    result = run(project)
    text = str(result)
    assert 'claimed column edges confirmed by perturbation' in text
    assert 'report' in text
    markdown = result.markdown()
    assert markdown.startswith('# Konstruct lineage verification')
    assert '| `report` | 178 |' in markdown


# Differential testing: generated queries run on generated data must agree with static lineage.

COLUMNS = ['a', 'b', 'c', 'd']


@st.composite
def queries(draw: st.DrawFn) -> str:
    expressions = []
    for index in range(draw(st.integers(1, 4))):
        kind = draw(st.sampled_from(['column', 'arith', 'case', 'window', 'concat', 'coalesce']))
        x, y = draw(st.sampled_from(COLUMNS)), draw(st.sampled_from(COLUMNS))
        expressions.append(
            {
                'column': f'{x}',
                'arith': f'{x} * 3 + {y}',
                'case': f'case when {x} > 5 then {y} else 0 end',
                'window': f'sum({x}) over (partition by {y} order by k)',
                'concat': f"cast({x} as varchar) || '-' || cast({y} as varchar)",
                'coalesce': f'coalesce(nullif({x}, {x}), {y})',
            }[kind]
            + f' as o{index}'
        )
    where = draw(st.sampled_from(['', 'where a > 2', 'where d <> 3']))
    layered = draw(st.booleans())
    inner = f'select k, {", ".join(COLUMNS)} from raw.t {where}'
    if layered:
        return f'create table main.out as with x as ({inner}) select {", ".join(expressions)} from x'
    return f'create table main.out as select {", ".join(expressions)} from raw.t {where}'


@settings(
    max_examples=int(os.environ.get('KONSTRUCT_DIFFERENTIAL_EXAMPLES', '25')),
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(queries())
def test_static_lineage_agrees_with_execution(tmp_path_factory: pytest.TempPathFactory, sql: str) -> None:
    root = tmp_path_factory.mktemp('differential')
    con = duckdb.connect(str(root / 'w.duckdb'))
    con.execute('create schema raw')
    con.execute(
        'create table raw.t as select i as k, i % 7 as a, (i * 3) % 11 as b, i % 4 as c, (i * 5) % 9 as d '
        'from range(1, 61) t(i)'
    )
    con.close()
    (root / 'q.sql').write_text(sql)
    project = Project(root)
    project.build()
    graph: Graph = project.graph
    result = verify(graph, root, root / 'w.duckdb', seed=3)
    [model] = result.models
    assert model.skipped is None, model.skipped
    assert model.unexplained == [], sql


@pytest.mark.postgres
def test_verify_on_postgres_with_dbt(tmp_path: Path) -> None:
    """The jaffle_shop example built on Postgres with dbt-postgres, verified in a rolled-back
    transaction: every claimed edge confirmed, nothing unexplained, nothing left behind."""
    import shutil
    import uuid
    from urllib.parse import urlparse

    import psycopg

    from .conftest import EXAMPLE, run_dbt
    from .test_warehouse import require

    dsn = require('KONSTRUCT_TEST_PG_DSN')
    url = urlparse(dsn)
    schema = f'kp_{uuid.uuid4().hex[:8]}'
    root = tmp_path / 'shop'
    shutil.copytree(
        EXAMPLE, root, ignore=shutil.ignore_patterns('target', 'logs', 'konstruct-out', '*.duckdb', 'dags')
    )
    (root / 'profiles.yml').write_text(
        'jaffle_shop:\n  target: dev\n  outputs:\n    dev:\n      type: postgres\n'
        f'      host: {url.hostname}\n      port: {url.port or 5432}\n      user: {url.username}\n'
        f'      password: {url.password}\n      dbname: {url.path.lstrip("/")}\n      schema: {schema}\n      threads: 4\n'
    )
    try:
        run_dbt(root, 'build')
        run_dbt(root, 'docs', 'generate')
        project = Project(root)
        project.build(run_dbt=False)
        result = project.verify(warehouse=dsn)
        totals = result.totals()
        assert result.warehouse.startswith('postgres database')
        assert totals['models'] == 6 and totals['skipped'] == 0
        assert totals['confirmed'] == totals['claimed'] == 35
        assert totals['unexplained'] == 0
        with psycopg.connect(dsn) as con:
            leftovers = con.execute("select count(*) from pg_class where relname like 'kp_%'").fetchone()
        assert leftovers == (0,)
    finally:
        with psycopg.connect(dsn, autocommit=True) as con:
            con.execute(f'drop schema if exists {schema} cascade')


class _Driver:
    """A stand-in for a warehouse driver module: ``connect()`` opens the project's DuckDB file
    read only, so a sample comes from real tables through a DB-API connection."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.queries: list[str] = []

    def connect(self, **options: object) -> object:
        driver = self

        class Cursor:
            def __init__(self, con: duckdb.DuckDBPyConnection) -> None:
                self.con = con
                self.description: object = None
                self.rows: list[tuple[object, ...]] = []

            def execute(self, sql: str) -> None:
                driver.queries.append(sql)
                result = self.con.execute(sql.replace('`', '"'))
                self.description = result.description
                self.rows = result.fetchall()

            def fetchall(self) -> list[tuple[object, ...]]:
                return self.rows

            def close(self) -> None:
                pass

        class Connection:
            def __init__(self) -> None:
                self.con = duckdb.connect(str(driver.path), read_only=True)

            def cursor(self) -> Cursor:
                return Cursor(self.con)

            def close(self) -> None:
                self.con.close()

        return Connection()


def _sampled(project: Project, dialect: str = 'databricks') -> SampledEngine:
    """A sampled engine whose remote warehouse is the project's DuckDB file, read only."""
    source = DbApiSource(duckdb.connect(str(project.root / 'shop.duckdb'), read_only=True), dialect)
    return SampledEngine(source, f'{dialect} (sampled)', project.graph)


def test_a_sampled_remote_warehouse_confirms_the_same_lineage(project: Project) -> None:
    local = run(project).totals()
    result = verify(project.graph, project.root, _sampled(project))
    assert result.warehouse == 'databricks (sampled)'
    [model] = result.models
    assert model.skipped is None and model.rows == 178
    assert result.totals() == local
    # A sample is at most the row limit of each input.
    smaller = verify(project.graph, project.root, _sampled(project), max_rows=50)
    assert smaller.models[0].rows < 178


@pytest.mark.usefixtures('trust_config')
def test_each_input_is_read_once_per_run(project: Project, monkeypatch: pytest.MonkeyPatch) -> None:
    (project.root / 'second.sql').write_text(
        'create table main.second as select id, amount + 1 as more from raw.orders'
    )
    project.build()
    driver = _Driver(project.root / 'shop.duckdb')
    monkeypatch.setattr(warehouse, 'driver', lambda module, extra: driver)
    (project.root / 'konstruct.toml').write_text(
        '[[warehouse]]\ntype = "databricks"\nserver_hostname = "x"\nhttp_path = "y"\n'
    )
    result = project.verify(warehouse='databricks', write=False)
    assert {m.label for m in result.models} == {'report', 'second'}
    assert all(m.skipped is None for m in result.models)
    reads = [q for q in driver.queries if 'orders' in q]
    assert len(reads) == 1 and reads[0].startswith('SELECT * FROM `shop`.`raw`.`orders` LIMIT ')


@pytest.mark.parametrize(
    ('remote', 'values', 'expected'),
    [
        ('NUMBER', [Decimal('1.37'), Decimal('2.5')], 'DECIMAL(38, 2)'),
        ('NUMBER(10,2)', [Decimal('1.37')], 'DECIMAL(10, 2)'),
        ('NUMERIC', [Decimal('123456789012345678.123456')], 'DECIMAL(38, 6)'),
        ('NUMBER', [2**40], 'BIGINT'),
        ('INTEGER', [2**40], 'BIGINT'),
        ('FLOAT', [0.1], 'DOUBLE'),
        ('TIMESTAMP', [datetime(2026, 1, 1, tzinfo=UTC)], 'TIMESTAMPTZ'),
        ('TIMESTAMP_NTZ', [datetime(2026, 1, 1)], 'TIMESTAMP'),
        ('RECORD', [{'k': 1}], 'JSON'),
        ('VARIANT', ['{"k": 1}'], 'JSON'),
        ('GEOGRAPHY', ['POINT(1 2)'], 'VARCHAR'),
        (None, [None, 2**70], 'HUGEINT'),
    ],
)
def test_sampled_types_keep_their_values(remote: str | None, values: list[object], expected: str) -> None:
    assert _sample_type(remote, 'bigquery', values) == expected


class _Rows:
    dialect = 'snowflake'

    def sample(
        self, parts: tuple[str, ...], limit: int
    ) -> tuple[list[str], list[str | None], list[tuple[object, ...]]]:
        rows = [(Decimal('1.37'), 2**40, {'k': [1, 2]}, datetime(2026, 1, 1, 9, tzinfo=UTC), 'POINT(1 2)')]
        names = ['amount', 'id', 'payload', 'at', 'place']
        return names, ['NUMBER', 'NUMBER', 'VARIANT', 'TIMESTAMP_TZ', 'GEOGRAPHY'], list(rows)

    def close(self) -> None:
        pass


def test_a_sampled_value_is_kept_exactly() -> None:
    engine = SampledEngine(_Rows(), 'snowflake (sampled)')
    engine.start()
    scratch, columns = engine.copy('db.raw.events', 0, 10)
    assert [t for _, t in columns] == [
        'DECIMAL(38,2)',
        'BIGINT',
        'JSON',
        'TIMESTAMP WITH TIME ZONE',
        'VARCHAR',
    ]
    [row] = engine.con.execute(f"SELECT amount, id, payload ->> '$.k[1]' FROM {scratch}").fetchall()
    assert row == (Decimal('1.37'), 2**40, '2')
    engine.close()


def test_sampled_columns_without_known_types_take_their_values_types(tmp_path: Path) -> None:
    make_project(tmp_path)
    project = Project(tmp_path)
    project.build(warehouses=False, dialect='duckdb')
    result = verify(project.graph, project.root, _sampled(project, 'bigquery'))
    [model] = result.models
    assert model.skipped is None
    assert ('doubled', 'raw.orders.amount') in set(model.confirmed)


def test_remote_names_are_quoted() -> None:
    assert DbApiSource(None, 'snowflake').table(('analytics', 'raw', 'order')) == '"ANALYTICS"."RAW"."ORDER"'
    assert DbApiSource(None, 'databricks').table(('raw', 'select')) == '`raw`.`select`'


@pytest.mark.usefixtures('trust_config')
def test_a_remote_warehouse_that_is_not_configured_or_has_no_driver(
    project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(QueryError, match='no databricks warehouse is configured'):
        project.verify(warehouse='databricks')
    (project.root / 'konstruct.toml').write_text('[[warehouse]]\ntype = "snowflake"\naccount = "x"\n')

    def missing(module: str, extra: str) -> object:
        raise warehouse.MissingDriver(f"install the {extra} extra: uv tool install 'konstruct[{extra}]'")

    monkeypatch.setattr(warehouse, 'driver', missing)
    with pytest.raises(QueryError, match=r'cannot connect to snowflake: install the snowflake extra'):
        project.verify(warehouse='snowflake')


def test_bigquery_tables_are_listed_and_views_queried() -> None:
    class Field:
        def __init__(self, name: str, field_type: str, mode: str = 'NULLABLE') -> None:
            self.name, self.field_type, self.mode = name, field_type, mode

    class Row:
        def __init__(self, values: tuple[object, ...]) -> None:
            self._values = values

        def values(self) -> tuple[object, ...]:
            return self._values

    class Rows(list[Row]):
        schema = (Field('Id', 'INTEGER'), Field('Tags', 'STRING', 'REPEATED'))

    class Table:
        def __init__(self, table_type: str) -> None:
            self.table_type = table_type

    class Client:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def get_table(self, name: str) -> Table:
            return Table('VIEW' if name.endswith('_view') else 'TABLE')

        def list_rows(self, table: Table, max_results: int) -> Rows:
            self.calls.append(f'list {max_results}')
            return Rows([Row((1, ['a']))])

        def query(self, sql: str) -> object:
            self.calls.append(sql)
            return type('Job', (), {'result': lambda self: Rows([Row((2, ['b']))])})()

        def close(self) -> None:
            self.calls.append('closed')

    client = Client()
    source = BigQuerySource(client)
    assert source.sample(('my-proj', 'ds', 'orders'), 5) == (
        ['id', 'tags'],
        ['INTEGER', 'JSON'],
        [(1, ['a'])],
    )
    _, _, rows = source.sample(('my-proj', 'ds', 'orders_view'), 5)
    assert rows == [(2, ['b'])]
    source.close()
    assert client.calls == ['list 5', 'SELECT * FROM `my-proj.ds.orders_view` LIMIT 5', 'closed']


class _Late:
    """A source whose one column fits BIGINT until its last value; it counts its reads."""

    dialect = 'databricks'

    def __init__(self, last: object) -> None:
        self.reads = 0
        self.last = last

    def sample(
        self, parts: tuple[str, ...], limit: int
    ) -> tuple[list[str], list[str | None], list[tuple[object, ...]]]:
        self.reads += 1
        return ['n'], [None], [*[(i,) for i in range(1500)], (self.last,)]

    def close(self) -> None:
        pass


def test_a_value_that_only_fails_late_keeps_its_column_as_text() -> None:
    engine = SampledEngine(_Late(2**130), 'databricks (sampled)')
    engine.start()
    scratch, columns = engine.copy('db.raw.numbers', 0, 2000)
    assert columns == [('n', 'VARCHAR')]
    assert engine.con.execute(f'SELECT count(*) FROM {scratch}').fetchone() == (1501,)
    engine.close()


def test_an_input_that_cannot_be_read_is_read_once(project: Project) -> None:
    class Failing(_Late):
        def sample(
            self, parts: tuple[str, ...], limit: int
        ) -> tuple[list[str], list[str | None], list[tuple[object, ...]]]:
            self.reads += 1
            raise RuntimeError('access denied')

    source = Failing(0)
    engine = SampledEngine(source, 'databricks (sampled)', project.graph)
    for index in range(2):
        engine.start()
        with pytest.raises(RuntimeError, match='access denied'):
            engine.copy('shop.raw.orders', index, 100)
    assert source.reads == 1
    engine.close()


def test_arrays_from_a_driver_become_json() -> None:
    class Array:
        def __init__(self, *items: object) -> None:
            self.items = list(items)

        def tolist(self) -> list[object]:
            return self.items

    class Source(_Late):
        def sample(
            self, parts: tuple[str, ...], limit: int
        ) -> tuple[list[str], list[str | None], list[tuple[object, ...]]]:
            return ['tags', 'detail'], [None, 'STRUCT'], [(Array('x', 'y'), {'a': 1, 'b': Array(1, 2)})]

    engine = SampledEngine(Source(0), 'databricks (sampled)')
    engine.start()
    scratch, columns = engine.copy('db.raw.events', 0, 10)
    assert [t for _, t in columns] == ['JSON', 'JSON']
    assert engine.con.execute(f"SELECT tags ->> '$[1]', detail -> '$.b' FROM {scratch}").fetchone() == (
        'y',
        '[1,2]',
    )
    engine.close()


def test_db_api_precision_and_scale_are_kept() -> None:
    class Cursor:
        description = (('amount', 0, None, None, 10, 2, True), ('at', 8, None, None, 0, 9, True))

        def execute(self, sql: str) -> None:
            pass

        def fetchall(self) -> list[tuple[object, ...]]:
            return [(Decimal('1.37'), datetime(2026, 1, 1))]

        def close(self) -> None:
            pass

    class Connection:
        def cursor(self) -> Cursor:
            return Cursor()

        def close(self) -> None:
            pass

    names, types, _ = DbApiSource(Connection(), 'snowflake').sample(('db', 'raw', 'orders'), 5)
    assert (names, types) == (['amount', 'at'], ['DECIMAL(10, 2)', None])


def test_each_remote_warehouse_type_makes_its_engine(
    project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    from konstruct.analysis.verify import sampled_engine

    driver = _Driver(project.root / 'shop.duckdb')
    monkeypatch.setattr(warehouse, 'driver', lambda module, extra: driver)
    snowflake = sampled_engine(warehouse.SnowflakeConnector(options={'account': 'x'}), project.graph)
    assert (snowflake.label, snowflake.read_dialect) == ('snowflake (sampled)', 'snowflake')
    snowflake.close()

    class Client:
        def close(self) -> None:
            pass

    monkeypatch.setattr(warehouse.BigQueryConnector, 'client', lambda self: Client())
    bigquery = sampled_engine(warehouse.BigQueryConnector(project='p'), project.graph)
    assert isinstance(bigquery.source, BigQuerySource) and bigquery.label == 'bigquery (sampled)'
    bigquery.close()
    with pytest.raises(ValueError, match='is not a Snowflake, BigQuery, Databricks or Trino connector'):
        sampled_engine(object())


def test_the_warehouse_spelling_of_a_name_is_kept(tmp_path: Path) -> None:
    con = duckdb.connect(str(tmp_path / 'shop.duckdb'))
    con.execute('create schema "MyData"')
    con.execute('create table "MyData"."Orders" (id int)')
    con.execute('create table main.lower_case (id int)')
    con.close()
    graph = Project(tmp_path).build(run_dbt=False).graph
    orders = graph.node_for_relation('shop.mydata.orders')
    lower = graph.node_for_relation('shop.main.lower_case')
    assert orders is not None and orders.attrs['parts'] == 'shop.MyData.Orders'
    assert lower is not None and 'parts' not in lower.attrs

    asked: list[tuple[str, ...]] = []

    class Source(_Late):
        def sample(
            self, parts: tuple[str, ...], limit: int
        ) -> tuple[list[str], list[str | None], list[tuple[object, ...]]]:
            asked.append(parts)
            return ['id'], ['INTEGER'], [(1,)]

    engine = SampledEngine(Source(0), 'bigquery (sampled)', graph)
    engine.start()
    engine.copy('shop.mydata.orders', 0, 10)
    engine.copy('shop.main.lower_case', 1, 10)
    assert asked == [('shop', 'MyData', 'Orders'), ('shop', 'main', 'lower_case')]
    engine.close()


def test_models_cannot_reach_files_urls_or_extensions(tmp_path: Path) -> None:
    # The model's SQL runs against copies of its inputs only: reading a file or a URL it names, or
    # loading an extension to do so, is refused, and the model is skipped with the reason.
    (tmp_path / 'outside.csv').write_text('x\n1\n')
    project = make_project(
        tmp_path,
        f"create table main.reads_file as select o.id, f.x from raw.orders o, read_csv('{tmp_path / 'outside.csv'}') f",
    )
    [model] = run(project).models
    assert model.skipped is not None and 'access' in model.skipped.lower()


def test_no_statement_can_attach_the_warehouse_again_with_writes(tmp_path: Path) -> None:
    """The sandbox allows the warehouse's file, so DETACH and a second ATTACH would write to it:
    every statement run is first checked to be one query that reads."""
    import hashlib

    from konstruct.analysis.conflict_data import SeedEngine

    path = tmp_path / 'w.duckdb'
    con = duckdb.connect(str(path))
    con.execute('create table orders as select 1 as id')
    con.close()
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    for engine in (DuckDBEngine(path), SeedEngine(path, tmp_path, {})):
        for statement in (
            f'DETACH {engine.database}',
            f"ATTACH '{path}' AS again",
            'CREATE TABLE w.main.planted AS SELECT 2',
            'SELECT 1; DETACH w',
        ):
            with pytest.raises(ValueError, match='only'):
                engine.run(statement)
        assert engine.run('SELECT count(*) FROM w.main.orders')[1] == [(1,)]
        engine.close()
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before
    assert not Path(f'{path}.wal').exists()


@pytest.mark.parametrize(
    ('dialect', 'sql', 'expected'),
    [
        pytest.param(
            'postgres', 'SELECT 7 / 2, -7 / 2, 7.0 / 2', (3, -3, 3.5), id='postgres divides integers'
        ),
        pytest.param(
            'postgres',
            "SELECT INTERVAL '1 day' / 2, (TIMESTAMP '2024-01-02' - TIMESTAMP '2024-01-01') / 2",
            (dt.timedelta(hours=12), dt.timedelta(hours=12)),
            id='an interval divided stays an interval',
        ),
        pytest.param(
            'postgres',
            "SELECT (CAST(x AS TIMESTAMP) - CAST(x AS TIMESTAMP) + INTERVAL '2 days') / 2 "
            "FROM (SELECT '2024-01-01' AS x) AS t",
            (dt.timedelta(days=1),),
            id='an interval made from columns',
        ),
        pytest.param('sqlite', 'SELECT 7 / 2, 1 / 0', (3, None), id='sqlite divides by zero to NULL'),
        pytest.param('duckdb', 'SELECT 7 / 2', (3.5,), id='duckdb divides to a fraction'),
    ],
)
def test_a_division_keeps_its_dialects_meaning_in_duckdb(
    dialect: str, sql: str, expected: tuple[Any, ...]
) -> None:
    """Translated to DuckDB, a division means what it means in the dialect it was written in: an
    integer by an integer gives an integer where the dialect says so, an interval stays an
    interval, and a division by zero gives NULL where the dialect's does."""
    translated, _ = rewrite(sql, {}, None, None, dialect, 'duckdb')
    assert duckdb.connect().execute(translated).fetchone() == expected, translated


def test_verify_and_the_effect_run_a_dialects_divisions_in_duckdb(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A model written for Postgres, whose divisions are of integers and of an interval, run in
    DuckDB by verify and by the data effect: both run it, with Postgres's meaning."""
    from tests.test_history import commit, git

    con = duckdb.connect(str(tmp_path / 'shop.duckdb'))
    con.execute('create schema raw')
    con.execute(
        "create table raw.orders as select i as id, i * 5 as amount, timestamp '2024-01-01' + "
        'to_days(i) as placed from range(1, 5) t(i)'
    )
    con.close()
    model = (
        'create table main.spans as select id, amount / {d} as part, '
        "(placed - timestamp '2024-01-01') / {d} as since from raw.orders\n"
    )
    git(tmp_path, 'init', '-q', '-b', 'main')
    (tmp_path / '.gitignore').write_text('konstruct-out/\n*.duckdb\n*.wal\n')
    (tmp_path / 'spans.sql').write_text(model.format(d=2))
    commit(tmp_path, 'Add spans', 'Ada', '2026-01-05T10:00:00+00:00')
    git(tmp_path, 'tag', 'v1')
    (tmp_path / 'spans.sql').write_text(model.format(d=4))
    commit(tmp_path, 'Quarter the spans', 'Ada', '2026-02-01T10:00:00+00:00')
    project = Project(tmp_path)
    project.build()
    monkeypatch.setattr(DuckDBEngine, 'read_dialect', property(lambda self: 'postgres'))
    checked = verify(project.graph, project.root, tmp_path / 'shop.duckdb')
    (spans,) = [m for m in checked.models if m.label.endswith('spans')]
    assert spans.skipped is None and spans.rows == 4
    notes = project.effect('v1')
    effects = {c.headline(): c.effect for c in notes.changes}
    part = effects['spans.part: formula changed']
    assert part is not None and part.skipped is None
    (column,) = part.columns
    assert (column.total_before, column.total_after) == (
        sum(i * 5 // 2 for i in range(1, 5)),
        sum(i * 5 // 4 for i in range(1, 5)),
    )
    since = effects['spans.since: formula changed']
    assert since is not None and since.skipped is None, since


def test_an_interval_not_written_as_one_is_divided_as_one_in_duckdb() -> None:
    """A division of what the SQL shows may be an interval (an aggregate, a coalesce or a subquery
    of a difference of times) keeps `/`; one of an interval column, which the SQL cannot show, is
    run again with `/` when DuckDB refuses `//` on it."""
    from konstruct.analysis.verify import _run

    con = duckdb.connect()
    con.execute(
        "create table t as select timestamp '2024-01-01' as s, timestamp '2024-01-02' as e, "
        "interval '1 day' as iv"
    )
    half = dt.timedelta(hours=12)
    for expression in (
        'avg(e - s) / 2',
        "coalesce(max(e - s), interval '0 hours') / 2",
        '(select max(e - s) from t) / 2',
        'max(iv) / 2',
    ):
        translated, _ = rewrite(f'select {expression} as x from t', {}, None, None, 'postgres', 'duckdb')
        assert _run(con, translated) == (['x'], [(half,)]), translated
    integers, _ = rewrite('select 7 / 2 as x', {}, None, None, 'postgres', 'duckdb')
    assert _run(con, integers) == (['x'], [(3,)])

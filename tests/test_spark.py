"""PySpark jobs: the SQL they pass to spark.sql, read without importing them."""

from __future__ import annotations

import textwrap
from pathlib import Path
from typing import Any

import pytest

from konstruct import Project
from konstruct.core.sql import analyse as real_analyse
from konstruct.engine import build
from konstruct.engine.config import ConfigError, load_config
from konstruct.inputs.spark import looks_like_spark_file, parse, without_session_catalog
from konstruct.interfaces.status import inspect

JOB = textwrap.dedent(
    '''\
    from pyspark.sql import SparkSession

    spark = SparkSession.builder.getOrCreate()
    DAILY = """
    insert overwrite table mart.daily
    select order_date, sum(amount) as revenue from raw.orders group by order_date
    """
    TARGET = "mart.extra"


    def build(session, limit):
        session.sql("create table if not exists " + "mart.customers as select id as customer_id, name from raw.people")
        spark.sql(DAILY)
        spark.sql(sqlQuery=f"insert into mart.flags select id, amount > 100 as big from raw.orders")
        spark.sql(f"select * from raw.orders where id = {limit}")
        spark.sql("create table " + TARGET + " as select 1 as x")
        frame.sql("not spark")
    '''
)


def test_the_sql_a_job_runs() -> None:
    job = parse(JOB, 'jobs/daily.py')
    assert [(s.line, s.sql.split()[0]) for s in job.statements] == [
        (12, 'create'),
        (13, 'insert'),
        (14, 'insert'),
        (16, 'create'),
    ]
    assert job.problems == ['jobs/daily.py:15: spark.sql with SQL built at run time is skipped']
    broken = parse('def broken(:\n', 'x.py').problems
    assert len(broken) == 1 and broken[0].startswith('x.py:1: not valid Python: ')


def test_names_bound_more_than_once_are_not_constants() -> None:
    text = textwrap.dedent(
        """\
        Q = "insert into a.t select 1 as x"
        Q2 = "insert into a.u select 1 as x"
        Q2 = Q2.replace("u", "v")
        ONCE = "insert into a.w select 1 as x"
        CAUGHT = "insert into a.c select 1 as x"
        try:
            pass
        except Exception as CAUGHT:
            pass

        def f(x):
            Q = f"insert into a.t select {x} as x"
            spark.sql(Q)

        spark.sql(Q2)
        spark.sql(ONCE)
        spark.sql(CAUGHT)
        """
    )
    job = parse(text, 'j.py')
    assert [s.sql for s in job.statements] == ['insert into a.w select 1 as x']
    assert job.problems == [
        'j.py:13: spark.sql with SQL built at run time is skipped',
        'j.py:15: spark.sql with SQL built at run time is skipped',
        'j.py:17: spark.sql with SQL built at run time is skipped',
    ]


def test_sql_formatted_with_keyword_arguments_is_skipped() -> None:
    job = parse('spark.sql("insert into mart.k select id from {t}", t="raw.orders")\n', 'k.py')
    assert job.statements == []
    assert job.problems == ['k.py:1: spark.sql formats its SQL with keyword arguments (t), so it is skipped']
    assert len(parse('spark.sql("select :x", args={"x": 1})\n', 'a.py').statements) == 1


def test_which_files_are_jobs_and_which_objects_are_sessions() -> None:
    assert looks_like_spark_file(JOB)
    assert looks_like_spark_file('# Databricks notebook source\ndf = spark.sql("select 1")\n')
    assert looks_like_spark_file('def run(spark):\n    spark.sql("select 1")\n')
    assert not looks_like_spark_file('import pandas\nframe.sql("x")\n')
    snowpark = 'from snowflake.snowpark import Session\nsession.sql("insert into a.b select 1 as x")\n'
    assert parse(snowpark, 's.py').statements == []


def test_the_session_catalogue_is_left_out() -> None:
    assert without_session_catalog(
        'insert into spark_catalog.mart.t select x from spark_catalog.raw.s', 'spark'
    ) == ('INSERT INTO mart.t SELECT x FROM raw.s')
    assert without_session_catalog('select 1', 'spark') == 'select 1'


def test_a_job_gives_its_tables_column_lineage(tmp_path: Path) -> None:
    (tmp_path / 'jobs').mkdir()
    (tmp_path / 'jobs' / 'daily.py').write_text(JOB)
    project = Project(tmp_path)
    graph = project.build(warehouses=False, run_dbt=False).graph
    assert [c.label for c in project.trace('mart.daily.revenue').columns] == ['orders.amount']
    assert [c.label for c in project.trace('mart.customers.customer_id').columns] == ['people.id']
    assert [c.label for c in project.trace('mart.flags.big').columns] == ['orders.amount']
    daily = next(n for n in graph.relations() if n.relation == 'mart.daily')
    assert daily.path == 'jobs/daily.py' and 'spark' in daily.origins
    assert 'spark: jobs/daily.py:15: spark.sql with SQL built at run time is skipped' in graph.warnings
    source = next(s for s in graph.meta['sources'] if s['input'] == 'spark')
    assert source == {
        'input': 'spark',
        'path': 'jobs/daily.py',
        'detail': 'writes mart.customers, mart.daily, mart.extra, mart.flags',
    }
    assert graph.meta['inputs']['spark_statements'] == 4
    assert inspect(tmp_path).spark_files == ['jobs/daily.py']


def test_both_spellings_of_a_table_are_one_table(tmp_path: Path) -> None:
    (tmp_path / 'job.py').write_text(
        'spark.sql("create table mart.a as select id, amount from spark_catalog.raw.orders")\n'
        'spark.sql("create table mart.b as select id, amount * 2 as doubled from raw.orders")\n'
    )
    project = Project(tmp_path)
    graph = project.build(warehouses=False, run_dbt=False).graph
    assert sorted(n.relation for n in graph.relations() if n.relation and 'orders' in n.relation) == [
        'raw.orders'
    ]
    assert not [w for w in graph.warnings if 'lineage failed' in w]
    assert [c.label for c in project.trace('mart.b.doubled').columns] == ['orders.amount']


def test_spark_paths_and_dialect_in_konstruct_toml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / 'jobs').mkdir()
    (tmp_path / 'jobs' / 'a.py').write_text('spark.sql("create table t.a as select x from t.src")\n')
    (tmp_path / 'other.py').write_text(JOB)
    (tmp_path / 'konstruct.toml').write_text('[spark]\npaths = ["jobs"]\ndialect = "databricks"\n')
    assert load_config(tmp_path).spark_dialect == 'databricks'
    dialects: list[Any] = []
    real = real_analyse

    def analyse(sql: str, **kwargs: Any) -> Any:
        dialects.append(kwargs.get('dialect'))
        return real(sql, **kwargs)

    monkeypatch.setattr(build, 'analyse', analyse)
    graph = Project(tmp_path).build(warehouses=False, run_dbt=False).graph
    assert [s['path'] for s in graph.meta['sources'] if s['input'] == 'spark'] == ['jobs/a.py']
    assert dialects == ['databricks']
    (tmp_path / 'konstruct.toml').write_text('[spark]\ndialect = "nonsense"\n')
    with pytest.raises(ConfigError, match=r"\[spark\] dialect 'nonsense' is not a SQL dialect"):
        load_config(tmp_path)


DATAFRAME_JOB = textwrap.dedent(
    """\
    import pyspark.sql.functions as F
    from pyspark.sql import Window

    orders = spark.table('raw.orders')
    people = spark.read.table('raw.people')
    w = Window.partitionBy('customer_id').orderBy(F.col('order_date').desc())
    daily = (
        orders.filter(F.col('status') == 'done')
        .withColumn('net', F.col('amount') * 0.9)
        .groupBy('order_date')
        .agg(F.sum('net').alias('revenue'))
    )
    daily.write.mode('overwrite').saveAsTable('mart.daily_df')
    ranked = (
        orders.join(people, orders['customer_id'] == people['id'], 'left')
        .select(people['name'], orders['amount'], F.row_number().over(w).alias('rn'))
    )
    ranked.write.saveAsTable('mart.ranked_df')
    """
)


def test_dataframe_code_gives_the_tables_it_writes_column_lineage(tmp_path: Path) -> None:
    (tmp_path / 'jobs').mkdir()
    (tmp_path / 'jobs' / 'df.py').write_text(DATAFRAME_JOB)
    project = Project(tmp_path)
    graph = project.build(warehouses=False, run_dbt=False).graph
    assert [c.label for c in project.trace('mart.daily_df.revenue').columns] == ['orders.amount']
    assert [c.label for c in project.trace('mart.ranked_df.name').columns] == ['people.name']
    assert not [w for w in graph.warnings if 'lineage failed' in w]
    assert graph.meta['inputs']['spark_statements'] == 2


def test_notebooks_and_pipelines_are_read(tmp_path: Path) -> None:
    (tmp_path / 'nb.py').write_text(
        '# Databricks notebook source\n'
        "df = spark.table('raw.orders')\n"
        '# COMMAND ----------\n'
        '# MAGIC %sql\n'
        '# MAGIC create table mart.sql_cell as select id, amount from raw.orders\n'
        '# COMMAND ----------\n'
        "df.select('id').write.saveAsTable('mart.py_cell')\n"
    )
    (tmp_path / 'pipe.sql').write_text(
        'CREATE OR REFRESH STREAMING TABLE bronze (CONSTRAINT has_id EXPECT (id IS NOT NULL) ON VIOLATION DROP ROW)\n'
        'AS SELECT id, amount FROM STREAM(LIVE.raw_events);\n'
    )
    (tmp_path / 'dlt_job.py').write_text(
        "import dlt\n@dlt.table\ndef silver():\n    return dlt.read('bronze').select('id')\n"
    )
    project = Project(tmp_path)
    graph = project.build(warehouses=False, run_dbt=False).graph
    assert [c.label for c in project.trace('mart.sql_cell.amount').columns] == ['orders.amount']
    assert [c.label for c in project.trace('mart.py_cell.id').columns] == ['orders.id']
    assert [c.label for c in project.trace('silver.id').columns] == ['bronze.id', 'raw_events.id']
    bronze = next(n for n in graph.relations() if n.relation == 'bronze')
    assert bronze.attrs['expectations'][0]['name'] == 'has_id'
    assert bronze.attrs['expectations'][0]['action'] == 'drop'
    assert not [w for w in graph.warnings if 'pipe.sql' in w and 'sql' in w.lower() and 'cannot' in w.lower()]


def test_a_bundle_ties_its_tasks_to_the_tables_their_notebooks_write(tmp_path: Path) -> None:
    (tmp_path / 'src').mkdir()
    (tmp_path / 'src' / 'load.py').write_text(
        "spark.table('raw.orders').select('id').write.saveAsTable('mart.loaded')\n"
    )
    (tmp_path / 'databricks.yml').write_text(
        textwrap.dedent(
            """\
            bundle:
              name: demo
            resources:
              jobs:
                nightly:
                  tasks:
                    - task_key: load
                      notebook_task:
                        notebook_path: ./src/load.py
                    - task_key: report
                      depends_on:
                        - task_key: load
                      notebook_task:
                        notebook_path: ./src/missing
            """
        )
    )
    graph = Project(tmp_path).build(warehouses=False, run_dbt=False).graph
    ids = {n.id for n in graph.nodes.values()}
    assert {'dag.nightly', 'task.nightly.load', 'task.nightly.report'} <= ids
    edges = {(e.source, e.target, e.kind) for e in graph.edges}
    assert ('dag.nightly', 'task.nightly.load', 'runs') in edges
    assert ('task.nightly.load', 'task.nightly.report', 'precedes') in edges
    assert any(s == 'task.nightly.load' and r == 'feeds' for s, _, r in edges)


def test_a_bundle_cannot_name_a_file_outside_the_project(tmp_path: Path) -> None:
    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / 'secret.py').write_text("spark.table('raw.secret').write.saveAsTable('leak.t')\n")
    project = tmp_path / 'project'
    (project / 'src').mkdir(parents=True)
    (project / 'src' / 'link.py').symlink_to(outside / 'secret.py')
    (project / 'databricks.yml').write_text(
        'resources:\n  jobs:\n    j:\n      tasks:\n'
        '        - task_key: up\n          notebook_task: {notebook_path: ../outside/secret.py}\n'
        '        - task_key: abs\n          notebook_task: {notebook_path: %s}\n' % (outside / 'secret.py')
    )
    graph = Project(project).build(warehouses=False, run_dbt=False).graph
    assert graph.node_for_relation('leak.t') is None
    assert {'task.j.up', 'task.j.abs'} <= set(graph.nodes)
    assert not [e for e in graph.edges if e.source in ('task.j.up', 'task.j.abs') and e.kind == 'feeds']


def test_a_bundle_that_is_not_yaml_is_a_warning(tmp_path: Path) -> None:
    (tmp_path / 'databricks.yml').write_text('resources: [\n')
    graph = Project(tmp_path).build(warehouses=False, run_dbt=False).graph
    assert any('databricks.yml' in w and 'cannot read' in w for w in graph.warnings)


def test_a_task_that_depends_on_a_task_that_is_not_declared_is_a_warning(tmp_path: Path) -> None:
    (tmp_path / 'databricks.yml').write_text(
        'resources:\n  jobs:\n    nightly:\n      tasks:\n'
        '        - task_key: load\n          depends_on:\n            - task_key: ghost\n'
        '          notebook_task: {notebook_path: ./nothing.py}\n'
        '  pipelines:\n    p:\n      libraries:\n        - notebook: {path: ./nothing.py}\n'
    )
    project = Project(tmp_path)
    graph = project.build(warehouses=False, run_dbt=False).graph
    assert any('ghost' in w and 'does not declare' in w for w in graph.warnings)
    assert not [e for e in graph.edges if e.kind == 'precedes']
    project.describe('task.nightly.load')


def test_a_pipeline_and_a_task_with_the_same_name_are_two_nodes(tmp_path: Path) -> None:
    (tmp_path / 'databricks.yml').write_text(
        'resources:\n  jobs:\n    pipeline:\n      tasks:\n'
        '        - task_key: x\n          notebook_task: {notebook_path: ./a.py}\n'
        '  pipelines:\n    x:\n      libraries:\n        - notebook: {path: ./b.py}\n'
    )
    graph = Project(tmp_path).build(warehouses=False, run_dbt=False).graph
    assert {'task.pipeline.x', 'task.pipeline.x:pipeline'} <= set(graph.nodes)
    assert graph.nodes['task.pipeline.x'].attrs['dag'] == 'pipeline'


def test_a_yaml_that_is_not_a_bundle_is_not_watched(tmp_path: Path) -> None:
    (tmp_path / 'ci.yml').write_text('resources:\n  tasks:\n    - name: build\n')
    (tmp_path / 'other.yml').write_text('tasks:\n  - task_key: a\n')
    graph = Project(tmp_path).build(warehouses=False, run_dbt=False).graph
    assert not [s for s in graph.meta.get('sources', []) if s.get('detail') == 'bundle']
    assert 'spark_bundles' not in graph.meta['inputs']


def test_a_table_a_sql_file_makes_is_known_to_the_job_that_reads_it(tmp_path: Path) -> None:
    (tmp_path / 'raw.sql').write_text(
        'create table raw.orders as select id, price, qty, amount from landing.orders;\n'
    )
    (tmp_path / 'job.py').write_text(
        'from pyspark.sql import functions as F\n'
        "df = spark.table('raw.orders')\n"
        "df = df.withColumn('amount', F.col('price') * F.col('qty'))\n"
        "df.write.saveAsTable('mart.wc')\n"
        "df.withColumnRenamed('id', 'order_id').write.saveAsTable('mart.ren')\n"
    )
    project = Project(tmp_path)
    project.build(warehouses=False, run_dbt=False)
    assert {c.label for c in project.trace('mart.wc.amount').columns} == {'orders.price', 'orders.qty'}
    assert {c.label for c in project.trace('mart.wc.id').columns} == {'orders.id'}
    assert {c.label for c in project.trace('mart.ren.order_id').columns} == {'orders.id'}


def test_a_temporary_view_belongs_to_the_file_that_made_it(tmp_path: Path) -> None:
    (tmp_path / 'raw.sql').write_text(
        'create table raw.secret as select id, v from l.s;\ncreate table raw.public as select id, v from l.p;\n'
    )
    (tmp_path / 'one.py').write_text(
        "spark.table('raw.secret').select('id', 'v').createOrReplaceTempView('staging')\n"
        "spark.sql('create table mart.one as select id, v from staging')\n"
    )
    (tmp_path / 'two.py').write_text(
        "spark.table('raw.public').select('id', 'v').createOrReplaceTempView('staging')\n"
        "spark.sql('create table mart.two as select id, v from staging')\n"
    )
    project = Project(tmp_path)
    graph = project.build(warehouses=False, run_dbt=False).graph
    one = {c.label for c in project.trace('mart.one.v').columns}
    two = {c.label for c in project.trace('mart.two.v').columns}
    assert 'secret.v' in one and 'public.v' not in one
    assert 'public.v' in two and 'secret.v' not in two
    assert graph.node_for_relation('staging') is None


def test_sql_under_a_dbt_project_is_not_a_pipeline(tmp_path: Path) -> None:
    (tmp_path / 'dbt_project.yml').write_text("name: p\nversion: '1.0'\nprofile: p\n")
    (tmp_path / 'models').mkdir()
    (tmp_path / 'models' / 'm.sql').write_text(
        '-- this model feeds the live table on the dashboard\nselect 1 as id\n'
    )
    (tmp_path / 'plain.sql').write_text(
        '-- Rebuild the streaming table of orders nightly\ncreate table mart.plain as select 1 as id;\n'
    )
    from konstruct.engine.config import discover_spark_files, load_config

    assert discover_spark_files(load_config(tmp_path)) == []


def test_a_change_feed_keeps_its_keys_and_history_columns(tmp_path: Path) -> None:
    (tmp_path / 'src.sql').write_text('create table src as select id, ts, op, v from raw.cdc;\n')
    (tmp_path / 'dlt_cdc.py').write_text(
        'import dlt\nfrom pyspark.sql.functions import col\n'
        "dlt.create_streaming_table('scd')\n"
        "dlt.apply_changes(target='scd', source='src', keys=['id'], sequence_by=col('ts'), "
        "except_column_list=['op'], stored_as_scd_type=2)\n"
    )
    project = Project(tmp_path)
    graph = project.build(warehouses=False, run_dbt=False).graph
    scd = next(n for n in graph.relations() if n.relation == 'scd')
    assert scd.attrs['change_feed']['keys'] == ['id']
    assert scd.attrs['change_feed']['sequence'] == 'ts'
    assert scd.attrs['change_feed']['scd_type'] == 2
    assert {c.label for c in project.trace('scd.__START_AT').columns} >= {'src.ts'}
    with pytest.raises(Exception, match=r'scd\.op'):
        project.trace('scd.op')


def test_a_write_by_position_and_a_delta_merge_record_tables_only(tmp_path: Path) -> None:
    (tmp_path / 'raw.sql').write_text('create table raw.o as select a, b from l.o;\n')
    (tmp_path / 'job.py').write_text(
        'from delta.tables import DeltaTable\n'
        "spark.table('raw.o').select('b').write.insertInto('mart.ii')\n"
        "DeltaTable.forName(spark, 'mart.dim').merge(spark.table('raw.o').alias('s'), 't.a = s.a')"
        '.whenMatchedUpdateAll().execute()\n'
    )
    project = Project(tmp_path)
    graph = project.build(warehouses=False, run_dbt=False).graph
    for table in ('mart.ii', 'mart.dim'):
        node = next(n for n in graph.relations() if n.relation == table)
        assert node.attrs['partial_lineage'] == 'by_position'
        assert any(e.kind == 'feeds' and e.target == node.id for e in graph.edges)
    assert not [e for e in graph.edges if e.kind == 'derived_from' and 'mart.ii' in e.source]
    assert any('insertInto' in w for w in graph.warnings)
    assert any('merge into mart.dim' in w for w in graph.warnings)


def test_a_view_two_files_define_is_a_warning(tmp_path: Path) -> None:
    (tmp_path / 'raw.sql').write_text(
        'create table raw.s as select id from l.s;\ncreate table raw.p as select id from l.p;\n'
    )
    (tmp_path / 'a.py').write_text(
        "import dlt\n@dlt.view\ndef staged():\n    return spark.table('raw.s').select('id')\n"
    )
    (tmp_path / 'b.py').write_text(
        "import dlt\n@dlt.view\ndef staged():\n    return spark.table('raw.p').select('id')\n"
    )
    graph = Project(tmp_path).build(warehouses=False, run_dbt=False).graph
    assert any('the view staged is defined in' in w for w in graph.warnings)


def test_a_notebook_shares_its_views_between_python_and_sql_cells(tmp_path: Path) -> None:
    (tmp_path / 'raw.sql').write_text('create table raw.one as select id, secret from l.one;\n')
    (tmp_path / 'nb.py').write_text(
        '# Databricks notebook source\n'
        "spark.table('raw.one').createOrReplaceTempView('staged')\n"
        '# COMMAND ----------\n'
        '# MAGIC %sql\n'
        '# MAGIC create table mart.s as select id, secret from staged\n'
    )
    project = Project(tmp_path)
    graph = project.build(warehouses=False, run_dbt=False).graph
    assert {c.label for c in project.trace('mart.s.secret').columns} == {'one.secret'}
    assert graph.node_for_relation('staged') is None


def test_discovery_leaves_other_files_alone(tmp_path: Path) -> None:
    (tmp_path / 'hub.py').write_text(
        'import dlt\n\n@dlt.resource\ndef rows():\n    yield 1\n\n'
        "pipeline = dlt.pipeline(pipeline_name='p')\npipeline.run(rows())\n"
    )
    (tmp_path / 'pandas.ipynb').write_text(
        '{"cells":[{"cell_type":"code","source":["import pandas as pd\\n"],"outputs":'
        '[{"data":{"image/png":"iVBORw0KGgodltYWdlIHNwYXJrLnNxbA=="}}]}]}'
    )
    from konstruct.engine.config import discover_spark_files

    assert discover_spark_files(load_config(tmp_path)) == []


def test_pipeline_sql_under_a_dbt_project_root_is_read(tmp_path: Path) -> None:
    (tmp_path / 'dbt_project.yml').write_text("name: p\nversion: '1.0'\nprofile: p\n")
    (tmp_path / 'models').mkdir()
    (tmp_path / 'models' / 'm.sql').write_text('-- this model feeds the live table\nselect 1 as id\n')
    (tmp_path / 'pipelines').mkdir()
    (tmp_path / 'pipelines' / 'p.sql').write_text(
        'CREATE OR REFRESH STREAMING TABLE bronze AS SELECT id FROM STREAM(raw.events);\n'
    )
    from konstruct.engine.config import discover_spark_files
    from konstruct.inputs.dbt import find_projects

    config = load_config(tmp_path)
    found = discover_spark_files(config, find_projects(config.root))
    assert [p.name for p in found] == ['p.sql']


def test_a_bundle_job_named_like_an_airflow_dag_is_its_own_node(tmp_path: Path) -> None:
    (tmp_path / 'dags').mkdir()
    (tmp_path / 'dags' / 'd.py').write_text(
        'from airflow import DAG\nfrom airflow.operators.empty import EmptyOperator\n'
        "with DAG('nightly') as dag:\n    EmptyOperator(task_id='load')\n"
    )
    (tmp_path / 'databricks.yml').write_text(
        'resources:\n  jobs:\n    nightly:\n      tasks:\n'
        '        - task_key: load\n          notebook_task: {notebook_path: ./nothing.py}\n'
    )
    graph = Project(tmp_path).build(warehouses=False, run_dbt=False).graph
    assert graph.nodes['dag.nightly'].origins == ['airflow']
    assert graph.nodes['dag.nightly:databricks'].origins == ['spark']
    assert graph.nodes['task.nightly:databricks.load'].origins == ['spark']

"""``konstruct redefine``: the meaning of a term changed once, every tool following, proved."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import duckdb
import pytest

from konstruct import Project, _core
from konstruct.analysis.redefine import RedefineError
from konstruct.interfaces.cli import main

FIXTURE = Path(__file__).parent / 'fixtures' / 'redefine_stack'
JAFFLE = Path(__file__).parent.parent / 'examples' / 'jaffle_shop'
NEW_WHERE = 'order_date >= current_date - 30'
TERM = 'active customers'

IDS = {
    'plain': 'table.redefine_stack.reporting.active_customers#active_customers',
    'dbt': 'model.redefine_stack.active_users_90d#active_users_90d',
    'looker': 'looker.view.orders#active_customers',
    'similar': 'table.redefine_stack.reporting.recent_orders#recent_orders',
}


def stack(tmp_path: Path, *, dbt: bool = True) -> Project:
    root = tmp_path / 'stack'
    shutil.copytree(FIXTURE, root)
    if not dbt:
        shutil.rmtree(root / 'models')
        (root / 'dbt_project.yml').unlink()
    project = Project(root)
    project.build(run_dbt=False, warehouses=False)
    return project


def by_id(result: Any) -> dict[str, dict[str, Any]]:
    return {i['id']: i for i in result.certificate['implementations']}


def git(root: Path, *args: str) -> None:
    subprocess.run(
        ['git', '-c', 'user.name=t', '-c', 'user.email=t@example.com', '-c', 'commit.gpgsign=false', *args],
        cwd=root,
        check=True,
        capture_output=True,
    )


def commit_all(root: Path, ignored: str = '') -> None:
    git(root, 'init', '-q')
    (root / '.gitignore').write_text('konstruct-out/\n' + ignored)
    git(root, 'add', '-A')
    git(root, 'commit', '-q', '-m', 'start')


def test_the_same_quantity_is_found_in_every_tool_and_under_every_name(tmp_path: Path) -> None:
    result = stack(tmp_path).redefine(TERM, where=NEW_WHERE)
    items = by_id(result)

    assert {k for k, v in items.items() if v['status'] == 'rewritten'} == {
        IDS['plain'],
        IDS['dbt'],
        IDS['looker'],
    }
    # The term's own filter in definitions.yml follows the meaning, and is proved to state it.
    assert result.certificate['definition']['status'] == 'rewritten'
    assert result.certificate['definition']['proof']['identical'] is True
    assert items[IDS['plain']]['language'] == 'airflow sql'
    assert items[IDS['dbt']]['language'] == 'jinja sql'
    assert items[IDS['looker']]['language'] == 'lookml'
    # Found by meaning alone, under a name the term does not have; the bound column is by binding.
    assert items[IDS['dbt']]['renamed'] is True
    assert items[IDS['dbt']]['how'] == 'meaning'
    assert items[IDS['looker']]['how'] == 'meaning'
    assert items[IDS['plain']]['how'] == 'binding and meaning'
    assert result.certificate['counts']['found_by_meaning'] == 1
    assert result.certificate['counts']['found'] == 3
    assert result.proved


def test_each_file_changes_only_at_the_span_of_its_condition(tmp_path: Path) -> None:
    project = stack(tmp_path)
    result = project.redefine(TERM, where=NEW_WHERE)
    root = project.root

    expected = {
        'dags/sql/active_customers.sql': (
            'WHERE order_date >= current_date - 90;',
            'WHERE order_date >= current_date - 30;',
        ),
        'models/active_users_90d.sql': (
            'where current_date - 90 <= o.order_date',
            'where o.order_date >= current_date - 30',  # the file's own alias, the new condition
        ),
        'looker/orders.view.lkml': (
            'CASE WHEN ${TABLE}.order_date >= current_date - 90 THEN',
            'CASE WHEN ${TABLE}.order_date >= current_date - 30 THEN',
        ),
        'definitions.yml': (
            '"orders.order_date >= current_date - 90"',
            '"orders.order_date >= current_date - 30"',
        ),
    }
    assert set(result.files) == set(expected)
    for path, (old, new) in expected.items():
        original = (root / path).read_bytes().decode()
        assert original.count(old) == 1
        assert result.files[path] == original.replace(old, new), path
    # Jinja, the other statement, the comments and every other byte are as they were.
    assert "{{ config(materialized='table') }}" in result.files['models/active_users_90d.sql']
    assert "{{ source('raw', 'orders') }}" in result.files['models/active_users_90d.sql']
    assert result.files['dags/sql/active_customers.sql'].startswith('-- Customers with an order')
    assert 'dags/sql/recent_orders.sql' not in result.files
    assert result.certificate['outside'] == {'identical': True, 'files': 4}


def test_each_rewrite_is_proved_to_compute_the_new_definition(tmp_path: Path) -> None:
    result = stack(tmp_path).redefine(TERM, where=NEW_WHERE)
    items = by_id(result)
    for key in ('plain', 'dbt', 'looker'):
        proof = items[IDS[key]]['proof']
        assert proof['identical'] is True, key
        assert proof['found'] == proof['expected']
    assert '30' in items[IDS['plain']]['proof']['found']
    assert '90' not in items[IDS['plain']]['proof']['found']
    assert result.certificate['verdict'] == 'proved'
    assert result.certificate['problems'] == []


def test_the_downstream_columns_that_change_are_listed_with_the_exposures(tmp_path: Path) -> None:
    result = stack(tmp_path).redefine(TERM, where=NEW_WHERE)
    downstream = result.certificate['downstream']
    assert {c['id'] for c in downstream['changed']} == {IDS['plain'], IDS['dbt']}
    assert downstream['unexpected'] == []
    # The similar column, the source columns and nothing else were checked and did not move.
    assert downstream['unchanged'] == 3
    assert [e['id'] for e in downstream['exposures']] == ['looker.view.orders']
    assert result.certificate['counts']['columns_unchanged'] == 3


def test_a_similar_column_is_reported_and_left_alone(tmp_path: Path) -> None:
    result = stack(tmp_path).redefine(TERM, where=NEW_WHERE)
    similar = by_id(result)[IDS['similar']]
    assert similar['status'] == 'similar'
    assert similar['path'] == 'dags/sql/recent_orders.sql'
    assert similar['line'] == 5
    assert similar['edits'] == []
    assert result.certificate['counts']['similar_not_changed'] == 1
    assert 'dags/sql/recent_orders.sql' not in result.diff
    assert 'similar, not changed' in str(result)


def test_a_condition_that_differs_is_not_the_term_and_is_not_touched(tmp_path: Path) -> None:
    project = stack(tmp_path)
    other = project.root / 'dags' / 'sql' / 'active_60.sql'
    other.write_text(
        'CREATE OR REPLACE TABLE reporting.active_60 AS\n'
        'SELECT COUNT(DISTINCT customer_id) AS active_60\n'
        'FROM raw.orders\nWHERE order_date >= current_date - 60;\n'
    )
    dag = project.root / 'dags' / 'customer_dag.py'
    dag.write_text(
        dag.read_text()
        + "    sixty = SQLExecuteQueryOperator(task_id='build_active_60', conn_id='warehouse', sql='sql/active_60.sql')\n"
    )
    project.build(run_dbt=False, warehouses=False)
    result = project.redefine(TERM, where=NEW_WHERE)
    assert 'reporting.active_60' not in json.dumps(result.certificate['implementations'])
    assert 'active_60' not in ' '.join(result.files)


def test_the_stack_computes_the_new_numbers_in_duckdb(tmp_path: Path) -> None:
    project = stack(tmp_path)
    result = project.redefine(TERM, where=NEW_WHERE)
    root = project.root

    def run(read: Any) -> tuple[int, int, int, int]:
        con = duckdb.connect()
        con.execute('create schema raw; create schema reporting')
        con.execute('create table raw.orders(order_id int, customer_id int, order_date date)')
        for order_id, (customer, days) in enumerate([(1, 5), (2, 40), (3, 85), (4, 200), (1, 100)]):
            con.execute(f'insert into raw.orders values ({order_id}, {customer}, current_date - {days})')
        con.execute(read('dags/sql/active_customers.sql'))
        con.execute(read('dags/sql/recent_orders.sql'))
        model = re.sub(r'\{\{\s*config\(.*?\)\s*\}\}', '', read('models/active_users_90d.sql'))
        model = model.replace("{{ source('raw', 'orders') }}", 'raw.orders')
        dbt_value = con.execute(model).fetchone()
        measure = re.search(
            r'measure: active_customers \{.*?sql:\s*(.*?)\s*;;', read('looker/orders.view.lkml'), re.S
        )
        assert measure is not None
        active = con.execute('select active_customers from reporting.active_customers').fetchone()
        recent = con.execute('select recent_orders from reporting.recent_orders').fetchone()
        # The measure is count_distinct of its sql: run as LookML would, with ${TABLE} the table.
        looker_value = con.execute(
            f'select count(distinct {measure.group(1).replace("${TABLE}.", "")}) from raw.orders'
        ).fetchone()
        assert active and recent and dbt_value and looker_value
        return active[0], dbt_value[0], looker_value[0], recent[0]

    before = run(lambda p: (root / p).read_text())
    after = run(lambda p: result.files.get(p, (root / p).read_text()))
    # Customers 1, 2 and 3 ordered in the last 90 days; only customer 1 in the last 30.
    assert before == (3, 3, 3, 3)
    # The three implementations agree on the new number, and the similar one did not move.
    assert after == (1, 1, 1, 3)


def test_the_plan_works_without_dbt(tmp_path: Path) -> None:
    project = stack(tmp_path, dbt=False)
    result = project.redefine(TERM, where=NEW_WHERE)
    items = by_id(result)
    rewritten = {k for k, v in items.items() if v['status'] == 'rewritten'}
    assert rewritten == {'table.reporting.active_customers#active_customers', IDS['looker']}
    assert result.proved
    assert set(result.files) == {
        'dags/sql/active_customers.sql',
        'looker/orders.view.lkml',
        'definitions.yml',
    }


def test_sql_in_an_airflow_string_is_rewritten_inside_its_quotes(tmp_path: Path) -> None:
    root = tmp_path / 'inline'
    (root / 'dags').mkdir(parents=True)
    dag = (
        'from airflow.providers.common.sql.operators.sql import SQLExecuteQueryOperator\n'
        'from airflow.sdk import DAG\n\n'
        "with DAG(dag_id='inline', schedule='@daily') as dag:\n"
        '    one = SQLExecuteQueryOperator(\n'
        "        task_id='one',\n"
        "        conn_id='w',\n"
        "        sql='CREATE TABLE reporting.active AS SELECT COUNT(DISTINCT customer_id) AS active "
        "FROM raw.orders WHERE order_date >= current_date - 90',\n"
        '    )\n'
    )
    (root / 'dags' / 'inline.py').write_text(dag)
    (root / 'definitions.yml').write_text(
        'version: 1\nterms:\n  - name: Active\n    kind: measure\n    definition: Recent buyers.\n'
        '    columns: [active.active]\n    filters: ["orders.order_date >= current_date - 90"]\n'
    )
    project = Project(root)
    project.build(run_dbt=False, warehouses=False)
    result = project.redefine('active', where=NEW_WHERE)
    assert result.proved, str(result)
    assert result.files['dags/inline.py'] == dag.replace('current_date - 90', 'current_date - 30')
    assert "+        sql='CREATE TABLE" in result.diff


def test_a_condition_built_with_jinja_is_reported_not_rewritten(tmp_path: Path) -> None:
    project = stack(tmp_path)
    model = project.root / 'models' / 'active_users_90d.sql'
    model.write_text(model.read_text().replace('current_date - 90', "current_date - {{ var('days', 90) }}"))
    project.build(run_dbt=False, warehouses=False)
    result = project.redefine(TERM, where=NEW_WHERE)
    # Found, since it computes the term, and left as it is: Jinja is not rewritten.
    found = by_id(result)[IDS['dbt']]
    assert found['status'] == 'found'
    assert found['reason'] == 'the condition is built with Jinja at models/active_users_90d.sql:7'
    assert 'models/active_users_90d.sql' not in result.files
    assert result.proved


def test_a_formula_change_on_jaffle_shop_rewrites_the_aggregate_and_proves_it(tmp_path: Path) -> None:
    root = tmp_path / 'jaffle'
    shutil.copytree(JAFFLE, root, ignore=shutil.ignore_patterns('konstruct-out', 'target', '*.duckdb'))
    payments = root / 'models' / 'staging' / 'stg_payments.sql'
    # Refunds, for the test: the coupons, so that the formula has a column to subtract.
    payments.write_text(
        payments.read_text().replace(
            '        amount / 100 as amount\n',
            "        amount / 100 as amount,\n        case when payment_method = 'coupon' then amount / 100 else 0 end as refunds\n",
        )
    )
    project = Project(root)
    project.build(run_dbt=False, warehouses=False)
    result = project.redefine('order amount', formula='sum(amount) - sum(refunds)')
    items = by_id(result)
    assert items['model.jaffle_shop.orders#amount']['status'] == 'rewritten'
    assert items['model.jaffle_shop.orders#amount']['proof']['identical'] is True
    assert result.files['models/orders.sql'] == (root / 'models' / 'orders.sql').read_text().replace(
        'sum(amount) as total_amount', 'sum(amount) - sum(refunds) as total_amount'
    )
    # The same expression over other rows is not this term's: reported, not changed.
    similar = {k for k, v in items.items() if v['status'] == 'similar'}
    assert similar == {
        'model.jaffle_shop.customers#customer_lifetime_value',
        'model.jaffle_shop.finance_orders#order_value',
    }
    assert result.certificate['downstream']['unexpected'] == []
    assert result.proved


def test_a_rewrite_that_does_not_compute_the_new_definition_is_not_proved(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / 'jaffle'
    shutil.copytree(JAFFLE, root, ignore=shutil.ignore_patterns('konstruct-out', 'target', '*.duckdb'))
    project = Project(root)
    project.build(run_dbt=False, warehouses=False)
    # `nonexistent` is no column: the edit is made, the project is rebuilt, and the proof fails.
    result = project.redefine('order amount', formula='sum(amount) - sum(nonexistent)')
    assert not result.proved
    assert result.certificate['verdict'] == 'not proved'
    proof = by_id(result)['model.jaffle_shop.orders#amount']['proof']
    assert proof['identical'] is False
    assert proof['witness']
    code = main(
        [
            '--no-color',
            'redefine',
            'order amount',
            '--formula',
            'sum(amount) - sum(nonexistent)',
            '-C',
            str(root),
            '--apply',
        ]
    )
    assert code == 1
    assert 'not applied' in capsys.readouterr().err
    assert 'nonexistent' not in (root / 'models' / 'orders.sql').read_text()


def test_apply_writes_the_files_on_a_clean_tree_and_refuses_a_dirty_one(tmp_path: Path) -> None:
    project = stack(tmp_path)
    root = project.root
    commit_all(root)
    result = project.redefine(TERM, where=NEW_WHERE)
    (root / 'dags' / 'customer_dag.py').write_text(
        '# edited\n' + (root / 'dags' / 'customer_dag.py').read_text()
    )
    with pytest.raises(RedefineError, match='uncommitted'):
        result.apply()
    assert 'current_date - 90' in (root / 'dags' / 'sql' / 'active_customers.sql').read_text()
    git(root, 'checkout', '--', 'dags/customer_dag.py')
    written = result.apply()
    assert sorted(written) == sorted(result.files)
    assert (root / 'dags' / 'sql' / 'active_customers.sql').read_text() == result.files[
        'dags/sql/active_customers.sql'
    ]
    # Rebuilt after the change, the term has one definition: nothing is left to redefine.
    again = project.redefine(TERM, where=NEW_WHERE)
    assert again.certificate['verdict'] == 'nothing changed' or again.files == {}


def test_apply_outside_git_is_refused(tmp_path: Path) -> None:
    result = stack(tmp_path).redefine(TERM, where=NEW_WHERE)
    with pytest.raises(RedefineError, match='git'):
        result.apply()


def test_the_command_writes_a_patch_and_a_certificate(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    project = stack(tmp_path)
    patch = tmp_path / 'redefine.diff'
    code = main(
        [
            '--no-color',
            'redefine',
            TERM,
            '--where',
            NEW_WHERE,
            '-C',
            str(project.root),
            '--patch',
            str(patch),
            '--no-build',
        ]
    )
    out = capsys.readouterr().out
    assert code == 0
    assert 'verdict  proved' in out
    assert 'found by meaning, under another name' in out
    assert patch.read_text().startswith(
        '--- a/dags/sql/active_customers.sql\n+++ b/dags/sql/active_customers.sql\n'
    )
    # The patch applies, as a patch of the tracked files.
    commit_all(project.root)
    git(project.root, 'apply', '--check', str(patch))

    code = main(
        [
            '--no-color',
            'redefine',
            TERM,
            '--where',
            NEW_WHERE,
            '-C',
            str(project.root),
            '--json',
            '--no-build',
        ]
    )
    data = json.loads(capsys.readouterr().out)
    assert code == 0
    assert data['verdict'] == 'proved'
    assert data['format_version'] == 1
    assert data['diff'].startswith('--- a/')


def test_the_command_needs_one_new_meaning_and_a_known_term(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    project = stack(tmp_path)
    assert main(['--no-color', 'redefine', TERM, '-C', str(project.root)]) == 2
    capsys.readouterr()
    with pytest.raises(RedefineError, match='not a term'):
        project.redefine('no such thing', where=NEW_WHERE)
    with pytest.raises(RedefineError, match='one of the two'):
        project.redefine(TERM, where=NEW_WHERE, formula='count(*)')


def test_the_core_refuses_an_edit_that_is_not_what_it_says() -> None:
    with pytest.raises(ValueError, match='expected'):
        _core.redefine_apply(
            json.dumps({'f.sql': 'select 1'}),
            json.dumps([{'path': 'f.sql', 'start': 7, 'end': 8, 'old': '2', 'new': '3'}]),
        )
    done = json.loads(
        _core.redefine_apply(
            json.dumps({'f.sql': 'select 1\n'}),
            json.dumps([{'path': 'f.sql', 'start': 7, 'end': 8, 'old': '1', 'new': '3'}]),
        )
    )
    assert done['files'] == {'f.sql': 'select 3\n'}


# What the review of the first version found: each of these failed before it was fixed.

ACTIVE = (
    'CREATE OR REPLACE TABLE reporting.{table} AS\n'
    'SELECT\n    COUNT(DISTINCT customer_id) AS {alias}\n'
    'FROM raw.orders\nWHERE order_date >= current_date - 90;\n'
)


def dag(*tasks: tuple[str, str]) -> str:
    lines = [
        'from airflow.providers.common.sql.operators.sql import SQLExecuteQueryOperator',
        'from airflow.sdk import DAG',
        '',
        "with DAG(dag_id='marts', schedule='@daily') as dag:",
    ]
    for task_id, path in tasks:
        lines += [
            f'    {task_id} = SQLExecuteQueryOperator(',
            f"        task_id='{task_id}', conn_id='w', sql='{path}',",
            '    )',
        ]
    return '\n'.join(lines) + '\n'


def mini(
    tmp_path: Path,
    files: dict[str, str],
    columns: str = 'active_customers.active_customers',
    filters: str = 'orders.order_date >= current_date - 90',
) -> Project:
    root = tmp_path / 'mini'
    for path, text in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text)
    (root / 'definitions.yml').write_text(
        'version: 1\nterms:\n  - name: Active\n    kind: measure\n    definition: Recent buyers.\n'
        f'    columns: [{columns}]\n    filters: ["{filters}"]\n'
    )
    project = Project(root)
    project.build(run_dbt=False, warehouses=False)
    return project


def two_marts(tmp_path: Path) -> Project:
    return mini(
        tmp_path,
        {
            'dags/marts.py': dag(('one', 'sql/active.sql'), ('two', 'sql/other.sql')),
            'dags/sql/active.sql': ACTIVE.format(table='active_customers', alias='active_customers'),
            'dags/sql/other.sql': ACTIVE.format(table='other', alias='other'),
        },
    )


def test_a_file_outside_the_project_is_never_planned_proved_or_written(tmp_path: Path) -> None:
    project = two_marts(tmp_path)
    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / 'other.sql').write_text(ACTIVE.format(table='other', alias='other'))
    # A graph built elsewhere (`--graph`), or by a reader that was lenient, names a path that leaves
    # the project.
    graph = project.graph_path
    graph.write_text(graph.read_text().replace('dags/sql/other.sql', '../outside/other.sql'))
    before = {p: p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}
    result = Project(project.root).redefine('active', where=NEW_WHERE)
    assert all(not path.startswith('..') and not Path(path).is_absolute() for path in result.files)
    assert (outside / 'other.sql').read_text() == ACTIVE.format(table='other', alias='other')
    assert {p: p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()} == before
    other = by_id(result)['table.reporting.other#other']
    assert other['status'] == 'found'
    assert 'outside the project' in other['reason']


def test_a_linked_sql_file_is_reported_and_never_written_through(tmp_path: Path) -> None:
    project = two_marts(tmp_path)
    shared = tmp_path / 'shared.sql'
    shared.write_text(ACTIVE.format(table='other', alias='other'))
    linked = project.root / 'dags' / 'sql' / 'other.sql'
    linked.unlink()
    linked.symlink_to(shared)
    result = Project(project.root).redefine('active', where=NEW_WHERE)
    assert 'dags/sql/other.sql' not in result.files
    assert shared.read_text() == ACTIVE.format(table='other', alias='other')
    assert linked.is_symlink()
    other = by_id(result)['table.reporting.other#other']
    assert other['status'] == 'found'
    assert 'link' in other['reason']


def test_a_term_that_is_not_an_aggregate_is_refused_not_proved_vacuously(tmp_path: Path) -> None:
    project = mini(
        tmp_path,
        {
            'dags/marts.py': dag(('one', 'sql/segments.sql')),
            'dags/sql/segments.sql': (
                'CREATE TABLE reporting.segments AS\n'
                "SELECT CASE WHEN tier = 'gold' THEN 'g' END AS segment\n"
                'FROM raw.customers\nWHERE active;\n'
            ),
        },
        columns='segments.segment',
    )
    with pytest.raises(RedefineError, match='aggregate'):
        project.redefine('active', formula="CASE WHEN tier = 'silver' THEN 's' END")


def test_a_condition_in_another_select_than_the_aggregate_is_not_rewritten(tmp_path: Path) -> None:
    project = mini(
        tmp_path,
        {
            'dags/marts.py': dag(('one', 'sql/active.sql')),
            'dags/sql/active.sql': (
                'CREATE TABLE reporting.active_customers AS\n'
                'WITH recent AS (\n  SELECT customer_id FROM raw.orders\n'
                '  WHERE order_date >= current_date - 90\n)\n'
                'SELECT COUNT(DISTINCT customer_id) AS active_customers FROM recent;\n'
            ),
        },
    )
    result = project.redefine('active', where=NEW_WHERE)
    item = by_id(result)['table.reporting.active_customers#active_customers']
    assert item['status'] == 'found'
    assert 'another select' in item['reason']
    assert 'dags/sql/active.sql' not in result.files


def test_two_implementations_under_one_where_share_the_edit(tmp_path: Path) -> None:
    project = mini(
        tmp_path,
        {
            'dags/marts.py': dag(('one', 'sql/active.sql')),
            'dags/sql/active.sql': (
                'CREATE TABLE reporting.active_customers AS\nSELECT\n'
                '    COUNT(DISTINCT customer_id) AS active_customers,\n'
                '    COUNT(DISTINCT customer_id) AS active_users\n'
                'FROM raw.orders\nWHERE order_date >= current_date - 90;\n'
            ),
        },
    )
    result = project.redefine('active', where=NEW_WHERE)
    assert result.proved, str(result)
    assert result.files['dags/sql/active.sql'].count('current_date - 30') == 1
    assert len([i for i in result.certificate['implementations'] if i['status'] == 'rewritten']) == 2


def test_a_condition_is_not_given_a_table_it_may_not_belong_to(tmp_path: Path) -> None:
    sql = (
        'CREATE TABLE reporting.active_customers AS\n'
        'SELECT COUNT(DISTINCT o.customer_id) AS active_customers\n'
        'FROM raw.orders o JOIN raw.customers c ON c.id = o.customer_id\n'
        'WHERE o.order_date >= current_date - 90;\n'
    )
    files = {'dags/marts.py': dag(('one', 'sql/active.sql')), 'dags/sql/active.sql': sql}
    project = mini(tmp_path, files)
    # `tier` could be either table's column, so it is not written as the first table's.
    result = project.redefine('active', where="order_date >= current_date - 90 AND tier = 'gold'")
    item = by_id(result)['table.reporting.active_customers#active_customers']
    assert item['status'] == 'found'
    assert 'tier' in item['reason']
    assert 'dags/sql/active.sql' not in result.files
    # Said with its table's name, it is written with the file's alias for it.
    result = project.redefine('active', where="order_date >= current_date - 90 AND customers.tier = 'gold'")
    assert result.proved, str(result)
    assert "AND c.tier = 'gold'" in result.files['dags/sql/active.sql']


def test_an_aggregate_that_keeps_null_rows_is_not_read_as_a_filtered_one(tmp_path: Path) -> None:
    project = mini(
        tmp_path,
        {
            'dags/marts.py': dag(('one', 'sql/buyers.sql')),
            'dags/sql/buyers.sql': (
                'CREATE TABLE reporting.buyers AS\n'
                'SELECT ARRAY_AGG(customer_id) AS buyers FROM raw.orders\n'
                'WHERE order_date >= current_date - 90;\n'
            ),
        },
        columns='buyers.buyers',
    )
    with pytest.raises(RedefineError, match='NULL'):
        project.redefine('active', where=NEW_WHERE)


def test_a_new_condition_with_or_is_grouped_where_it_is_spliced(tmp_path: Path) -> None:
    project = stack(tmp_path)
    result = project.redefine(TERM, where='order_date >= current_date - 30 OR vip')
    assert 'WHERE (order_date >= current_date - 30 OR vip);' in result.files['dags/sql/active_customers.sql']
    assert result.proved, str(result)


def test_apply_refuses_what_changed_since_the_plan_and_does_not_revert_it(tmp_path: Path) -> None:
    project = stack(tmp_path)
    root = project.root
    commit_all(root)
    result = project.redefine(TERM, where=NEW_WHERE)
    path = root / 'dags' / 'sql' / 'active_customers.sql'
    path.write_text('-- a later change\n' + path.read_text())
    git(root, 'commit', '-q', '-am', 'later')
    with pytest.raises(RedefineError, match='changed since'):
        result.apply()
    assert path.read_text().startswith('-- a later change\n')
    assert 'current_date - 90' in path.read_text()


def test_apply_refuses_a_file_git_ignores_or_does_not_track(tmp_path: Path) -> None:
    project = stack(tmp_path)
    root = project.root
    commit_all(root, 'looker/\n')
    result = project.redefine(TERM, where=NEW_WHERE)
    before = (root / 'looker' / 'orders.view.lkml').read_bytes()
    with pytest.raises(RedefineError, match='tracked'):
        result.apply()
    assert (root / 'looker' / 'orders.view.lkml').read_bytes() == before


def test_apply_refuses_a_certificate_that_is_not_proved(tmp_path: Path) -> None:
    root = tmp_path / 'jaffle'
    shutil.copytree(JAFFLE, root, ignore=shutil.ignore_patterns('konstruct-out', 'target', '*.duckdb'))
    project = Project(root)
    project.build(run_dbt=False, warehouses=False)
    commit_all(root)
    result = project.redefine('order amount', formula='sum(amount) - sum(nonexistent)')
    with pytest.raises(RedefineError, match='not proved'):
        result.apply()


def test_the_patch_of_a_certificate_that_is_not_proved_is_not_written(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / 'jaffle'
    shutil.copytree(JAFFLE, root, ignore=shutil.ignore_patterns('konstruct-out', 'target', '*.duckdb'))
    Project(root).build(run_dbt=False, warehouses=False)
    patch = tmp_path / 'bad.diff'
    args = ['--no-color', 'redefine', 'order amount', '--formula', 'sum(amount) - sum(nonexistent)']
    code = main([*args, '-C', str(root), '--patch', str(patch), '--no-build'])
    out = capsys.readouterr()
    assert code == 1
    assert not patch.exists()
    assert 'git apply' not in out.out
    assert 'not proved' in out.out + out.err


def test_sql_that_dialects_read_differently_is_reported_not_cut() -> None:
    for sql in (
        "select 1 from t where a = 'it\\' and b = 1 and c = '\\''",
        'select 1 from t where a = 1 # and b = 2\n and c = 3',
        'select $$ where a = 1 $$ as s from t where b = 1',
    ):
        kinds = {s['kind'] for s in json.loads(_core.redefine_sites('sql', sql))}
        assert kinds == {'unsafe'}, sql
    plain = json.loads(_core.redefine_sites('sql', "select 1 from t where a = 'x\\y' and b = 1"))
    assert [s['text'] for s in plain] == ["a = 'x\\y'", 'b = 1']


def test_an_unterminated_python_string_is_left_alone() -> None:
    assert json.loads(_core.redefine_sites('python', "x = 'café")) == []
    assert json.loads(_core.redefine_sites('python', "x = 'select 1 from t where a = 1")) == []


TMDL = (
    'table Orders\n'
    "\tmeasure 'Active customers' = CALCULATE(DISTINCTCOUNTNOBLANK(Orders[Customer ID]), "
    'Orders[Order Date] >= TODAY() - 90)\n'
    '\t\tformatString: 0\n\n'
    "\tmeasure 'Distinct buyers' = CALCULATE(DISTINCTCOUNT(Orders[Customer ID]), "
    'Orders[Order Date] >= TODAY() - 90)\n\n'
    "\tmeasure 'Revenue' = SUM(Orders[Customer ID])\n\n"
    "\tcolumn 'Customer ID'\n\t\tsourceColumn: customer_id\n\n"
    "\tcolumn 'Order Date'\n\t\tsourceColumn: order_date\n\n"
    '\tcolumn Status\n\t\tsourceColumn: status\n\n'
    '\tcolumn Amount\n\t\tsourceColumn: amount\n\n'
    '\tpartition Orders = m\n\t\tmode: import\n\t\tsource =\n'
    '\t\t\t\tlet\n\t\t\t\t\tSource = Sql.Database("(local)", "analytics"),\n'
    '\t\t\t\t\torders = Source{[Schema="raw",Item="orders"]}[Data]\n'
    '\t\t\t\tin\n\t\t\t\t\torders\n'
)
MODEL = 'reports/Sales.SemanticModel/definition/tables/Orders.tmdl'


def powerbi_stack(tmp_path: Path, tmdl: str = TMDL) -> Project:
    return mini(
        tmp_path,
        {
            'dags/marts.py': dag(('one', 'sql/active.sql')),
            'dags/sql/active.sql': ACTIVE.format(table='active_customers', alias='active_customers'),
            MODEL: tmdl,
        },
    )


def test_a_power_bi_measure_is_found_and_never_rewritten(tmp_path: Path) -> None:
    result = powerbi_stack(tmp_path).redefine('active', where=NEW_WHERE)
    measure = by_id(result)['powerbi.table.Sales.Orders#Active customers']
    assert measure['status'] == 'found'
    assert measure['language'] == 'dax'
    assert measure['how'] == 'meaning'
    assert measure['line'] == 2
    assert 'Orders[Order Date] >= TODAY() - 30' in measure['reason']
    assert 'could not be proved' in measure['reason']
    assert MODEL not in result.files
    assert measure['edits'] == []


@pytest.mark.parametrize(
    'where',
    [
        "order_date >= current_date - 30 AND status <> 'void'",
        'order_date >= current_date - 30 AND amount <= 100',
        "order_date >= current_date - 30 AND status = 'paid'",
        'order_date >= current_date - 30',
    ],
)
def test_a_dax_rewrite_is_never_proved_from_our_own_translation(tmp_path: Path, where: str) -> None:
    # In DAX a blank is not NULL (`<>` and `<=` keep it), `=` on text ignores case, and a filter
    # added to CALCULATE replaces the report's filters on its column: none is the SQL it reads as.
    result = powerbi_stack(tmp_path).redefine('active', where=where)
    measure = by_id(result)['powerbi.table.Sales.Orders#Active customers']
    assert measure['status'] == 'found'
    assert measure['proof'] is None
    assert MODEL not in result.files


def test_a_dax_measure_that_cannot_be_read_is_listed_with_its_file_and_line(tmp_path: Path) -> None:
    result = powerbi_stack(tmp_path).redefine('active', where=NEW_WHERE)
    (unread,) = result.certificate['searched']['not_read']
    assert unread['id'] == 'powerbi.table.Sales.Orders#Distinct buyers'
    assert (unread['path'], unread['line']) == (MODEL, 5)
    assert 'DISTINCTCOUNT' in unread['reason']
    assert f'{MODEL}:5' in str(result)
    assert result.certificate['counts']['not_read'] == 1


def test_a_dax_filter_that_is_not_a_column_and_a_value_is_found_not_rewritable(tmp_path: Path) -> None:
    project = powerbi_stack(tmp_path)
    result = project.redefine('active', where='order_date >= current_date - 30 OR customer_id = 1')
    measure = by_id(result)['powerbi.table.Sales.Orders#Active customers']
    assert measure['status'] == 'found'
    assert 'DAX' in measure['reason']
    assert MODEL not in result.files


LOOKML = (
    'view: orders {{\n  sql_table_name: raw.orders ;;\n\n'
    '  dimension: customer {{\n    sql: ${{TABLE}}.customer_id ;;\n  }}\n\n'
    '  dimension: status {{\n    sql: ${{TABLE}}.status ;;\n  }}\n\n'
    '{measures}}}\n'
)


def lookml_stack(tmp_path: Path, measures: str, **kwargs: str) -> Project:
    return mini(
        tmp_path,
        {
            'dags/marts.py': dag(('one', 'sql/active.sql')),
            'dags/sql/active.sql': ACTIVE.format(table='active_customers', alias='active_customers'),
            'looker/orders.view.lkml': LOOKML.format(measures=measures),
        },
        **kwargs,
    )


def test_a_lookml_measure_that_names_a_field_is_read_through_it(tmp_path: Path) -> None:
    measure = (
        '  measure: active {\n    type: count_distinct\n'
        '    sql: CASE WHEN ${TABLE}.order_date >= current_date - 90 THEN ${customer} END ;;\n  }\n'
    )
    result = lookml_stack(tmp_path, measure).redefine('active', where=NEW_WHERE)
    item = by_id(result)['looker.view.orders#active']
    assert item['status'] == 'rewritten'
    assert result.proved, str(result)
    assert 'THEN ${customer} END' in result.files['looker/orders.view.lkml']
    assert 'current_date - 30' in result.files['looker/orders.view.lkml']


def test_a_lookml_measure_that_names_a_field_it_cannot_read_is_listed_not_proved_away(
    tmp_path: Path,
) -> None:
    measure = (
        '  measure: active {\n    type: count_distinct\n'
        '    sql: CASE WHEN ${TABLE}.order_date >= current_date - 90 THEN ${other.customer_id} END ;;\n'
        '  }\n'
    )
    result = lookml_stack(tmp_path, measure).redefine('active', where=NEW_WHERE)
    assert 'looker.view.orders#active' not in by_id(result)
    (unread,) = result.certificate['searched']['not_read']
    assert unread['id'] == 'looker.view.orders#active'
    assert unread['line'] == 12
    assert 'another view' in unread['reason']


def test_a_lookml_filter_is_read_and_rewritten_to_another_value_of_its_field(tmp_path: Path) -> None:
    measure = (
        '  measure: paid {\n    type: count_distinct\n    sql: ${TABLE}.customer_id ;;\n'
        '    filters: [status: "paid"]\n  }\n'
    )
    sql = (
        'CREATE TABLE reporting.paid_customers AS\n'
        'SELECT COUNT(DISTINCT customer_id) AS paid_customers FROM raw.orders\n'
        "WHERE status = 'paid';\n"
    )
    files = {
        'dags/marts.py': dag(('one', 'sql/paid.sql')),
        'dags/sql/paid.sql': sql,
        'looker/orders.view.lkml': LOOKML.format(measures=measure),
    }
    project = mini(tmp_path, files, columns='paid_customers.paid_customers', filters="orders.status = 'paid'")
    result = project.redefine('active', where="status = 'refunded'")
    assert result.proved, str(result)
    assert by_id(result)['looker.view.orders#paid']['status'] == 'rewritten'
    assert 'filters: [status: "refunded"]' in result.files['looker/orders.view.lkml']
    assert "WHERE status = 'refunded';" in result.files['dags/sql/paid.sql']
    # A condition that is not another value of the same field cannot be put in a filter.
    other = project.redefine('active', where='amount > 5')
    paid = by_id(other)['looker.view.orders#paid']
    assert paid['status'] == 'found'
    assert 'same field' in paid['reason']
    assert paid['line'] == 15


def test_the_certificate_names_every_input_it_searched(tmp_path: Path) -> None:
    result = stack(tmp_path).redefine(TERM, where=NEW_WHERE)
    searched = result.certificate['searched']
    names = {i['name']: i['count'] for i in searched['inputs']}
    assert names['columns of Airflow SQL (files, strings)'] == 2
    assert names['columns of SQL files with Jinja'] == 1
    assert names['LookML measures'] == 1
    assert names['Power BI measures'] == 0
    assert names['the term in definitions.yml'] == 1
    assert 'notebooks and Spark code' in searched['not_searched']
    text = str(result)
    assert 'searched\n' in text
    assert 'not searched:' in text


@pytest.mark.timing
def test_the_sites_of_a_large_file_are_found_in_one_pass() -> None:
    import time

    sql = ''.join(
        f'select count(distinct c{i}) as n{i} from t{i} where a{i} >= current_date - 90 and b = {i};\n'
        for i in range(21000)
    )
    start = time.perf_counter()
    found = json.loads(_core.redefine_sites('sql', sql))
    # The lines of 63000 sites were counted from the start of the file for each, which took twenty
    # seconds at this size.
    assert time.perf_counter() - start < 5
    assert len(found) == 63000
    assert found[-1]['line'] == 21000


def test_a_file_too_large_to_read_is_reported_not_read(tmp_path: Path) -> None:
    from konstruct.analysis import redefine as module

    project = stack(tmp_path)
    big = project.root / 'dags' / 'sql' / 'active_customers.sql'
    original = big.read_text()
    big.write_text(original + '-- ' + 'x' * (module._MAX_FILE + 1) + '\n')
    result = project.redefine(TERM, where=NEW_WHERE)
    item = by_id(result)[IDS['plain']]
    assert item['status'] == 'found'
    assert 'larger than' in item['reason']


def test_a_filter_with_a_non_ascii_field_name_does_not_panic(tmp_path: Path) -> None:
    for text in (
        'view: v {\n  measure: m {\n    filters: [\u00e9: "x"]\n  }\n}\n',
        'view: v {\n  measure: m {\n    filters: [status: "x", \u00fcnit: "y"]\n  }\n}\n',
    ):
        assert json.loads(_core.redefine_sites('lookml', text)) == []
    measure = (
        '  measure: paid {\n    type: count_distinct\n    sql: ${TABLE}.customer_id ;;\n'
        '    filters: [status: "paid", \u00fcnit: "y"]\n  }\n'
    )
    result = lookml_stack(tmp_path, measure).redefine('active', where=NEW_WHERE)
    assert result.certificate['verdict'] in ('proved', 'not proved', 'nothing changed')


JOINS = {
    'left': 'raw.orders o LEFT JOIN raw.customers c ON c.id = o.customer_id',
    'right': 'raw.orders o RIGHT JOIN raw.customers c ON c.id = o.customer_id',
    'full': 'raw.orders o FULL OUTER JOIN raw.customers c ON c.id = o.customer_id',
    'cross': 'raw.orders o CROSS JOIN raw.customers c',
    'comma': 'raw.orders o, raw.customers c',
    'using': 'raw.orders o JOIN raw.customers c USING (customer_id)',
    'natural': 'raw.orders o NATURAL JOIN raw.customers c',
}


@pytest.mark.parametrize('kind', sorted(JOINS))
def test_a_column_is_not_given_a_table_over_any_kind_of_join(tmp_path: Path, kind: str) -> None:
    sql = (
        'CREATE TABLE reporting.active_customers AS\n'
        f'SELECT COUNT(DISTINCT o.customer_id) AS active_customers\nFROM {JOINS[kind]}\n'
        'WHERE o.order_date >= current_date - 90;\n'
    )
    project = mini(tmp_path, {'dags/marts.py': dag(('one', 'sql/active.sql')), 'dags/sql/active.sql': sql})
    result = project.redefine('active', where="order_date >= current_date - 90 AND tier = 'gold'")
    item = by_id(result)['table.reporting.active_customers#active_customers']
    assert item['status'] == 'found', str(result)
    assert 'tier' in item['reason']
    assert 'dags/sql/active.sql' not in result.files


def test_a_subquery_in_from_is_not_a_join_but_the_join_inside_it_is_not_the_outer_one(
    tmp_path: Path,
) -> None:
    sql = (
        'CREATE TABLE reporting.active_customers AS\n'
        'SELECT COUNT(DISTINCT customer_id) AS active_customers\n'
        'FROM (SELECT o.customer_id, o.order_date FROM raw.orders o JOIN raw.customers c ON c.id = o.customer_id) s\n'
        'WHERE order_date >= current_date - 90;\n'
    )
    project = mini(tmp_path, {'dags/marts.py': dag(('one', 'sql/active.sql')), 'dags/sql/active.sql': sql})
    result = project.redefine('active', where=NEW_WHERE)
    item = by_id(result)['table.reporting.active_customers#active_customers']
    assert item['status'] == 'rewritten', str(result)


def looker_view(table: str, measure: str) -> str:
    return f'view: orders {{\n  sql_table_name: {table} ;;\n\n{measure}}}\n'


@pytest.mark.parametrize(('plain', 'view'), [('orders', 'mart.orders'), ('raw.orders', 'orders')])
def test_a_table_is_not_the_same_as_one_that_only_ends_in_its_name(
    tmp_path: Path, plain: str, view: str
) -> None:
    measure = (
        '  measure: active {\n    type: count_distinct\n'
        '    sql: CASE WHEN ${TABLE}.order_date >= current_date - 90 THEN ${TABLE}.customer_id END ;;\n  }\n'
    )
    sql = ACTIVE.replace('raw.orders', plain)
    project = mini(
        tmp_path,
        {
            'dags/marts.py': dag(('one', 'sql/active.sql')),
            'dags/sql/active.sql': sql.format(table='active_customers', alias='active_customers'),
            'looker/orders.view.lkml': looker_view(view, measure),
        },
    )
    result = project.redefine('active', where=NEW_WHERE)
    assert by_id(result)['looker.view.orders#active']['status'] != 'rewritten'
    assert 'looker/orders.view.lkml' not in result.files


@pytest.mark.parametrize('value', ['-1', 'EU_WEST', '90 days', 'last 90 days', '%paid', 'a,b', '2020-01-01'])
def test_a_looker_filter_expression_is_not_read_as_an_equality(tmp_path: Path, value: str) -> None:
    measure = (
        '  measure: paid {\n    type: count_distinct\n    sql: ${TABLE}.customer_id ;;\n'
        f'    filters: [status: "{value}"]\n  }}\n'
    )
    sql = (
        'CREATE TABLE reporting.paid_customers AS\n'
        'SELECT COUNT(DISTINCT customer_id) AS paid_customers FROM raw.orders\n'
        f"WHERE status = '{value}';\n"
    )
    files = {
        'dags/marts.py': dag(('one', 'sql/paid.sql')),
        'dags/sql/paid.sql': sql,
        'looker/orders.view.lkml': LOOKML.format(measures=measure),
    }
    project = mini(
        tmp_path, files, columns='paid_customers.paid_customers', filters=f"orders.status = '{value}'"
    )
    result = project.redefine('active', where="status = 'refunded'")
    assert 'looker.view.orders#paid' not in by_id(result)
    assert 'looker/orders.view.lkml' not in result.files
    (unread,) = result.certificate['searched']['not_read']
    assert unread['id'] == 'looker.view.orders#paid'
    assert 'filter expression' in unread['reason']


def test_nested_dax_and_sql_do_not_repeat_their_text_in_the_sites() -> None:
    depth = 3000
    dax = '\tmeasure M = ' + 'CALCULATE(' * depth + 'SUM(T[a])' + ', T[b] = 1)' * depth + '\n'
    found = _core.redefine_sites('dax', dax)
    assert len(found) < 1 << 20
    assert {s['kind'] for s in json.loads(found)} == {'unsafe'}
    sql = 'select ' + '(select ' * depth + '1 as x' + ') as x' * depth + ' from t'
    found = _core.redefine_sites('sql', sql)
    assert len(found) < 1 << 20
    assert {s['kind'] for s in json.loads(found)} == {'unsafe'}


def test_every_measure_that_was_read_and_not_compared_is_listed(tmp_path: Path) -> None:
    measures = (
        '  measure: active_90 {\n    type: count_distinct\n    sql: ${customer} ;;\n'
        '    filters: [order_date: "90 days"]\n  }\n\n'
        '  measure: by_group {\n    type: count_distinct\n    sql: ${TABLE}.id ;;\n'
        '    filters: [created_date: "90 days"]\n  }\n'
    )
    result = lookml_stack(tmp_path, measures).redefine('active', where=NEW_WHERE)
    searched = result.certificate['searched']
    assert {u['id'] for u in searched['not_read']} == {
        'looker.view.orders#active_90',
        'looker.view.orders#by_group',
    }
    assert all(u['line'] for u in searched['not_read'])
    counted = {i['name']: i['count'] for i in searched['inputs']}
    assert counted['LookML measures'] == 2


# Review 3: a verdict of proved is never given on a guess.

EU = 'CREATE TABLE reporting.eu AS\nSELECT {item} AS eu\nFROM raw.orders{where};\n'
EU_ITEMS = {
    'case': ("SUM(CASE WHEN region = 'EU' THEN amount END)", ''),
    'filter': ("SUM(amount) FILTER (WHERE region = 'EU')", ''),
    'iff': ("SUM(IFF(region = 'EU', amount, NULL))", ''),
}


@pytest.mark.parametrize('kind', sorted(EU_ITEMS))
@pytest.mark.parametrize('reader', [False, True])
def test_a_formula_is_not_written_over_a_condition_inside_the_aggregate(
    tmp_path: Path, kind: str, reader: bool
) -> None:
    item, where = EU_ITEMS[kind]
    files = {
        'dags/m.py': dag(('a', 'sql/a.sql'), ('b', 'sql/b.sql')),
        'dags/sql/a.sql': EU.format(item=item, where=where),
        'dags/sql/b.sql': 'CREATE TABLE reporting.regions AS\nSELECT region AS r\nFROM raw.orders;\n'
        if reader
        else 'CREATE TABLE reporting.other AS\nSELECT 1 AS one;\n',
    }
    project = mini(tmp_path, files, columns='eu.eu', filters="orders.region = 'EU'")
    result = project.redefine('active', formula='SUM(amount * 2)')
    item_found = by_id(result)['table.reporting.eu#eu']
    assert item_found['status'] == 'found', str(result)
    assert 'condition of its own' in item_found['reason']
    assert 'dags/sql/a.sql' not in result.files
    assert result.certificate['verdict'] != 'proved' or not result.files


def test_a_formula_over_a_where_is_still_rewritten_and_proved(tmp_path: Path) -> None:
    files = {
        'dags/m.py': dag(('a', 'sql/a.sql')),
        'dags/sql/a.sql': EU.format(item='SUM(amount)', where="\nWHERE region = 'EU'"),
    }
    project = mini(tmp_path, files, columns='eu.eu', filters="orders.region = 'EU'")
    result = project.redefine('active', formula='SUM(amount * 2)')
    assert result.proved, str(result)
    assert 'SUM(amount * 2) AS eu' in result.files['dags/sql/a.sql']


OTHER_JOINS = {
    'paren': '(raw.orders o JOIN raw.customers c ON c.id = o.customer_id)',
    'apply': 'raw.orders o CROSS APPLY f(o.customer_id) c',
    'lateral_view': 'raw.orders o LATERAL VIEW explode(o.xs) c AS tier',
    'tablesample': 'raw.orders o TABLESAMPLE (10 PERCENT)',
}


@pytest.mark.parametrize('kind', sorted(OTHER_JOINS))
def test_a_column_is_not_given_a_table_over_a_join_the_scanner_does_not_name(
    tmp_path: Path, kind: str
) -> None:
    sql = (
        'CREATE TABLE reporting.active_customers AS\n'
        f'SELECT COUNT(DISTINCT o.customer_id) AS active_customers\nFROM {OTHER_JOINS[kind]}\n'
        'WHERE o.order_date >= current_date - 90;\n'
    )
    project = mini(tmp_path, {'dags/marts.py': dag(('one', 'sql/active.sql')), 'dags/sql/active.sql': sql})
    result = project.redefine('active', where="order_date >= current_date - 90 AND tier = 'gold'")
    item = by_id(result)['table.reporting.active_customers#active_customers']
    assert item['status'] == 'found', str(result)
    assert 'tier' in item['reason'] or 'Jinja' in item['reason']
    assert 'dags/sql/active.sql' not in result.files


def dbt_active(tmp_path: Path, from_clause: str, macro: str = '') -> Any:
    sql = (
        'SELECT COUNT(DISTINCT o.customer_id) AS active_customers\n'
        f'FROM {from_clause}\nWHERE o.order_date >= current_date - 90\n'
    )
    root = tmp_path / 'mini'
    (root / 'models').mkdir(parents=True)
    (root / 'dbt_project.yml').write_text(
        "name: m\nversion: '1'\nprofile: m\nmodel-paths: [models]\nmacro-paths: [macros]\n"
    )
    if macro:
        (root / 'macros').mkdir()
        (root / 'macros/join_customers.sql').write_text(macro)
    (root / 'models/active_customers.sql').write_text(sql)
    (root / 'models/sources.yml').write_text(
        'version: 2\nsources:\n  - name: raw\n    tables:\n      - name: orders\n      - name: customers\n'
    )
    (root / 'definitions.yml').write_text(
        'version: 1\nterms:\n  - name: Active\n    kind: measure\n    definition: x.\n'
        '    columns: [active_customers.active_customers]\n'
        '    filters: ["orders.order_date >= current_date - 90"]\n'
    )
    project = Project(root)
    project.build(run_dbt=False, warehouses=False)
    return project.redefine('active', where="order_date >= current_date - 90 AND tier = 'gold'")


def test_a_jinja_statement_in_the_from_is_refused_with_its_own_reason(tmp_path: Path) -> None:
    result = dbt_active(
        tmp_path,
        '{{ source("raw", "orders") }} o\n{% if var("x", false) %}\n  JOIN {{ source("raw", "customers") }} c ON 1 = 1\n{% endif %}',
    )
    reasons = [i['reason'] for i in result.certificate['implementations'] if i['status'] == 'found']
    assert reasons
    assert all('Jinja statements' in r for r in reasons), reasons
    assert 'models/active_customers.sql' not in result.files


def test_a_jinja_call_after_the_table_is_read_as_a_join(tmp_path: Path) -> None:
    result = dbt_active(
        tmp_path,
        '{{ source("raw", "orders") }} o {{ join_customers("o") }}',
        '{% macro join_customers(a) %}JOIN {{ source("raw", "customers") }} c ON c.id = {{ a }}.customer_id{% endmacro %}',
    )
    reasons = [i['reason'] for i in result.certificate['implementations'] if i['status'] == 'found']
    assert reasons
    assert all('tier' in r for r in reasons), reasons
    assert 'models/active_customers.sql' not in result.files


LOOKML_PAID = (
    '  measure: paid {\n    type: count_distinct\n    sql: ${TABLE}.customer_id ;;\n'
    '    filters: [status: "paid"]\n  }\n'
)
PAID_SQL = (
    'CREATE TABLE reporting.paid_customers AS\n'
    "SELECT COUNT(DISTINCT customer_id) AS paid_customers FROM raw.orders\nWHERE status = 'paid';\n"
)


def paid(tmp_path: Path, lookml: str, extra: dict[str, str] | None = None) -> Project:
    return mini(
        tmp_path,
        {
            'dags/marts.py': dag(('one', 'sql/paid.sql')),
            'dags/sql/paid.sql': PAID_SQL,
            'looker/orders.view.lkml': lookml,
            **(extra or {}),
        },
        columns='paid_customers.paid_customers',
        filters="orders.status = 'paid'",
    )


def unread_ids(result: Any) -> dict[str, str]:
    return {u['id']: u['reason'] for u in result.certificate['searched']['not_read']}


@pytest.mark.parametrize('where', ['model', 'dimension'])
def test_a_lookml_filter_that_ignores_case_is_not_read_as_an_equality(tmp_path: Path, where: str) -> None:
    lookml = LOOKML.format(measures=LOOKML_PAID)
    extra = {}
    if where == 'model':
        extra['looker/a.model.lkml'] = 'connection: "w"\ncase_sensitive: no\ninclude: "*.view"\n'
    else:
        lookml = lookml.replace(
            'dimension: status {\n    sql: ${TABLE}.status ;;',
            'dimension: status {\n    case_sensitive: no\n    sql: ${TABLE}.status ;;',
        )
    result = paid(tmp_path, lookml, extra).redefine('active', where="status = 'refunded'")
    assert 'looker.view.orders#paid' not in by_id(result)
    assert 'looker/orders.view.lkml' not in result.files
    assert 'case' in unread_ids(result)['looker.view.orders#paid']


def test_a_lookml_view_refined_elsewhere_is_not_read_as_its_file_writes_it(tmp_path: Path) -> None:
    refinement = (
        'include: "orders.view"\nview: +orders {\n  dimension: status {\n    sql: ${TABLE}.state ;;\n  }\n}\n'
    )
    result = paid(
        tmp_path, LOOKML.format(measures=LOOKML_PAID), {'looker/refine.view.lkml': refinement}
    ).redefine('active', where="status = 'refunded'")
    assert 'looker.view.orders#paid' not in by_id(result)
    assert 'looker/orders.view.lkml' not in result.files
    assert 'refined' in unread_ids(result)['looker.view.orders#paid']


def test_a_lookml_view_over_a_derived_table_is_not_read_as_the_table(tmp_path: Path) -> None:
    derived = (
        "view: orders {\n  derived_table: {\n    sql: select * from raw.orders where status <> 'test' ;;\n  }\n\n"
        '  dimension: status {\n    sql: ${TABLE}.status ;;\n  }\n\n' + LOOKML_PAID + '}\n'
    )
    result = paid(tmp_path, derived).redefine('active', where="status = 'refunded'")
    assert 'looker.view.orders#paid' not in by_id(result)
    assert 'looker/orders.view.lkml' not in result.files
    assert 'sql_table_name' in unread_ids(result)['looker.view.orders#paid']


@pytest.mark.parametrize('value', ['-1', 'EU_WEST', '%x', '90 days'])
def test_a_new_value_that_looker_reads_as_an_expression_is_found_not_planned(
    tmp_path: Path, value: str
) -> None:
    result = paid(tmp_path, LOOKML.format(measures=LOOKML_PAID)).redefine(
        'active', where=f"status = '{value}'"
    )
    item = by_id(result)['looker.view.orders#paid']
    assert item['status'] == 'found'
    assert 'Looker' in item['reason']
    assert 'looker/orders.view.lkml' not in result.files
    assert result.proved, str(result)
    assert "status = '" + value + "'" in result.files['dags/sql/paid.sql']


def test_a_file_the_build_could_not_read_is_listed_as_not_read(tmp_path: Path) -> None:
    ref = ACTIVE.format(table='active_customers', alias='active_customers')
    bad = (
        'CREATE TABLE reporting.other AS\nSELECT COUNT(DISTINCT customer_id) AS other\nFROM raw.orders\n'
        'WHERE order_date >= current_date - 90 AND amount >>>= ((;\n'
    )
    broken = (
        'view: orders {\n  sql_table_name: raw.orders ;;\n  measure: n {\n    type: count\n  }\n'
        '  dimension: oops { sql: x ;; \n'
    )
    project = mini(
        tmp_path,
        {
            'dags/marts.py': dag(('one', 'sql/active.sql'), ('two', 'sql/bad.sql')),
            'dags/sql/active.sql': ref,
            'dags/sql/bad.sql': bad,
            'looker/broken.view.lkml': broken,
            'powerbi/Orders.tmdl': 'table Orders\n\tmeasure M = SUM(Orders[a\n',
        },
    )
    result = project.redefine('active', where=NEW_WHERE)
    paths = {u['path'] for u in result.certificate['searched']['not_read']}
    assert 'dags/sql/bad.sql' in paths
    assert 'looker/broken.view.lkml' in paths
    assert (
        'SQL files that no task, model or dbt project reads' in result.certificate['searched']['not_searched']
    )


@pytest.mark.timing
def test_text_nested_deeply_is_scanned_in_time_proportional_to_its_size() -> None:
    import time

    n = 30000
    shapes = {
        'sql': 'select 1 from t where ' + 'a in (select a from t where ' * n + 'a = 1' + ')' * n,
        'case': 'select ' + 'case when (' * n + '1' + ') then 1 end' * n + ' as x from t',
    }
    for scan, text in shapes.items():
        started = time.perf_counter()
        found = json.loads(_core.redefine_sites('sql', text))
        assert time.perf_counter() - started < 5, scan
        assert {s['kind'] for s in found} == {'unsafe'}, scan
    started = time.perf_counter()
    dax = json.loads(_core.redefine_sites('dax', 'table T\n\tmeasure M = ' + 'CALCULATE(' * n + '1\n'))
    assert time.perf_counter() - started < 5
    assert {s['kind'] for s in dax} == {'unsafe'}


def test_one_budget_covers_a_whole_lookml_file() -> None:
    block = '  dimension: d { sql: ' + '(select ' * 40 + '1 as x' + ') as x' * 40 + ' ;; }\n'
    text = 'view: v {\n' + block * 3000 + '}\n'
    assert len(_core.redefine_sites('lookml', text)) < 4 * len(text) + 65536


# Review 4: a table is never named that the file does not name.

FROM_FIRST = {
    'join': 'FROM raw.orders o JOIN raw.customers c ON c.customer_id = o.customer_id\n'
    "SELECT SUM(o.amount) AS eu\nWHERE o.region = 'EU';\n",
    'comma': 'FROM raw.orders o, raw.customers c\nSELECT SUM(o.amount) AS eu\n'
    "WHERE o.region = 'EU' AND c.customer_id = o.customer_id;\n",
    'single': "FROM raw.orders o\nSELECT SUM(o.amount) AS eu\nWHERE o.region = 'EU';\n",
}
EU_WHERE = "region = 'EU' AND tier = 'gold'"


def eu_project(tmp_path: Path, files: dict[str, str]) -> Project:
    return mini(tmp_path, files, columns='eu.eu', filters="orders.region = 'EU'")


@pytest.mark.parametrize('kind', sorted(FROM_FIRST))
def test_a_select_with_its_from_before_it_is_read_as_a_join(tmp_path: Path, kind: str) -> None:
    sql = 'CREATE TABLE reporting.eu AS\n' + FROM_FIRST[kind]
    project = eu_project(
        tmp_path,
        {
            'konstruct.toml': 'dialect = "duckdb"\n',
            'dags/m.py': dag(('a', 'sql/a.sql')),
            'dags/sql/a.sql': sql,
        },
    )
    result = project.redefine('active', where=EU_WHERE)
    item = by_id(result)['table.reporting.eu#eu']
    assert item['status'] == 'found', str(result)
    assert 'tier' in item['reason']
    assert 'dags/sql/a.sql' not in result.files


def test_a_column_the_old_condition_does_not_qualify_is_written_as_the_new_one_has_it(
    tmp_path: Path,
) -> None:
    sql = "CREATE TABLE reporting.eu AS\nSELECT SUM(o.amount) AS eu\nFROM raw.orders o\nWHERE o.region = 'EU';\n"
    project = eu_project(tmp_path, {'dags/m.py': dag(('a', 'sql/a.sql')), 'dags/sql/a.sql': sql})
    result = project.redefine('active', where=EU_WHERE)
    assert result.proved, str(result)
    assert "WHERE o.region = 'EU' AND tier = 'gold';" in result.files['dags/sql/a.sql']
    assert 'o.tier' not in result.files['dags/sql/a.sql']
    # The definition is no different: it names the table of the columns it already names.
    assert "orders.region = 'EU' AND tier = 'gold'" in result.files['definitions.yml']
    assert 'orders.tier' not in result.files['definitions.yml']


@pytest.mark.parametrize(
    ('model', 'macro'),
    [
        (
            "select sum(o.amount) as eu from {{ orders_with_customers() }} where o.region = 'EU'",
            "{% macro orders_with_customers() %}{{ source('raw', 'orders') }} o join "
            "{{ source('raw', 'customers') }} c on c.customer_id = o.customer_id{% endmacro %}",
        ),
        (
            "select sum(o.amount) as eu from {{ source('raw', 'orders') }} {{ alias_and_join('o') }} "
            "where o.region = 'EU'",
            "{% macro alias_and_join(a) %}{{ a }} join {{ source('raw', 'customers') }} c "
            'on c.customer_id = {{ a }}.customer_id{% endmacro %}',
        ),
    ],
)
def test_a_macro_that_writes_the_from_list_is_read_as_a_join(tmp_path: Path, model: str, macro: str) -> None:
    root = tmp_path / 'mini'
    (root / 'models').mkdir(parents=True)
    (root / 'macros').mkdir()
    (root / 'dbt_project.yml').write_text(
        "name: s\nversion: '1.0'\nprofile: s\nmodel-paths: [models]\nmacro-paths: [macros]\n"
    )
    (root / 'models/sources.yml').write_text(
        'version: 2\nsources:\n  - name: raw\n    tables:\n      - name: orders\n      - name: customers\n'
    )
    (root / 'models/eu.sql').write_text(model + '\n')
    (root / 'macros/m.sql').write_text(macro + '\n')
    (root / 'definitions.yml').write_text(
        'version: 1\nterms:\n  - name: EU revenue\n    kind: measure\n    definition: x.\n'
        '    columns: [eu.eu]\n    filters: ["orders.region = \'EU\'"]\n'
    )
    project = Project(root)
    project.build(run_dbt=False, warehouses=False)
    result = project.redefine('EU revenue', where=EU_WHERE)
    found = [i for i in result.certificate['implementations'] if i['status'] == 'found']
    assert found, str(result)
    assert all('tier' in i['reason'] for i in found), found
    assert 'models/eu.sql' not in result.files


def test_a_condition_of_an_explore_is_named_as_not_searched(tmp_path: Path) -> None:
    result = stack(tmp_path).redefine(TERM, where=NEW_WHERE)
    assert any('always_where' in n for n in result.certificate['searched']['not_searched'])


def test_a_lookml_file_nested_too_deeply_says_so(tmp_path: Path) -> None:
    deep = '  dimension: deep {\n    sql: ' + '(select ' * 3000 + '1 as x' + ') as x' * 3000 + ' ;;\n  }\n\n'
    result = paid(tmp_path, LOOKML.format(measures=deep + LOOKML_PAID)).redefine(
        'active', where="status = 'refunded'"
    )
    item = by_id(result)['looker.view.orders#paid']
    assert item['status'] == 'found', str(result)
    assert 'nested so deeply' in item['reason']
    assert 'looker/orders.view.lkml' not in result.files


# Review 5: a qualifier the user writes is not copied into a file that does not define it.

D2 = dag(('a', 'sql/a.sql'), ('b', 'sql/b.sql'))
JOINED = (
    'CREATE TABLE reporting.eu AS\nSELECT SUM(o.amount) AS eu\n'
    "FROM raw.orders o JOIN raw.customers c ON c.customer_id = o.customer_id\nWHERE o.region = 'EU';\n"
)
OTHER_ALIAS = (
    'CREATE TABLE reporting.eu2 AS\nSELECT SUM(x.amount) AS eu2\n'
    "FROM raw.orders x JOIN raw.customers k ON k.customer_id = x.customer_id\nWHERE x.region = 'EU';\n"
)


def test_a_table_in_where_is_written_with_each_files_own_alias(tmp_path: Path) -> None:
    project = eu_project(tmp_path, {'dags/m.py': D2, 'dags/sql/a.sql': JOINED, 'dags/sql/b.sql': OTHER_ALIAS})
    result = project.redefine('active', where="region = 'EU' AND customers.tier = 'gold'")
    assert result.proved, str(result)
    assert "o.region = 'EU' AND c.tier = 'gold'" in result.files['dags/sql/a.sql']
    assert "x.region = 'EU' AND k.tier = 'gold'" in result.files['dags/sql/b.sql']
    # A file's alias is not the definition's: the column is written without it.
    assert "orders.region = 'EU' AND tier = 'gold'" in result.files['definitions.yml']
    assert 'customers.tier' not in result.files['definitions.yml']


def test_an_alias_written_in_where_is_not_taken_for_a_table_in_another_file(tmp_path: Path) -> None:
    project = eu_project(tmp_path, {'dags/m.py': D2, 'dags/sql/a.sql': JOINED, 'dags/sql/b.sql': OTHER_ALIAS})
    result = project.redefine('active', where="region = 'EU' AND c.tier = 'gold'")
    items = by_id(result)
    for key in ('table.reporting.eu#eu', 'table.reporting.eu2#eu2'):
        assert items[key]['status'] == 'found', str(result)
        assert 'exactly one table' in items[key]['reason']
        assert 'its own change' in items[key]['reason']
    assert not {'dags/sql/a.sql', 'dags/sql/b.sql'} & set(result.files)
    assert 'c.tier' not in result.files['definitions.yml']


def test_the_same_alias_for_another_table_is_not_taken_for_the_one_asked_for(tmp_path: Path) -> None:
    accounts = (
        JOINED.replace('reporting.eu ', 'reporting.eu2 ')
        .replace('raw.customers', 'raw.accounts')
        .replace('AS eu\n', 'AS eu2\n')
    )
    project = eu_project(tmp_path, {'dags/m.py': D2, 'dags/sql/a.sql': JOINED, 'dags/sql/b.sql': accounts})
    result = project.redefine('active', where="region = 'EU' AND customers.tier = 'gold'")
    items = by_id(result)
    assert items['table.reporting.eu#eu']['status'] == 'rewritten', str(result)
    assert items['table.reporting.eu2#eu2']['status'] != 'rewritten'
    assert 'dags/sql/b.sql' not in result.files


@pytest.mark.parametrize('from_', ['raw.orders', 'raw.orders x'])
def test_a_qualifier_that_a_single_table_select_does_not_define_is_refused(
    tmp_path: Path, from_: str
) -> None:
    sql = f"CREATE TABLE reporting.eu AS\nSELECT SUM(amount) AS eu\nFROM {from_}\nWHERE region = 'EU';\n"
    project = eu_project(tmp_path, {'dags/m.py': dag(('a', 'sql/a.sql')), 'dags/sql/a.sql': sql})
    result = project.redefine('active', where="region = 'EU' AND o.tier = 'gold'")
    item = by_id(result)['table.reporting.eu#eu']
    assert item['status'] == 'found', str(result)
    assert 'exactly one table' in item['reason']
    assert 'dags/sql/a.sql' not in result.files


def test_a_bare_column_is_not_written_where_a_select_alias_has_its_name(tmp_path: Path) -> None:
    sql = (
        'CREATE TABLE reporting.eu AS\nSELECT SUM(amount) AS eu, MAX(region) AS tier\nFROM raw.orders\n'
        "WHERE region = 'EU';\n"
    )
    project = eu_project(
        tmp_path,
        {
            'konstruct.toml': 'dialect = "duckdb"\n',
            'dags/m.py': dag(('a', 'sql/a.sql')),
            'dags/sql/a.sql': sql,
        },
    )
    result = project.redefine('active', where="region = 'EU' AND tier = 'gold'")
    item = by_id(result)['table.reporting.eu#eu']
    assert item['status'] == 'found', str(result)
    assert 'alias' in item['reason']
    assert 'dags/sql/a.sql' not in result.files


LATERALS = [
    'SELECT c.customer_id, x.eu FROM raw.customers c,\n'
    "LATERAL (SELECT SUM(o.amount) AS eu FROM raw.orders o WHERE o.region = 'EU') x;\n",
    'SELECT c.customer_id, x.eu FROM raw.customers c,\nLATERAL (SELECT d.eu FROM '
    "(SELECT SUM(o.amount) AS eu FROM raw.orders o WHERE o.region = 'EU') d) x;\n",
    'SELECT c.customer_id, x.eu FROM raw.customers c,\nLATERAL (WITH d AS '
    "(SELECT SUM(o.amount) AS eu FROM raw.orders o WHERE o.region = 'EU') SELECT d.eu FROM d) x;\n",
]


@pytest.mark.parametrize('sql', LATERALS)
def test_a_select_that_sees_the_tables_around_it_is_read_as_a_join(tmp_path: Path, sql: str) -> None:
    files = {
        'konstruct.toml': 'dialect = "postgres"\n',
        'dags/m.py': dag(('a', 'sql/a.sql')),
        'dags/sql/a.sql': 'CREATE TABLE reporting.eu AS\n' + sql,
    }
    result = eu_project(tmp_path, files).redefine('active', where="region = 'EU' AND tier = 'gold'")
    found = [i for i in result.certificate['implementations'] if i['status'] == 'found']
    assert found, str(result)
    assert all('tier' in i['reason'] for i in found), str(result)
    assert 'dags/sql/a.sql' not in result.files


QUOTED = {
    ('postgres', '"order"'): '"order"',
    ('postgres', '"O"'): '"O"',
    ('snowflake', '"o"'): '"o"',
}


@pytest.mark.parametrize(('dialect', 'alias'), sorted(QUOTED))
def test_a_quoted_alias_is_written_back_as_the_file_wrote_it(
    tmp_path: Path, dialect: str, alias: str
) -> None:
    sql = (
        f'CREATE TABLE reporting.eu AS\nSELECT SUM({alias}.amount) AS eu\nFROM raw.orders {alias}\n'
        f"WHERE {alias}.region = 'EU';\n"
    )
    project = eu_project(
        tmp_path,
        {
            'konstruct.toml': f'dialect = "{dialect}"\n',
            'dags/m.py': dag(('a', 'sql/a.sql')),
            'dags/sql/a.sql': sql,
        },
    )
    # A value change keeps the alias as it is written.
    result = project.redefine('active', where="region = 'US'")
    assert result.proved, str(result)
    assert f"WHERE {alias}.region = 'US';" in result.files['dags/sql/a.sql']
    # A table is named by its name, and written with the quoted alias; an alias spelt another way
    # is not the file's alias.
    named = project.redefine('active', where="region = 'EU' AND orders.tier = 'gold'")
    assert named.proved, str(named)
    assert f"{alias}.region = 'EU' AND {alias}.tier = 'gold'" in named.files['dags/sql/a.sql']
    bare = alias.strip('"').lower()
    if bare != 'order':
        other = project.redefine('active', where=f"region = 'EU' AND {bare}.tier = 'gold'")
        assert by_id(other)['table.reporting.eu#eu']['status'] == 'found', str(other)
        assert 'dags/sql/a.sql' not in other.files


def test_a_where_the_scanner_cannot_split_is_refused_not_half_written(tmp_path: Path) -> None:
    project = eu_project(
        tmp_path,
        {
            'dags/m.py': dag(('a', 'sql/a.sql')),
            'dags/sql/a.sql': EU.format(item='SUM(amount)', where="\nWHERE region = 'EU'"),
        },
    )
    with pytest.raises(RedefineError, match='cannot split'):
        project.redefine('active', where="region = 'EU' AND order.tier = 'gold'")


@pytest.mark.parametrize(
    ('qualifier', 'ok'),
    [('raw.orders', True), ('orders', True), ('other.orders', False), ('x.raw.orders', False)],
)
def test_a_table_with_a_schema_is_the_one_the_from_names(tmp_path: Path, qualifier: str, ok: bool) -> None:
    sql = "CREATE TABLE reporting.eu AS\nSELECT SUM(amount) AS eu\nFROM raw.orders\nWHERE region = 'EU';\n"
    project = eu_project(tmp_path, {'dags/m.py': dag(('a', 'sql/a.sql')), 'dags/sql/a.sql': sql})
    result = project.redefine('active', where=f"region = 'EU' AND {qualifier}.tier = 'gold'")
    item = by_id(result)['table.reporting.eu#eu']
    assert item['status'] == ('rewritten' if ok else 'found'), str(result)
    assert (f'{qualifier}.tier' in result.files.get('dags/sql/a.sql', '')) is ok


# Review 7: what was planned is checked again in the file as written.

WRONG_TABLE = {
    'unbound': (
        "CREATE TABLE reporting.eu AS\nSELECT SUM(o.amount) AS eu\nFROM raw.orders o\nWHERE o.region = 'EU';\n",
        "region = 'EU' AND tier = 'gold'",
        'tier',
        'zz.tier',
    ),
    'bound_to_another': (
        JOINED,
        "region = 'EU' AND customers.tier = 'gold'",
        'c.tier',
        'o.tier',
    ),
}


@pytest.mark.parametrize('kind', sorted(WRONG_TABLE))
def test_a_column_written_to_another_table_than_planned_is_not_proved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    from konstruct.analysis import redefine as module

    sql, where, right, wrong = WRONG_TABLE[kind]
    original = module._Planning._written_as

    def written_wrong(self: Any, candidate: Any, parts: Any, site: Any) -> Any:
        text, why = original(self, candidate, parts, site)
        return (text.replace(right, wrong) if text else text), why

    monkeypatch.setattr(module._Planning, '_written_as', written_wrong)
    project = eu_project(tmp_path, {'dags/m.py': dag(('a', 'sql/a.sql')), 'dags/sql/a.sql': sql})

    # The formula identity test reads columns without their tables, so without the check made on
    # the file as written, the wrong table is proved.
    checked = module._Planning._unresolved
    monkeypatch.setattr(module._Planning, '_unresolved', lambda self, files: {})
    unchecked = project.redefine('active', where=where)
    assert wrong in unchecked.files['dags/sql/a.sql']
    assert unchecked.proved, str(unchecked)

    monkeypatch.setattr(module._Planning, '_unresolved', checked)
    result = project.redefine('active', where=where)
    assert wrong in result.files['dags/sql/a.sql']
    assert not result.proved, str(result)
    assert result.certificate['verdict'] != 'proved'
    item = by_id(result)['table.reporting.eu#eu']
    assert item['proof']['identical'] is False
    assert 'after the edit' in item['proof']['witness']


# Review 8: a formula is resolved as a condition is.

SWAPPED = JOINED.replace('o.amount', 'c.amount').replace(
    'raw.orders o JOIN raw.customers c', 'raw.orders c JOIN raw.customers o'
)
SWAPPED = (
    'CREATE TABLE reporting.eu2 AS\nSELECT SUM(c.amount) AS eu2\n'
    "FROM raw.orders c JOIN raw.customers o ON o.customer_id = c.customer_id\nWHERE c.region = 'EU';\n"
)
CUSTOMERS = 'CREATE TABLE reporting.cust AS\nSELECT customer_id AS cid, amount AS camt\nFROM raw.customers;\n'
D3 = dag(('a', 'sql/a.sql'), ('b', 'sql/b.sql'), ('k', 'sql/k.sql'))


def swapped(tmp_path: Path) -> Project:
    return eu_project(
        tmp_path,
        {'dags/m.py': D3, 'dags/sql/a.sql': JOINED, 'dags/sql/b.sql': SWAPPED, 'dags/sql/k.sql': CUSTOMERS},
    )


def test_a_table_in_formula_is_written_with_each_files_own_alias(tmp_path: Path) -> None:
    result = swapped(tmp_path).redefine('active', formula='SUM(orders.amount * 2)')
    assert result.proved, str(result)
    assert 'SUM(o.amount * 2) AS eu' in result.files['dags/sql/a.sql']
    assert 'SUM(c.amount * 2) AS eu2' in result.files['dags/sql/b.sql']


def test_an_alias_in_formula_over_a_join_is_not_taken_for_a_table(tmp_path: Path) -> None:
    result = swapped(tmp_path).redefine('active', formula='SUM(o.amount * 2)')
    items = by_id(result)
    for key in ('table.reporting.eu#eu', 'table.reporting.eu2#eu2'):
        assert items[key]['status'] == 'found', str(result)
    assert not {'dags/sql/a.sql', 'dags/sql/b.sql'} & set(result.files)


def test_a_bare_column_in_formula_takes_the_table_each_file_gives_it(tmp_path: Path) -> None:
    result = swapped(tmp_path).redefine('active', formula='SUM(amount * 2)')
    assert result.proved, str(result)
    assert 'SUM(o.amount * 2) AS eu' in result.files['dags/sql/a.sql']
    assert 'SUM(c.amount * 2) AS eu2' in result.files['dags/sql/b.sql']


def test_a_formula_written_to_another_table_than_planned_is_not_proved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from konstruct.analysis import redefine as module

    original = module._Planning._qualify

    def wrong(self: Any, candidate: Any, parts: Any, site: Any) -> Any:
        out, why = original(self, candidate, parts, site)
        return ([p.replace('o.amount', 'c.amount') for p in out] if out else out), why

    monkeypatch.setattr(module._Planning, '_qualify', wrong)
    project = eu_project(tmp_path, {'dags/m.py': dag(('a', 'sql/a.sql')), 'dags/sql/a.sql': JOINED})
    checked = module._Planning._unresolved
    monkeypatch.setattr(module._Planning, '_unresolved', lambda self, files: {})
    unchecked = project.redefine('active', formula='SUM(orders.amount * 2)')
    assert 'SUM(c.amount * 2)' in unchecked.files['dags/sql/a.sql']
    assert unchecked.proved, str(unchecked)
    monkeypatch.setattr(module._Planning, '_unresolved', checked)
    result = project.redefine('active', formula='SUM(orders.amount * 2)')
    assert not result.proved, str(result)
    assert 'after the edit' in by_id(result)['table.reporting.eu#eu']['proof']['witness']


def test_a_source_column_that_a_rewrite_starts_or_stops_reading_is_not_unexpected(
    tmp_path: Path,
) -> None:
    result = swapped(tmp_path).redefine('active', formula='SUM(customers.amount)')
    assert result.proved, str(result)
    assert result.certificate['downstream']['unexpected'] == []
    assert 'table.raw.orders#amount' in {c['id'] for c in result.certificate['downstream']['inputs']}


def test_two_columns_of_one_select_that_share_a_condition_are_edited_once(tmp_path: Path) -> None:
    sql = (
        'CREATE TABLE reporting.eu AS\nSELECT SUM(amount) AS eu, SUM(amount) AS eu_again\n'
        "FROM raw.orders\nWHERE region = 'EU' AND status = 'paid';\n"
    )
    project = mini(
        tmp_path,
        {'dags/m.py': dag(('a', 'sql/a.sql')), 'dags/sql/a.sql': sql},
        columns='eu.eu, eu.eu_again',
        filters="orders.region = 'EU' AND orders.status = 'paid'",
    )
    result = project.redefine('active', where="region = 'EMEA' AND status = 'refunded'")
    assert result.proved, str(result)
    assert "WHERE region = 'EMEA' AND status = 'refunded';" in result.files['dags/sql/a.sql']


@pytest.mark.parametrize('kind', ['where', 'formula'])
def test_a_subquery_in_the_new_definition_is_said_not_to_be_supported(tmp_path: Path, kind: str) -> None:
    project = eu_project(tmp_path, {'dags/m.py': dag(('a', 'sql/a.sql')), 'dags/sql/a.sql': JOINED})
    given = (
        {'where': "region = 'EU' AND customer_id IN (SELECT id FROM raw.customers)"}
        if kind == 'where'
        else {'formula': 'SUM((SELECT 1 FROM raw.customers))'}
    )
    with pytest.raises(RedefineError, match='subquery'):
        project.redefine('active', **given)


# Review 8, small items.

BASE = (
    'CREATE TABLE reporting.base AS\nSELECT amount, region FROM raw.orders;\n',
    "CREATE TABLE reporting.eu AS\nSELECT SUM(amount) AS eu\nFROM reporting.base\nWHERE region = 'EU';\n",
)


def test_a_model_column_that_changed_is_unexpected_even_if_a_rewritten_column_reads_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from konstruct.analysis.identity import column_fingerprints as original

    project = eu_project(
        tmp_path,
        {
            'dags/m.py': dag(('b', 'sql/b.sql'), ('a', 'sql/a.sql')),
            'dags/sql/b.sql': BASE[0],
            'dags/sql/a.sql': BASE[1],
        },
    )
    assert project.redefine('active', where="region = 'US'").proved
    calls = []

    def moved(graph: Any) -> Any:
        found = dict(original(graph))
        calls.append(1)
        if len(calls) % 2 == 0:
            found['table.reporting.base#amount'] = 'a different formula'
        return found

    monkeypatch.setattr('konstruct.analysis.redefine.column_fingerprints', moved)
    result = project.redefine('active', where="region = 'US'")
    assert 'table.reporting.base#amount' in result.certificate['downstream']['unexpected']
    assert not result.proved


@pytest.mark.parametrize(
    ('formula', 'reason'),
    [
        ('SUM(orders.amount) -- c.amount', 'comment marker'),
    ],
)
def test_a_formula_that_comments_out_what_follows_it_is_refused(
    tmp_path: Path, formula: str, reason: str
) -> None:
    project = eu_project(tmp_path, {'dags/m.py': dag(('a', 'sql/a.sql')), 'dags/sql/a.sql': JOINED})
    result = project.redefine('active', formula=formula)
    item = by_id(result)['table.reporting.eu#eu']
    assert item['status'] == 'found', str(result)
    assert reason in item['reason']
    assert 'dags/sql/a.sql' not in result.files


def test_a_window_function_in_formula_is_refused_up_front(tmp_path: Path) -> None:
    project = eu_project(tmp_path, {'dags/m.py': dag(('a', 'sql/a.sql')), 'dags/sql/a.sql': JOINED})
    with pytest.raises(RedefineError, match='window'):
        project.redefine('active', formula='SUM(orders.amount) OVER (PARTITION BY orders.region)')


@pytest.mark.parametrize(('kind', 'option'), [('where', '--where'), ('formula', '--formula')])
def test_a_reason_names_the_option_the_user_gave(tmp_path: Path, kind: str, option: str) -> None:
    project = eu_project(tmp_path, {'dags/m.py': dag(('a', 'sql/a.sql')), 'dags/sql/a.sql': JOINED})
    given = {'where': "region = 'EU' AND credit > 1"} if kind == 'where' else {'formula': 'SUM(credit)'}
    result = project.redefine('active', **given)
    reason = by_id(result)['table.reporting.eu#eu']['reason']
    assert option in reason
    assert ('--formula' in reason) is (kind == 'formula')

"""`konstruct verify --effect --base REF --synthesise`: the smallest data that shows a change."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import duckdb
import pytest

from konstruct import Project
from konstruct.analysis.synthesis import ROWS, ModelSynthesis, synthesise_queries
from konstruct.interfaces.cli import main
from tests.test_history import commit, git

PAYMENTS = 'kp_src.payments'


def _verdicts(result: ModelSynthesis) -> dict[str, str]:
    return {c.column: c.status for c in result.columns}


def _example(result: ModelSynthesis, column: str) -> dict[str, Any]:
    found = next(c for c in result.columns if c.column == column)
    assert found.status == 'changes' and found.example is not None
    return found.example.to_dict()


def _run(result: ModelSynthesis, sql: str, tables: dict[str, list[dict[str, Any]]]) -> list[tuple[Any, ...]]:
    """``sql`` run on a fresh DuckDB holding ``tables`` as the result made them: the check a
    reviewer makes of an example by hand."""
    con = duckdb.connect()
    con.execute('CREATE SCHEMA kp_src')
    for table, columns in result.tables.items():
        con.execute(f'CREATE TABLE kp_src.{table} ({", ".join(f"{c} {t}" for c, t in columns.items())})')
        for row in tables.get(table, []):
            con.execute(
                f'INSERT INTO kp_src.{table} ({", ".join(row)}) VALUES ({", ".join("?" * len(row))})',
                list(row.values()),
            )
    return con.execute(sql).fetchall()


@pytest.mark.parametrize(
    ('base', 'head', 'key', 'column', 'tables', 'before', 'after'),
    [
        pytest.param(
            f'SELECT order_id, SUM(amount) AS total FROM {PAYMENTS} GROUP BY order_id',
            f'SELECT order_id, SUM(DISTINCT amount) AS total FROM {PAYMENTS} GROUP BY order_id',
            ['order_id'],
            'total',
            {'payments': [{'order_id': 1, 'amount': 1}, {'order_id': 1, 'amount': 1}]},
            2,
            1,
            id='a distinct sum differs on two equal payments of one order',
        ),
        pytest.param(
            f'SELECT id, amount FROM {PAYMENTS}',
            f'SELECT id, COALESCE(amount, 0) AS amount FROM {PAYMENTS}',
            ['id'],
            'amount',
            {'payments': [{'id': 1, 'amount': None}]},
            None,
            0,
            id='a coalesce differs on a missing amount',
        ),
        pytest.param(
            f"SELECT id, CASE WHEN amount > 100 THEN 'big' ELSE 'small' END AS size FROM {PAYMENTS}",
            f"SELECT id, CASE WHEN amount >= 100 THEN 'big' ELSE 'small' END AS size FROM {PAYMENTS}",
            ['id'],
            'size',
            {'payments': [{'id': 1, 'amount': 100}]},
            'small',
            'big',
            id='a moved threshold differs at the constant itself',
        ),
        pytest.param(
            f'SELECT id, ROW_NUMBER() OVER (PARTITION BY customer_id ORDER BY id) AS n FROM {PAYMENTS}',
            f'SELECT id, ROW_NUMBER() OVER (PARTITION BY customer_id ORDER BY id DESC) AS n FROM {PAYMENTS}',
            ['id'],
            'n',
            {'payments': [{'id': 2, 'customer_id': 2}, {'id': 1, 'customer_id': 2}]},
            1,
            2,
            id='a window ordered the other way differs on two rows of one partition',
        ),
        pytest.param(
            f"SELECT id, amount FROM {PAYMENTS} WHERE status <> 'void'",
            f"SELECT id, amount FROM {PAYMENTS} WHERE status NOT IN ('void', 'refunded')",
            ['id'],
            ROWS,
            {'payments': [{'id': 1, 'amount': 1, 'status': 'refunded'}]},
            1,
            0,
            id='a filter drops a row with the status it adds',
        ),
        pytest.param(
            'SELECT o.id, o.amount FROM kp_src.orders AS o',
            'SELECT o.id, o.amount FROM kp_src.orders AS o JOIN kp_src.payments AS p ON p.order_id = o.id',
            ['id'],
            ROWS,
            {'orders': [{'id': 1, 'amount': 1}]},
            1,
            0,
            id='an inner join drops an order with no payment',
        ),
    ],
)
def test_the_smallest_example_of_a_change(
    base: str,
    head: str,
    key: list[str],
    column: str,
    tables: dict[str, list[dict[str, Any]]],
    before: Any,
    after: Any,
) -> None:
    result = synthesise_queries(base, head, key=key, databases=300, seconds=30)
    example = _example(result, column)
    assert (example['tables'], example['before'], example['after']) == (tables, before, after)
    # The example holds when run by hand on a fresh database: each side gives what it says.
    if column == ROWS:
        counts = [len(_run(result, sql, tables)) for sql in (base, head)]
        assert counts == [before, after]
    else:
        values = [{row[0]: row[1] for row in _run(result, sql, tables)} for sql in (base, head)]
        at = next(iter(example['key'].values()))
        assert [values[0][at], values[1][at]] == [before, after]


def test_what_is_written_alike_is_proved_and_never_searched() -> None:
    """Formatting, the order of a sum's terms and of a product's factors: the same query once put
    in canonical form, or the same formula by the identity test, so nothing is searched."""
    result = synthesise_queries(
        f'SELECT order_id, amount * 2 + 1 AS x, amount / 100 AS y FROM {PAYMENTS}',
        f'select order_id, 1 + 2 * amount as x, amount / 100.0 as y from {PAYMENTS}',
        key=['order_id'],
    )
    assert _verdicts(result) == {
        ROWS: 'unchanged',
        'order_id': 'unchanged',
        'x': 'unchanged',
        'y': 'unchanged',
    }
    assert result.databases == 0
    assert all(c.proof for c in result.columns)


def test_a_change_that_changes_nothing_is_not_claimed_either_way() -> None:
    """A payment with no order id never joins an order: leaving such payments out first changes
    nothing, but that is not proved, so the verdict says no difference was found within the
    budget and claims no more."""
    result = synthesise_queries(
        'SELECT o.id, SUM(p.amount) AS paid FROM kp_src.orders AS o '
        'LEFT JOIN kp_src.payments AS p ON p.order_id = o.id GROUP BY o.id',
        'SELECT o.id, SUM(p.amount) AS paid FROM kp_src.orders AS o '
        'LEFT JOIN (SELECT * FROM kp_src.payments WHERE order_id IS NOT NULL) AS p ON p.order_id = o.id '
        'GROUP BY o.id',
        key=['id'],
        databases=300,
        seconds=30,
    )
    assert _verdicts(result) == {ROWS: 'unknown', 'id': 'unknown', 'paid': 'unknown'}
    assert result.databases == 300
    assert 'no difference found in 300 databases (not proved): the rows, id, paid' in result.lines()


def test_the_project_tests_hold_in_every_database() -> None:
    """COUNT(id) and COUNT(*) differ only where id is NULL: with a not_null test on id no database
    searched has one, so no difference is claimed that the project's tests rule out."""
    base = f'SELECT customer_id, COUNT(id) AS n FROM {PAYMENTS} GROUP BY customer_id'
    head = f'SELECT customer_id, COUNT(*) AS n FROM {PAYMENTS} GROUP BY customer_id'
    free = synthesise_queries(base, head, key=['customer_id'], databases=300, seconds=30)
    assert _example(free, 'n')['tables'] == {'payments': [{'customer_id': 1, 'id': None}]}
    held = synthesise_queries(
        base, head, key=['customer_id'], tests={'payments': {'id': {'not_null'}}}, databases=300, seconds=30
    )
    assert _verdicts(held)['n'] == 'unknown'


def test_the_search_is_the_same_every_time() -> None:
    def run() -> dict[str, Any]:
        found = synthesise_queries(
            f'SELECT id, CASE WHEN amount > 100 THEN 1 ELSE 0 END AS big FROM {PAYMENTS}',
            f'SELECT id, CASE WHEN amount > 99 THEN 1 ELSE 0 END AS big FROM {PAYMENTS}',
            key=['id'],
            databases=200,
            seconds=30,
        ).to_dict()
        found.pop('seconds')
        return found

    assert run() == run()


def test_the_source_columns_are_found_through_stars_and_ctes() -> None:
    """A staging step selects every column of the source and renames some; the columns the later
    steps read are the source's, typed by how they are used."""
    sql = (
        'WITH source AS (SELECT * FROM kp_src.raw_orders), '
        'renamed AS (SELECT id AS order_id, user_id AS customer_id, status FROM source) '
        "SELECT order_id, customer_id FROM renamed WHERE status = 'placed' AND order_id > 10"
    )
    result = synthesise_queries(sql, sql, key=['order_id'])
    assert result.tables == {'raw_orders': {'id': 'INTEGER', 'user_id': 'INTEGER', 'status': 'VARCHAR'}}
    assert result.counts() == {'unchanged': 2, 'changes': 0, 'unknown': 0}


def test_text_a_safe_cast_reads_is_searched_in_forms_that_do_not_parse() -> None:
    result = synthesise_queries(
        f'SELECT id, TRY_CAST(amount AS INTEGER) AS amount FROM {PAYMENTS}',
        f'SELECT id, COALESCE(TRY_CAST(amount AS INTEGER), 0) AS amount FROM {PAYMENTS}',
        key=['id'],
        databases=300,
        seconds=30,
    )
    assert result.tables['payments']['amount'] == 'VARCHAR'
    example = _example(result, 'amount')
    assert (example['before'], example['after']) == (None, 0)


def test_the_review_of_a_pull_request_carries_its_examples(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A pull request on a dbt project with no data at all: the review proves what cannot change
    and shows the smallest seed rows on which the base and the head differ."""
    root = tmp_path / 'shop'
    shutil.copytree(Path(__file__).parents[1] / 'examples' / 'jaffle_shop', root)
    git(root, 'init', '-q', '-b', 'main')
    (root / '.gitignore').write_text('konstruct-out/\n*.duckdb\n')
    commit(root, 'Add the shop', 'Ada', '2026-01-05T10:00:00+00:00')
    orders = root / 'models' / 'orders.sql'
    orders.write_text(
        orders.read_text().replace('sum(amount) as total_amount', 'sum(distinct amount) as total_amount')
    )
    commit(root, 'Count each payment amount once', 'Ada', '2026-01-06T10:00:00+00:00')
    Project(root).build()
    capsys.readouterr()
    code = main(
        [
            '--no-color',
            '-q',
            '-C',
            str(root),
            'verify',
            '--effect',
            '--base',
            'HEAD~1',
            '--synthesise',
            '--json',
        ]
    )
    assert code == 0
    document = json.loads(capsys.readouterr().out)
    (orders_model,) = [m for m in document['examples'] if m['model'] == 'orders']
    verdicts = {c['column']: c for c in orders_model['columns']}
    assert verdicts['amount']['status'] == 'changes'
    assert verdicts['amount']['example'] == {
        'tables': {
            'raw_orders': [{'id': 1, 'user_id': 1, 'order_date': '2024-01-01', 'status': 'a'}],
            'raw_payments': [
                {'id': 1, 'order_id': 1, 'payment_method': 'a', 'amount': 1},
                {'id': 2, 'order_id': 1, 'payment_method': 'a', 'amount': 1},
            ],
        },
        'rows': 3,
        'key': {'order_id': 1},
        'before': 0.02,
        'after': 0.01,
    }
    assert {c for c, v in verdicts.items() if v['status'] == 'unchanged'} == {
        ROWS,
        'order_id',
        'customer_id',
        'order_date',
        'status',
        'credit_card_amount',
        'coupon_amount',
        'bank_transfer_amount',
        'gift_card_amount',
    }
    assert document['warehouse'].startswith('data Konstruct made from the SQL')


def test_synthesise_is_one_of_the_data_effects_sources(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(['-C', str(tmp_path), 'verify', '--effect', '--synthesise']) == 2
    assert '--synthesise runs the change a pull request makes add --base' in ' '.join(capsys.readouterr().err.split())
    assert main(['-C', str(tmp_path), 'verify', '--effect', '--base', 'main', '--synthesise', '--seeds']) == 2
    assert '--synthesise and --seeds both say what to run on give one' in ' '.join(capsys.readouterr().err.split())
    assert main(['-C', str(tmp_path), 'verify', '--synthesise']) == 2
    assert '--synthesise makes the data --effect runs on add --effect' in ' '.join(capsys.readouterr().err.split())

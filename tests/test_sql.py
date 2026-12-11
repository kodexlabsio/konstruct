from __future__ import annotations

import contextlib
import datetime
import functools
import os
import random
import re
import subprocess
import sys
from typing import Any

import duckdb
import pytest
import sqlglot
from hypothesis import assume, example, given, settings
from hypothesis import strategies as st
from sqlglot import exp
from sqlglot.dialects.dialect import Dialect

from konstruct.analysis.identity import equivalent
from konstruct.core.sql import (
    DIALECTS,
    LINEAGE_FAILED,
    PARSE_ERRORS,
    UNRESOLVED,
    ColumnSource,
    StatementLineage,
    analyse,
    canonical_condition,
    dialect_for,
    file_relation,
    files_read,
    may_read_files,
    needs_quotes,
    plain_read,
    relations_named,
    strip_templating,
    without_readings,
)

SCHEMA = {
    'db.main.orders': {
        'id': 'int',
        'customer_id': 'int',
        'amount': 'int',
        'status': 'text',
        'ordered_at': 'date',
    },
    'db.main.customers': {'id': 'int', 'first_name': 'text', 'last_name': 'text'},
    'db.main.payments': {'id': 'int', 'order_id': 'int', 'amount': 'int', 'method': 'text'},
}

ORDERS = 'db.main.orders'
CUSTOMERS = 'db.main.customers'
PAYMENTS = 'db.main.payments'


def one(sql: str, **kwargs: object) -> StatementLineage:
    kwargs.setdefault('schema', SCHEMA)
    kwargs.setdefault('dialect', 'duckdb')
    kwargs.setdefault('default_catalog', 'db')
    kwargs.setdefault('default_db', 'main')
    results = analyse(sql, **kwargs)  # type: ignore[arg-type]
    assert len(results) == 1
    return results[0]


def src(relation: str, column: str, transform: str = 'direct') -> ColumnSource:
    return ColumnSource(relation, column, transform)  # type: ignore[arg-type]


def test_plain_select_with_alias() -> None:
    result = one('select id as order_id, amount from orders')
    assert result.kind == 'select'
    assert result.reads == [ORDERS]
    assert result.columns == {'order_id': [src(ORDERS, 'id')], 'amount': [src(ORDERS, 'amount')]}
    assert result.errors == []


def test_expression_is_marked_transformed() -> None:
    result = one('select amount / 100 as amount_dollars, upper(status) as status from orders')
    assert result.columns == {
        'amount_dollars': [src(ORDERS, 'amount', 'transformed')],
        'status': [src(ORDERS, 'status', 'transformed')],
    }


def test_ctes_chain_back_to_physical_columns() -> None:
    sql = """
    with source as (select * from orders),
    renamed as (select id as order_id, amount * 2 as doubled from source),
    final as (select order_id, doubled as total from renamed)
    select * from final
    """
    result = one(sql)
    assert result.reads == [ORDERS]
    assert result.columns == {
        'order_id': [src(ORDERS, 'id')],
        'total': [src(ORDERS, 'amount', 'transformed')],
    }


def test_a_macro_with_no_name_in_a_cte_is_recorded_and_the_columns_it_stands_for_reach_none() -> None:
    """A macro the sandbox did not know, unnamed in a CTE, may stand for the columns the final
    query names from it: the statement records it, and those columns reach no column."""
    sql = """
    with base as (select * from orders),
    fields as (select konstruct_macro(id, /* the columns */ 'list') from base),
    final as (select order_id, amount as total, konstruct_macro(id) as named from fields)
    select * from final
    """
    result = one(sql)
    assert result.macros == ["KONSTRUCT_MACRO(base.id, 'list')"]
    assert result.expressions['order_id'] == result.expressions['total'] == UNRESOLVED
    assert StatementLineage.from_dict(result.to_dict()).macros == result.macros
    assert one('select konstruct_macro(id) as named, id from orders').macros == []


def test_joins_resolve_each_column_to_its_own_table() -> None:
    sql = """
    select o.id as order_id, c.first_name || ' ' || c.last_name as customer_name, p.amount
    from orders as o
    left join customers c on o.customer_id = c.id
    join payments p on p.order_id = o.id
    """
    result = one(sql)
    assert sorted(result.reads) == sorted([ORDERS, CUSTOMERS, PAYMENTS])
    assert result.columns['order_id'] == [src(ORDERS, 'id')]
    assert sorted(result.columns['customer_name'], key=lambda s: s.column) == [
        src(CUSTOMERS, 'first_name', 'transformed'),
        src(CUSTOMERS, 'last_name', 'transformed'),
    ]
    assert result.columns['amount'] == [src(PAYMENTS, 'amount')]


def test_join_filter_and_group_columns_are_references() -> None:
    sql = """
    with o as (select * from orders)
    select o.customer_id, sum(p.amount) as total
    from o join payments p on p.order_id = o.id
    where o.status = 'completed'
    group by o.customer_id
    having count(*) > 1
    """
    result = one(sql)
    assert set(result.references) == {
        (PAYMENTS, 'order_id'),
        (ORDERS, 'id'),
        (ORDERS, 'status'),
        (ORDERS, 'customer_id'),
    }


def test_unused_columns_of_an_import_cte_are_not_references() -> None:
    result = one('with o as (select * from orders) select o.id from o')
    assert result.references == []


def test_select_star_expands_with_a_schema() -> None:
    result = one('select * from customers')
    assert list(result.columns) == ['id', 'first_name', 'last_name']
    assert result.columns['first_name'] == [src(CUSTOMERS, 'first_name')]


def test_qualified_star_in_a_join() -> None:
    result = one('select c.*, o.amount from customers c join orders o on o.customer_id = c.id')
    assert list(result.columns) == ['id', 'first_name', 'last_name', 'amount']
    assert result.columns['amount'] == [src(ORDERS, 'amount')]


def test_star_over_an_unknown_relation_uses_the_columns_the_query_asks_for() -> None:
    sql = """
    with source as (select * from raw.unknown_orders),
    renamed as (
        select id as order_id, order_total as order_total_cents, (order_total / 100)::numeric(16, 2) as order_total
        from source
    )
    select * from renamed
    """
    result = one(sql, schema={})
    relation = 'db.raw.unknown_orders'
    assert result.columns == {
        'order_id': [src(relation, 'id')],
        'order_total_cents': [src(relation, 'order_total')],
        'order_total': [src(relation, 'order_total', 'transformed')],
    }
    # The star's columns do not reach the output, which names each of its own: no warning.
    assert result.errors == []


@pytest.mark.parametrize(
    ('sql', 'warned'),
    [
        ('with s as (select * from raw.unknown) select id as a, name as b from s', False),
        ('select a from (select * from raw.unknown) s', False),
        ('with s as (select * from raw.unknown) select * from s', True),
        ('with s as (select * from raw.unknown), t as (select * from s) select * from t', True),
        ('with s as (select * from raw.unknown) select s.*, 1 as one from s', True),
        ('with s as (select * from raw.unknown) select a from s union all select * from raw.other', True),
        ('with s as (select * from raw.unknown) select * from (select a from s) x', False),
        # A subquery in the select list whose star is a column of the output, as an array of
        # structs or a struct, and a struct of a relation's star.
        (
            'select k.id, array(select as struct * from raw.unknown t where t.kid = k.id) as items '
            'from raw.other k',
            True,
        ),
        ('select k.id, (select as struct * from raw.unknown limit 1) as one from raw.other k', True),
        ('with a as (select * from raw.unknown) select struct(a.*) as s from a', True),
        ('select struct(t.*) as s from raw.unknown t', True),
        # A subquery in the select list that names its column, and a star an aggregate counts.
        ('select k.id, (select max(t.x) from raw.unknown t) as top from raw.other k', False),
        ('with a as (select * from raw.unknown) select count(*) as n from a', False),
    ],
)
def test_a_star_over_unknown_columns_is_warned_of_only_where_it_reaches_the_output(
    sql: str, warned: bool
) -> None:
    """A query's columns are all known when its output names each one, whatever a CTE or
    subquery's star reads on the way: a model that reads them then expands a star over it."""
    result = one(sql, schema={}, dialect='bigquery')
    assert any(e.startswith('SELECT * over relations with unknown columns') for e in result.errors) is warned


STAGED = {'db.raw.stg': {'id': 'int', 'amount': 'int'}, 'db.raw.other': {'id': 'int'}}


@pytest.mark.parametrize('schema', [STAGED, {}], ids=['known columns', 'unknown columns'])
@pytest.mark.parametrize(
    'sql',
    [
        'with x as (select * from raw.stg) select sum(amount) as total from x',
        'with x as (select * from raw.stg), y as (select * from x) select sum(y.amount) as total from y',
        'with x as (select * from raw.stg), y as (select * from x) select sum(amount) as total from (select * from y) z',
        'select sum(amount) as total from (select * from (select s.* from raw.stg s) y) z',
        'with x as (select * from raw.stg), o as (select * from raw.other) select sum(amount) as total from x',
        'with x as (select * from raw.stg) select sum(x.amount) as total from x join raw.other o on o.id = x.id',
        'with x as (select *, amount as kept from raw.stg) select sum(kept) as total from x',
    ],
)
def test_a_star_passes_on_the_column_through_ctes_and_subqueries(sql: str, schema: dict[str, Any]) -> None:
    result = one(sql, schema=schema)
    assert result.columns == {'total': [src('db.raw.stg', 'amount', 'transformed')]}
    assert result.expressions == {'total': 'SUM(db.raw.stg.amount)'}


def test_a_star_over_a_join_passes_on_the_column_from_the_relation_that_can_have_it() -> None:
    sql = 'with x as (select * from raw.other o join raw.stg s on o.id = s.id) select sum(amount) as total from x'
    result = one(sql, schema={'db.raw.other': {'id': 'int'}})
    assert result.columns == {'total': [src('db.raw.stg', 'amount', 'transformed')]}
    assert result.expressions == {'total': 'SUM(db.raw.stg.amount)'}


def test_a_star_passes_on_the_column_through_a_union() -> None:
    sql = """
    with x as (select * from raw.stg union all select *, 1 as extra from raw.stg2)
    select sum(amount) as total from x
    """
    result = one(sql, schema={})
    assert result.columns == {
        'total': [src('db.raw.stg', 'amount', 'transformed'), src('db.raw.stg2', 'amount', 'transformed')]
    }
    assert '*' not in result.expressions['total']


def test_a_star_over_a_join_of_unknown_relations_still_names_the_column() -> None:
    result = one(
        'with x as (select * from raw.a join raw.b on a.id = b.id) select sum(amount) as total from x'
    )
    assert '*' not in result.expressions['total']
    assert 'amount' in result.expressions['total']


def test_a_qualify_over_a_star_keeps_the_lineage_of_the_columns_it_passes_on() -> None:
    sql = """
    with latest as (
        select * from raw.events
        qualify row_number() over (partition by event_id order by loaded_at desc) = 1
    )
    select event_id, payload from latest
    """
    result = one(sql, schema={})
    assert result.columns == {
        'event_id': [src('db.raw.events', 'event_id')],
        'payload': [src('db.raw.events', 'payload')],
    }
    assert set(result.references) == {('db.raw.events', 'event_id'), ('db.raw.events', 'loaded_at')}
    assert result.conditions == [
        'QUALIFY: ROW_NUMBER() OVER (PARTITION BY db.raw.events.event_id ORDER BY db.raw.events.loaded_at DESC) = 1'
    ]


@pytest.mark.parametrize(
    ('sql', 'sources', 'conditions'),
    [
        (
            'with x as (select * from orders order by 1 limit 5) select sum(amount) as total from x',
            [ORDERS],
            ['LIMIT: 5', 'ORDER BY: 1'],
        ),
        (
            'with x as (select * from orders order by 2 desc limit 5) select sum(amount) as total from x',
            [ORDERS],
            ['LIMIT: 5', 'ORDER BY: 2 DESC'],
        ),
        (
            'select sum(amount) as total from (select distinct on (1) * from orders order by 1, 2) x',
            [ORDERS],
            ['DISTINCT ON: 1', 'ORDER BY: 1, 2'],
        ),
        (
            'with x as (select * from orders union all select * from payments order by 1 limit 5) '
            'select sum(amount) as total from x',
            [ORDERS, PAYMENTS],
            ['LIMIT: 5', 'ORDER BY: 1'],
        ),
        (
            'with x as (select * from orders union all (select * from payments order by 1 limit 5)) '
            'select sum(amount) as total from x',
            [ORDERS, PAYMENTS],
            ['LIMIT: 5', 'ORDER BY: 1'],
        ),
    ],
)
def test_a_position_over_a_star_of_unknown_columns_stays_the_position(
    sql: str, sources: list[str], conditions: list[str]
) -> None:
    # It names a column no one knows; selecting a column by name before the star must not move it.
    result = one(sql, schema={})
    assert not any(e.startswith('column lineage failed') for e in result.errors)
    assert result.columns == {'total': [src(relation, 'amount', 'transformed') for relation in sources]}
    assert result.references == []
    assert result.conditions == conditions


def test_a_star_over_relations_whose_columns_were_only_guessed_does_not_pick_one() -> None:
    # Other queries were seen to read id and amount of raw.src_a, which may have more columns.
    sql = 'with x as (select * from raw.src_a a join raw.src_b b on a.id = b.a_id) select region from x'
    schema = {'db.raw.src_a': {'id': 'UNKNOWN', 'amount': 'UNKNOWN'}}
    guessed = one(sql, schema=schema, guessed={'db.raw.src_a'})
    assert src('db.raw.src_a', 'region') in guessed.columns['region']
    known = one(sql, schema=schema)
    assert known.columns == {'region': [src('db.raw.src_b', 'region')]}


@pytest.mark.parametrize(
    ('sql', 'columns', 'warned'),
    [
        ('select o.region from raw.src_a o', {'region'}, False),
        ("select * from raw.src_a where region = 'x'", {'id', 'amount', 'region'}, True),
        (
            "with x as (select * from raw.src_a) select * from x where region = 'x'",
            {'id', 'amount', 'region'},
            True,
        ),
        (
            'with x as (select * from raw.src_a), y as (select * from x) select region from y',
            {'region'},
            False,
        ),
    ],
)
def test_a_relation_whose_columns_were_only_guessed_has_the_columns_a_query_names(
    sql: str, columns: set[str], warned: bool
) -> None:
    result = one(
        sql, schema={'db.raw.src_a': {'id': 'UNKNOWN', 'amount': 'UNKNOWN'}}, guessed={'db.raw.src_a'}
    )
    assert result.columns == {name: [src('db.raw.src_a', name)] for name in columns}
    # What a star selects from such a relation may not be all it has, and the warning says so
    # where the star's columns are the output's.
    star = ['SELECT * over relations with unknown columns: db.raw.src_a']
    assert result.errors == (star if warned else [])


@pytest.mark.parametrize(
    ('replace', 'expression'),
    [
        ('* replace (amount * 100 as amount)', 'SUM(db.main.orders.*)'),
        ('* rename (price as amount)', 'SUM(db.main.orders.*)'),
        ('* exclude (status)', 'SUM(db.main.orders.amount)'),
    ],
)
def test_a_star_that_replaces_or_renames_a_column_keeps_the_relation_in_its_formula(
    replace: str, expression: str
) -> None:
    result = one(f'with x as (select {replace} from orders) select sum(amount) as total from x', schema={})
    assert result.expressions == {'total': expression}


def test_a_star_that_renames_or_replaces_a_column_gives_its_source() -> None:
    renamed = one('with x as (select * rename (amount as amt) from orders) select amt from x', schema={})
    assert renamed.columns == {'amt': [src(ORDERS, 'amount')]}
    replaced = one(
        'with x as (select * replace (amount * 2 as amount) from orders) select amount from x', schema={}
    )
    assert replaced.columns == {'amount': [src(ORDERS, 'amount', 'transformed')]}


def test_the_work_through_a_chain_of_stars_grows_in_proportion_to_it(monkeypatch: pytest.MonkeyPatch) -> None:
    # Each star looked through every star below it again, for every column it passed on.
    import konstruct.core.sql as sql_module

    looked = 0
    star_sources = sql_module._star_sources

    def counted(scope: Any) -> Any:
        nonlocal looked
        looked += 1
        return star_sources(scope)

    monkeypatch.setattr(sql_module, '_star_sources', counted)

    def work(length: int) -> int:
        nonlocal looked
        ctes = ['c0 as (select * from raw.src)'] + [
            f'c{i} as (select * from c{i - 1} where k{i % 20} > 0)' for i in range(1, length)
        ]
        sql = f'with {", ".join(ctes)} select {", ".join(f"k{j}" for j in range(20))} from c{length - 1}'
        looked = 0
        result = one(sql, schema={})
        assert result.columns['k7'] == [src('db.raw.src', 'k7')]
        return looked

    assert work(32) <= 2.5 * work(16)


def test_select_star_without_a_schema_is_reported() -> None:
    result = one('select * from mystery', schema={})
    assert result.reads == ['db.main.mystery']
    assert result.columns == {}
    assert any('unknown columns' in e for e in result.errors)


def test_union_all_takes_columns_from_every_branch() -> None:
    sql = """
    select id, amount, 'order' as kind from orders
    union all
    select id, amount, 'payment' from payments
    """
    result = one(sql)
    assert result.columns['id'] == [src(ORDERS, 'id'), src(PAYMENTS, 'id')]
    assert result.columns['amount'] == [src(ORDERS, 'amount'), src(PAYMENTS, 'amount')]
    assert result.columns['kind'] == []


def test_window_function_columns_are_transformed_sources() -> None:
    sql = """
    select id,
           row_number() over (partition by customer_id order by ordered_at) as order_seq,
           sum(amount) over (partition by customer_id) as customer_total
    from orders
    """
    result = one(sql)
    assert result.columns['id'] == [src(ORDERS, 'id')]
    assert set(result.columns['order_seq']) == {
        src(ORDERS, 'customer_id', 'transformed'),
        src(ORDERS, 'ordered_at', 'transformed'),
    }
    assert set(result.columns['customer_total']) == {
        src(ORDERS, 'amount', 'transformed'),
        src(ORDERS, 'customer_id', 'transformed'),
    }


def test_qualify_clause_columns_are_references() -> None:
    sql = 'select id from orders qualify row_number() over (partition by customer_id order by id) = 1'
    assert (ORDERS, 'customer_id') in one(sql).references


def test_subquery_in_from() -> None:
    sql = 'select t.total from (select customer_id, sum(amount) as total from orders group by 1) t'
    result = one(sql)
    assert result.columns == {'total': [src(ORDERS, 'amount', 'transformed')]}
    assert (ORDERS, 'customer_id') in result.references


def test_aggregate_and_case() -> None:
    sql = """
    select customer_id,
           sum(case when method = 'card' then amount else 0 end) as card_amount
    from payments group by customer_id
    """
    result = one(sql, schema={PAYMENTS: {**SCHEMA[PAYMENTS], 'customer_id': 'int'}})
    assert set(result.columns['card_amount']) == {
        src(PAYMENTS, 'method', 'transformed'),
        src(PAYMENTS, 'amount', 'transformed'),
    }


def test_target_names_the_relation_a_select_writes() -> None:
    result = one('select id from orders', target='db.main.stg_orders')
    assert result.target == 'db.main.stg_orders'


def test_create_table_as_select() -> None:
    result = one('create table analytics.big_orders as select id, amount from orders where amount > 10')
    assert result.kind == 'create_table'
    assert result.target == 'db.analytics.big_orders'
    assert result.reads == [ORDERS]
    assert result.columns['amount'] == [src(ORDERS, 'amount')]
    assert result.references == [(ORDERS, 'amount')]


def test_create_view() -> None:
    result = one('create or replace view v_orders as select id from orders')
    assert result.kind == 'create_view'
    assert result.target == 'db.main.v_orders'


def test_insert_with_a_column_list_maps_by_position() -> None:
    result = one('insert into archive (order_key, value) select id, amount from orders')
    assert result.target == 'db.main.archive'
    assert result.columns == {'order_key': [src(ORDERS, 'id')], 'value': [src(ORDERS, 'amount')]}


def test_merge_and_delete_are_relation_level() -> None:
    merge = one(
        "merge into customers t using payments s on t.id = s.id when matched then update set first_name = 'x'"
    )
    assert merge.target == CUSTOMERS
    assert merge.reads == [PAYMENTS]
    delete = one('delete from orders where id in (select order_id from payments)')
    assert delete.target == ORDERS
    assert delete.reads == [PAYMENTS]


def test_later_statements_see_tables_created_earlier() -> None:
    sql = """
    create table tmp_totals as select customer_id, sum(amount) as total from orders group by 1;
    create table report as select * from tmp_totals;
    """
    results = analyse(sql, dialect='duckdb', schema=SCHEMA, default_catalog='db', default_db='main')
    assert [r.target for r in results] == ['db.main.tmp_totals', 'db.main.report']
    assert results[1].columns == {
        'customer_id': [src('db.main.tmp_totals', 'customer_id')],
        'total': [src('db.main.tmp_totals', 'total')],
    }


def test_unqualified_tables_without_defaults_use_bare_names() -> None:
    results = analyse('select a from t', dialect='postgres')
    assert results[0].reads == ['t']
    assert results[0].columns == {'a': [src('t', 'a')]}


def test_fully_qualified_names_win_over_defaults() -> None:
    result = one('select "ID" from "Other"."Sales"."Orders"')
    assert result.reads == ['other.sales.orders']


def test_snowflake_dialect() -> None:
    results = analyse(
        "select o.id, iff(o.amount > 0, 'y', 'n') as positive from raw.shop.orders o",
        dialect='snowflake',
    )
    assert results[0].reads == ['raw.shop.orders']
    assert results[0].columns['positive'] == [src('raw.shop.orders', 'amount', 'transformed')]


@pytest.mark.parametrize('upper', [False, True], ids=['as a build lists them', 'as Snowflake spells them'])
def test_snowflake_names_match_the_schema_in_either_case(upper: bool) -> None:
    # Snowflake folds unquoted names to upper case; a build lists them in lower case.
    schema = {k.upper(): {c.upper(): t for c, t in v.items()} for k, v in SCHEMA.items()} if upper else SCHEMA
    star = one('with x as (select * from orders) select * from x', dialect='snowflake', schema=schema)
    assert star.errors == []
    assert star.columns == {name: [src(ORDERS, name)] for name in SCHEMA[ORDERS]}
    sql = """
    select o.id from orders o
    where exists (select 1 from payments where order_id = o.id and method = 'card')
    """
    filtered = one(sql, dialect='snowflake', schema=schema)
    assert filtered.errors == []
    assert filtered.columns == {'id': [src(ORDERS, 'id')]}
    assert set(filtered.references) == {(PAYMENTS, 'order_id'), (PAYMENTS, 'method'), (ORDERS, 'id')}
    assert "WHERE: db.main.payments.order_id = db.main.orders.id AND db.main.payments.method = 'card'" in (
        filtered.conditions
    )


@pytest.mark.parametrize('dialect', ['snowflake', 'postgres', 'duckdb'])
@pytest.mark.parametrize(
    ('sql', 'schema', 'column'),
    [
        ('select o."id" from orders o', {ORDERS: {'id': 'int'}}, 'id'),
        ('select o."CustomerId" from orders o', {ORDERS: {'customerid': 'int'}}, 'customerid'),
        ('select o.customerid from orders o', {ORDERS: {'CustomerId': 'int'}}, 'customerid'),
        ('select "Amount" from orders', {ORDERS: {'Amount': 'int'}}, 'amount'),
    ],
)
def test_quoted_names_match_the_schema_in_any_case(
    sql: str, schema: dict[str, Any], column: str, dialect: str
) -> None:
    result = one(sql, dialect=dialect, schema=schema)
    assert result.errors == []
    assert result.columns == {column: [src(ORDERS, column)]}


def test_unparseable_sql_is_reported_not_raised() -> None:
    results = analyse('select from where (', dialect='duckdb', target='db.main.x')
    assert results[0].kind == 'unparsed'
    assert results[0].target == 'db.main.x'
    assert results[0].errors


@pytest.mark.parametrize(
    ('sql', 'dialect', 'error'),
    [
        (
            'select\n cast( as int) from t',
            'bigquery',
            'could not parse the SQL at line 2, column 14 (dialect bigquery): CAST is missing a required part',
        ),
        (
            'select\n\n cast(x int) from t',
            'bigquery',
            'could not parse the SQL at line 3, column 11 (dialect bigquery): Expected AS after CAST',
        ),
        (
            "select 1;\nselect 'abc from t",
            'duckdb',
            "could not parse the SQL at line 2, column 8 (dialect duckdb): could not tokenise it, as the ' "
            'there is never closed',
        ),
        (
            'select 1,\n  "abc from t',
            None,
            'could not parse the SQL at line 2, column 3 (dialect not set): could not tokenise it, as the " '
            'there is never closed',
        ),
        (
            'select (1 from t',
            None,
            'could not parse the SQL at line 1, column 14 (dialect not set): Expecting )',
        ),
    ],
)
def test_a_parse_error_says_where_without_the_parser_s_notation(
    sql: str, dialect: str | None, error: str
) -> None:
    """What the parser raises is said in words: the line, the column and the dialect, and its reason
    where that names no class of the parser's own, as a missing keyword does, or what stopped the
    tokenizer; never the SQL around it, which can hold a password."""
    [result] = analyse(sql, dialect=dialect)
    assert (result.kind, result.errors) == ('unparsed', [error])


def test_ddl_without_a_query_is_ignored() -> None:
    assert analyse('drop table if exists orders; set search_path = public', dialect='postgres') == []
    sql = "create schema if not exists reporting; create index ix on orders (id); create function f() returns int as 'select 1' language sql"
    assert analyse(sql, dialect='postgres') == []


def test_strip_templating() -> None:
    sql = "{% if x %}select 1{% endif %} from t where ds = '{{ ds }}' and d = {{ ds }}{# note #}"
    assert strip_templating(sql) == "select 1 from t where ds = '__konstruct__' and d = '__konstruct__'"
    sql = 'select a from {{ params.schema }}.orders join "{{ var }}".x on true where d = {{ ds }}'
    stripped = strip_templating(sql)
    assert (
        stripped
        == 'select a from __konstruct__.orders join "__konstruct__".x on true where d = \'__konstruct__\''
    )
    assert analyse(stripped, dialect='duckdb')[0].reads == ['__konstruct__.orders', '__konstruct__.x']


def test_round_trip_to_dict() -> None:
    result = one("select id as order_id from orders where status = 'x'")
    assert StatementLineage.from_dict(result.to_dict()) == result


@pytest.mark.parametrize(
    ('adapter', 'dialect'),
    [
        ('duckdb', 'duckdb'),
        ('postgres', 'postgres'),
        ('sqlserver', 'tsql'),
        ('Snowflake', 'snowflake'),
        ('presto', 'presto'),
        ('glue', None),
        ('vertica', None),
        (None, None),
    ],
)
def test_dialect_for(adapter: str | None, dialect: str | None) -> None:
    assert dialect_for(adapter) == dialect


STRUCTS = {'lake.sales.orders': {'id': 'bigint', 'customer': 'UNKNOWN'}}


@pytest.mark.parametrize(
    ('sql', 'dialect', 'expected'),
    [
        ('select o.customer.country as c from lake.sales.orders o', 'trino', ('customer.country', 'direct')),
        ('select customer.country as c from lake.sales.orders', 'trino', ('customer.country', 'direct')),
        (
            "select o.customer['country'] as c from lake.sales.orders o",
            'duckdb',
            ('customer.country', 'direct'),
        ),
        (
            'select upper(o.customer.address.city) as c from lake.sales.orders o',
            'trino',
            ('customer.address.city', 'transformed'),
        ),
        (
            'with x as (select customer from lake.sales.orders) select x.customer.country as c from x',
            'trino',
            ('customer.country', 'direct'),
        ),
        (
            'with y as (select customer.address as a from lake.sales.orders) select y.a.city as c from y',
            'trino',
            ('customer.address.city', 'direct'),
        ),
        ('select o.customer as c from lake.sales.orders o', 'trino', ('customer', 'direct')),
    ],
)
def test_struct_field_lineage(sql: str, dialect: str, expected: tuple[str, str]) -> None:
    [result] = analyse(sql, dialect=dialect, schema=STRUCTS)
    assert result.columns['c'] == [src('lake.sales.orders', *expected)]


def test_a_column_read_whole_and_by_field_gives_both() -> None:
    sql = 'select coalesce(o.customer.country, cast(o.customer as varchar)) as c from lake.sales.orders o'
    [result] = analyse(sql, dialect='trino', schema=STRUCTS)
    assert set(result.columns['c']) == {src('lake.sales.orders', 'customer', 'transformed')}


def test_struct_fields_in_filters_are_references() -> None:
    sql = (
        'with x as (select id, customer from lake.sales.orders) '
        "select id from x where x.customer.address.city = 'Leeds' and x.customer['country'] = 'UK'"
    )
    [result] = analyse(sql, dialect='duckdb', schema=STRUCTS)
    assert set(result.references) == {
        ('lake.sales.orders', 'customer.address.city'),
        ('lake.sales.orders', 'customer.country'),
    }


LISTS = {'db.s.orders': {'id': 'int', 'items': 'UNKNOWN', 'attrs': 'UNKNOWN'}}


@pytest.mark.parametrize(
    ('sql', 'dialect', 'expected'),
    [
        ('select o.items[1].sku as c from db.s.orders o', 'duckdb', ('items.sku', 'direct')),
        ('select o.items[1] as c from db.s.orders o', 'duckdb', ('items', 'direct')),
        ('select upper(o.items[1].sku) as c from db.s.orders o', 'duckdb', ('items.sku', 'transformed')),
        ('select i.sku as c from `db.s.orders` o, unnest(o.items) as i', 'bigquery', ('items.sku', 'direct')),
        (
            'select i.qty * 2 as c from `db.s.orders` o, unnest(o.items) as i',
            'bigquery',
            ('items.qty', 'transformed'),
        ),
        ('select unnest(items) as c from db.s.orders', 'duckdb', ('items', 'direct')),
        (
            'select t.item.sku as c from db.s.orders o cross join unnest(o.items) as t(item)',
            'duckdb',
            ('items.sku', 'direct'),
        ),
        ("select o.attrs['colour'] as c from db.s.orders o", 'duckdb', ('attrs.colour', 'direct')),
    ],
)
def test_list_and_map_lineage(sql: str, dialect: str, expected: tuple[str, str]) -> None:
    [result] = analyse(sql, dialect=dialect, schema=LISTS)
    assert result.columns['c'] == [src('db.s.orders', *expected)]


def test_list_elements_in_filters_are_references() -> None:
    [result] = analyse(
        "select id from db.s.orders o where o.items[1].sku = 'x'", dialect='duckdb', schema=LISTS
    )
    assert result.references == [('db.s.orders', 'items.sku')]


def test_source_order_does_not_depend_on_the_hash_seed() -> None:
    # sqlglot gathers a column's inputs in a set, so their order follows Python's string hashing,
    # which changes from one process to the next unless PYTHONHASHSEED is fixed.
    script = (
        'from konstruct.core.sql import analyse\n'
        "sql = \"select sum(case when payment_method = 'credit_card' then amount else 0 end) as cc, "
        'coalesce(refund, fee, amount, tax) as net from main.payments"\n'
        "[result] = analyse(sql, dialect='duckdb', schema={'main.payments': "
        "{'payment_method': 'TEXT', 'amount': 'INT', 'refund': 'INT', 'fee': 'INT', 'tax': 'INT'}})\n"
        'print([(name, [s.column for s in sources]) for name, sources in result.columns.items()])\n'
    )
    outputs = set()
    for seed in range(8):
        env = {**os.environ, 'PYTHONHASHSEED': str(seed)}
        done = subprocess.run(
            [sys.executable, '-c', script], env=env, capture_output=True, text=True, check=True
        )
        outputs.add(done.stdout)
    assert len(outputs) == 1, outputs


def test_canonical_expansion_leaves_the_statement_as_it_was() -> None:
    """Canonical forms swap columns into the analysed statement and back; the statement must be
    unchanged afterwards, including when an expansion fails part-way."""
    import sqlglot
    from sqlglot.lineage import lineage
    from sqlglot.optimizer.qualify import qualify

    from konstruct.core import sql as module

    for text in (
        'with c as (select x + 1 as a, y + 2 as b from t) select a * b as m from c',
        'select case when x > 0 then x else y end + coalesce(x, 1) as m from t',
        'select * from (select x * 2 as m from t) as s',
    ):
        tree = qualify(sqlglot.parse_one(text), validate_qualify_columns=False)
        build: Any = lineage
        node = build('m', tree, schema=None, copy=False, trim_selects=False)
        before = tree.sql()
        canonical = module.Canonical(None, None, None)
        assert canonical.node(node)
        assert tree.sql() == before
        failing = module.Canonical(None, None, None)
        real = failing.node
        calls: list[int] = []

        def flaky(child: Any, *args: Any, real: Any = real, calls: list[int] = calls) -> str:
            calls.append(1)
            if len(calls) == 2:
                raise RecursionError('deep')
            return str(real(child, *args))

        failing.node = flaky  # type: ignore[assignment]
        with contextlib.suppress(RecursionError):
            failing._expand(node)
        assert tree.sql() == before


# A bind parameter or a Snowflake stage where a relation's name belongs, which the parser accepts
# and sqlglot's qualify cannot normalise. Found by the SQL fuzz target.
PARAMETER_RELATIONS = [
    (None, 'select c from ?'),
    ('duckdb', 'select c from a.?'),
    ('postgres', 'select c from ? as t'),
    ('snowflake', 'select c from @p'),
    ('snowflake', 'select c from @p/x.csv'),
]


@pytest.mark.parametrize(('dialect', 'sql'), PARAMETER_RELATIONS)
def test_a_relation_named_by_a_parameter_has_no_column_lineage(dialect: str | None, sql: str) -> None:
    [result] = analyse(sql, dialect=dialect, target='db.schema.model')
    assert result.columns == {}
    assert result.errors == ['column lineage failed: a relation is named by a parameter or a stage']


CRASHES = [
    ('duckdb', '->'),
    ('duckdb', 'select ->'),
    ('duckdb', 'select a -> from t'),
    ('postgres', '#>'),
    ('bigquery', 'select {:}'),
    # sqlglot's Spark reader indexes past the end of a map with an odd number of arguments.
    ('spark', 'select map(1)'),
    ('databricks', 'select map(1, 2, 3)'),
]


@pytest.mark.parametrize(('dialect', 'sql'), CRASHES)
def test_sql_the_parser_fails_on_is_unparsed(dialect: str, sql: str) -> None:
    results = analyse(sql, dialect=dialect)
    assert [r.kind for r in results] == ['unparsed'] and results[0].errors


@pytest.mark.parametrize(
    ('message', 'reason'),
    [
        (
            "Cannot find column's source with index 14 in query: SELECT a.password AS p FROM t AS a",
            "Cannot find column's source with index 14 in the query",
        ),
        (
            "Could not find x in WITH s AS (SELECT 'hunter2' AS x) SELECT x FROM s",
            'Could not find x in the query',
        ),
        ('Unknown column: gtfs_dataset_key', 'Unknown column: gtfs_dataset_key'),
    ],
)
def test_a_lineage_failure_says_why_without_the_query(
    message: str, reason: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Some of sqlglot's messages quote the query whole, which can hold a password and would be
    written to REPORT.md: the reason is kept, the query is not."""
    import konstruct.core.sql as sql_module

    def fail(*args: object) -> None:
        raise sqlglot.errors.SqlglotError(message)

    monkeypatch.setattr(sql_module, '_column_lineage', fail)
    assert one('select id from orders').errors == [f'column lineage failed: {reason}']


@pytest.mark.parametrize(
    'sql',
    [
        'select * from (x {}) s',
        'select * from t, (x {}) s',
        'select * from t join (x {}) s on true',
        # The input the SQL fuzz target found, as it decodes it: the dialect, then the text.
        "i; from '__konstruct__'\n\n\x04,\n\n(xS\x7f\x7fdbz.schema\x7f\x7f\x7f\x7f\x7f\x7f\x7f\x7f\x7f\x7f"
        '{\x7f\x7f\x7f\x7f\x7f\x7f\x7f\x7f\x7f\x00\x00\x00}\x7fo)Y\x01;\x19\x00\x08\x00O;\x00\x00\x00\x00\x00'
        '\x19\x00\x00\x00\x00\x04<\x00',
    ],
)
def test_sql_that_fails_a_check_of_sqlglots_reports_its_lineage_failed(sql: str) -> None:
    # Snowflake parses `(x {})` as a subquery of a struct, which sqlglot's scopes assert is a query.
    results = analyse(sql, dialect='snowflake', target='db.schema.model')
    assert any(e.startswith('column lineage failed: STRUCT(') for r in results for e in r.errors)


@pytest.mark.parametrize(
    ('dialect', 'sql'),
    [
        (None, "select * from 'a;b'"),
        ('postgres', 'select * from "a;b"'),
        ('bigquery', 'create table x as select * from `a;b`'),
        # The input the SQL fuzz target found, as it decodes it: the dialect, then the text, up to
        # the statement `m @r` after it, which sqlglot no longer parses in Redshift from 30.35, so
        # that the whole input would fail to parse before qualify reads the names.
        (
            'redshift',
            "IIIIIIIII;;;;;;;;;;\x0b\nselect * from rena 'coupon', 'bank_tra;coupon',  rena 'co;\x7fupon', "
            "'bank_transfer'\x00\x00G\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00",
        ),
    ],
)
def test_a_relation_whose_name_holds_a_semicolon_reports_its_lineage_failed(
    dialect: str | None, sql: str
) -> None:
    # qualify names an unaliased relation's alias after it and parses that name again as SQL, where
    # `;` ends a statement: sqlglot raises a TypeError, not one of its own errors.
    results = analyse(sql, dialect=dialect, target='db.schema.model')
    failed = [r for r in results if any(e.startswith(LINEAGE_FAILED) for e in r.errors)]
    assert failed and all(r.columns == {} for r in failed)
    assert any(';' in read for r in failed for read in r.reads)


@pytest.mark.parametrize(('dialect', 'sql'), CRASHES)
def test_every_reader_of_sql_survives_what_the_parser_fails_on(dialect: str, sql: str) -> None:
    from konstruct.analysis import conflicts
    from konstruct.analysis.explain import Explainer
    from konstruct.core.graph import Graph
    from konstruct.engine.build import _filter_columns
    from konstruct.inputs import looker, powerbi, spark
    from konstruct.outputs import export
    from konstruct.semantics import ontology, ossie

    assert looker._derived_reads(sql, dialect) is None
    assert powerbi.native_reads(sql, dialect) is None
    assert spark.without_session_catalog(f'{sql} spark_catalog', dialect) == f'{sql} spark_catalog'
    assert _filter_columns(sql, dialect) is None
    assert conflicts.top_function(sql, dialect) is None
    assert export._subtype(sql, 'transformed', dialect) == 'TRANSFORMATION'
    assert ossie._tree(sql, dialect) is None
    graph = Graph()
    graph.meta['dialect'] = dialect
    assert Explainer(graph).namer.parse(sql) is None
    assert ontology.join_columns(graph, f'INNER JOIN: {sql}') == []


def test_a_filter_on_the_nullable_side_of_a_left_join_belongs_to_the_join() -> None:
    """A CTE's or subquery's filter on the side of a LEFT JOIN that may find no row decides which
    rows join: when the CTE only selects and filters, it is part of the join's ON, as a condition
    written there is; otherwise it is a LEFT JOIN WHERE. The same filter in the outer WHERE
    removes rows, and stays a WHERE. The nullable relations are named."""
    joined = one(
        'with c as (select id, first_name from db.main.customers where last_name is null) '
        'select o.id from db.main.orders o left join c on c.id = o.customer_id'
    )
    on = one(
        'select o.id from db.main.orders o left join db.main.customers c '
        'on c.id = o.customer_id and c.last_name is null'
    )
    outer = one(
        'select o.id from db.main.orders o left join db.main.customers c on c.id = o.customer_id '
        'where c.last_name is null'
    )
    grouped = one(
        'with c as (select id from db.main.customers where last_name is null group by id) '
        'select o.id from db.main.orders o left join c on c.id = o.customer_id'
    )
    both = 'LEFT JOIN ON: db.main.customers.id = db.main.orders.customer_id AND db.main.customers.last_name IS NULL'
    assert joined.conditions == on.conditions == [both]
    assert outer.conditions == [
        'LEFT JOIN ON: db.main.customers.id = db.main.orders.customer_id',
        'WHERE: db.main.customers.last_name IS NULL',
    ]
    assert grouped.conditions == [
        'GROUP BY: db.main.customers.id',
        'LEFT JOIN ON: db.main.customers.id = db.main.orders.customer_id',
        'LEFT JOIN WHERE: db.main.customers.last_name IS NULL',
    ]
    assert joined.nullable == on.nullable == outer.nullable == {'db.main.customers': 'LEFT'}
    assert StatementLineage.from_dict(joined.to_dict()) == joined


def test_an_inner_join_on_the_nullable_side_stays_an_inner_join() -> None:
    """Joining two relations and left joining the result is not left joining each in turn."""
    nested = one(
        'select o.id from db.main.orders o left join (select c.id from db.main.customers c '
        'join db.main.payments p on p.id = c.id) x on x.id = o.customer_id'
    )
    chained = one(
        'select o.id from db.main.orders o left join db.main.customers c on c.id = o.customer_id '
        'left join db.main.payments p on p.id = c.id'
    )
    assert 'JOIN ON: db.main.payments.id = db.main.customers.id' in nested.conditions
    assert 'LEFT JOIN ON: db.main.payments.id = db.main.customers.id' in chained.conditions
    assert nested.conditions != chained.conditions


def test_the_nullable_sides_of_right_and_full_joins_and_a_relation_read_twice() -> None:
    """A filter of the one query on the side of a RIGHT JOIN that may find no row is part of its
    ON, as it is of the LEFT JOIN of its sides the other way round. Under a FULL JOIN it is that
    side's, and not the same as a condition in the ON, which keeps the unmatched rows of both sides."""
    right = one(
        'select c.id from (select * from db.main.orders where amount > 0) o '
        'right join db.main.customers c on c.id = o.customer_id group by c.id'
    )
    assert right.conditions == [
        'GROUP BY: db.main.customers.id',
        'RIGHT JOIN ON: db.main.customers.id = db.main.orders.customer_id AND db.main.orders.amount > 0',
    ]
    assert right.nullable == {'db.main.orders': 'RIGHT'}
    full = one(
        'select 1 as x from db.main.orders o full join (select * from db.main.payments where amount > 0) p '
        'on p.order_id = o.id'
    )
    assert full.conditions == [
        'FULL JOIN ON: db.main.payments.order_id = db.main.orders.id',
        'FULL JOIN WHERE: db.main.payments.amount > 0',
    ]
    assert full.nullable == {'db.main.orders': 'FULL', 'db.main.payments': 'FULL'}
    # Read on the preserved side too, a relation's own rows decide the result.
    twice = one(
        'select o.id from db.main.orders o left join db.main.orders p on p.id = o.id '
        'left join (select order_id from db.main.payments where amount > 0 group by order_id) q '
        'on q.order_id = o.id'
    )
    # The joined reading of orders is on the nullable side, though orders is read on the other too.
    [joined] = [k for k in twice.nullable if k.startswith('db.main.orders#')]
    assert twice.nullable == {joined: 'LEFT', 'db.main.payments': 'LEFT'}
    assert joined.split('#')[1] not in twice.expressions['id']
    # A subquery in the joined side's filter, and a union's branches, are on that side too.
    inner = one(
        'select o.id from db.main.orders o left join (select id from db.main.customers '
        'where id in (select order_id from db.main.payments where amount > 0) '
        'union all select id from db.main.customers where first_name is null) c on c.id = o.customer_id'
    )
    assert 'LEFT JOIN WHERE: db.main.payments.amount > 0' in inner.conditions
    # Each branch reads customers: the filter is one reading's.
    filters = [c for c in inner.conditions if c.endswith('first_name IS NULL')]
    assert len(filters) == 1 and filters[0].startswith('LEFT JOIN WHERE: db.main."customers#')
    assert inner.nullable == {'db.main.customers': 'LEFT', 'db.main.payments': 'LEFT'}


def test_a_condition_before_a_window_or_a_limit_says_so() -> None:
    """A filter that a window function, QUALIFY or LIMIT sees the rows of changes what they give,
    so where it is applied is part of it; a filter after them, or across a plain projection, is
    a WHERE as before."""
    numbered = 'select id, amount, row_number() over (order by amount) as rn from db.main.orders'
    inside = one(f'{numbered} where amount > 0')
    nested = one(
        f'select * from ({numbered.replace("db.main.orders", "(select * from db.main.orders where amount > 0) o")}) x'
    )
    outside = one(f'select * from ({numbered}) x where amount > 0')
    assert inside.conditions == nested.conditions == ['WHERE BEFORE WINDOW: db.main.orders.amount > 0']
    assert outside.conditions == ['WHERE: db.main.orders.amount > 0']
    assert inside.read_before == {'db.main.orders': ['WINDOW']}
    limited = one(
        'select * from (select id from db.main.orders where amount > 0 order by id limit 10 offset 5) x '
        'where id > 1'
    )
    assert limited.conditions == [
        'LIMIT: 10',
        'OFFSET: 5',
        'ORDER BY: db.main.orders.id',
        'WHERE BEFORE LIMIT: db.main.orders.amount > 0',
        'WHERE: db.main.orders.id > 1',
    ]
    qualified = one(
        'select id from db.main.orders where amount > 0 qualify row_number() over (order by id) = 1 limit 3'
    )
    assert qualified.conditions == [
        'LIMIT: 3',
        'QUALIFY BEFORE LIMIT: ROW_NUMBER() OVER (ORDER BY db.main.orders.id) = 1',
        'WHERE BEFORE WINDOW, LIMIT: db.main.orders.amount > 0',
    ]


def test_distinct_set_operations_and_group_by_all_are_conditions() -> None:
    """Each decides which rows there are: DISTINCT, UNION (not UNION ALL), INTERSECT and EXCEPT,
    and the keys GROUP BY ALL groups by."""
    assert one('select distinct customer_id, status from db.main.orders').conditions == [
        'DISTINCT: db.main.orders.customer_id, db.main.orders.status'
    ]
    assert one(
        'select distinct on (customer_id) customer_id, amount from db.main.orders order by customer_id, amount desc'
    ).conditions == [
        'DISTINCT ON: db.main.orders.customer_id',
        'ORDER BY: db.main.orders.customer_id, db.main.orders.amount DESC',
    ]
    union = 'select id from db.main.orders union {} select id from db.main.payments'
    assert one(union.format('')).conditions == ['UNION: DISTINCT']
    assert one(union.format('all')).conditions == []
    assert one(union.replace('union {}', 'except')).conditions == ['EXCEPT: DISTINCT']
    assert one(union.replace('union {}', 'intersect all')).conditions == ['INTERSECT: ALL']
    grouped = one('select customer_id, status, sum(amount) as total from db.main.orders group by all')
    assert grouped.conditions == ['GROUP BY: db.main.orders.customer_id, db.main.orders.status']
    assert ('db.main.orders', 'status') in grouped.references


def test_each_column_lists_the_conditions_on_the_rows_it_is_computed_from() -> None:
    """A filter in a CTE shapes the rows of the columns computed through that CTE, not of a
    column a sibling CTE computes; and a filter on one branch of a UNION ALL holds on only that
    branch's rows, so on no column of the union."""
    statement = one(
        """
        with net as (select customer_id, sum(amount) as net from db.main.orders where status <> 'returned'
                     group by customer_id),
             gross as (select customer_id, sum(amount) as gross from db.main.orders group by customer_id)
        select net.customer_id, net.net, gross.gross from net join gross on gross.customer_id = net.customer_id
        """
    )
    # orders is read twice, so each reading is named: the claims are on the named texts.
    assert all('orders#' in c for c in statement.conditions)
    held = {
        name: [_unread(statement.conditions[i]) for i in found]
        for name, found in statement.row_conditions.items()
    }
    returned = "WHERE: db.main.orders.status <> 'returned'"
    assert returned in held['net'] and returned in held['customer_id']
    assert returned not in held['gross']
    assert 'GROUP BY: db.main.orders.customer_id' in held['gross']
    union = one(
        "select customer_id, amount from db.main.orders where status = 'x' "
        'union all select customer_id, amount from db.main.orders'
    )
    assert union.row_conditions == {'customer_id': [], 'amount': []}
    single = one("select customer_id, sum(amount) as a from db.main.orders where status = 'x' group by 1")
    assert single.row_conditions == {'customer_id': [0, 1], 'a': [0, 1]}
    assert StatementLineage.from_dict(statement.to_dict()).row_conditions == statement.row_conditions


def test_the_filters_that_shape_a_columns_rows_are_those_on_its_way() -> None:
    """A filter in the CTE a column is computed through shapes its rows, on one of its inputs as
    much as on all of them; one in a CTE beside it, left joined, does not."""
    statement = one(
        """
        with o as (select customer_id, count(*) as n from db.main.orders group by customer_id),
             p as (select orders.customer_id, sum(payments.amount) as total
                   from db.main.payments payments left join db.main.orders orders on payments.order_id = orders.id
                   where orders.status <> 'returned' group by orders.customer_id)
        select cu.id, o.n, p.total from db.main.customers cu
        left join o on o.customer_id = cu.id left join p on p.customer_id = cu.id
        """
    )

    def shaped(name: str) -> list[str]:
        return [_unread(statement.conditions[i]) for i in statement.shaped_by[name]]

    returned = "LEFT JOIN WHERE: db.main.orders.status <> 'returned'"
    assert returned in shaped('total') and returned not in shaped('n')
    pairs = one(
        'select o.id, o.amount + p.amount as total from db.main.orders o left join db.main.orders p '
        "on true where p.status <> 'void'"
    )
    void = next(i for i, c in enumerate(pairs.conditions) if 'void' in c)
    # The filter holds on one input of two: no condition of every input, but it shapes the rows.
    assert void not in pairs.row_conditions['total'] and void in pairs.shaped_by['total']
    assert StatementLineage.from_dict(statement.to_dict()).shaped_by == statement.shaped_by


ROWS_SHAPED = """
    attach ':memory:' as db;
    use db;
    create table orders as select * from (values
        (1, 1, 5, 'paid', date '2024-01-01'), (2, 1, 1, 'paid', date '2024-01-02'),
        (3, 2, 7, 'placed', date '2024-01-03'), (4, 3, 2, 'paid', date '2024-01-04'),
        (5, 3, 9, 'returned', date '2024-01-05'), (6, 4, 3, 'placed', date '2024-01-06')
    ) as t(id, customer_id, amount, status, ordered_at);
    create table payments as select * from (values (1, 1, 5, 'card'), (2, 1, -1, 'card'), (3, 2, 1, 'cash'))
        as t(id, order_id, amount, method);
    create table customers as select * from (values (1, 'a', 'b'), (2, 'c', 'd')) as t(id, first_name, last_name);
"""
"""Orders, payments and customers on which each clause the cases below name changes ``n``."""

PAID = "with t as (select * from orders where status = 'paid') "
UNPAID = 'with t as (select * from orders) '
NO_INPUT: list[tuple[str, dict[str, str], dict[str, str]]] = [
    # (the statement, for a word of each condition that shapes ``n`` the statement without that
    # clause or with another, and the same for each condition that does not)
    (PAID + 'select count(*) as n from t', {"'paid'": UNPAID + 'select count(*) as n from t'}, {}),
    (PAID + 'select count(1) as n from t', {"'paid'": UNPAID + 'select count(1) as n from t'}, {}),
    (PAID + 'select 1 as n from t', {"'paid'": UNPAID + 'select 1 as n from t'}, {}),
    (PAID + 'select sum(1) as n from t', {"'paid'": UNPAID + 'select sum(1) as n from t'}, {}),
    (
        PAID + 'select row_number() over () as n from t',
        {"'paid'": UNPAID + 'select row_number() over () as n from t'},
        {},
    ),
    (
        PAID + ', u as (select * from t where amount > 1) select count(*) as n from u',
        {
            "'paid'": UNPAID + ', u as (select * from t where amount > 1) select count(*) as n from u',
            '> 1': PAID + ', u as (select * from t) select count(*) as n from u',
        },
        {},
    ),
    (
        "select count(*) as n from (select * from orders where status = 'paid') s",
        {"'paid'": 'select count(*) as n from (select * from orders) s'},
        {},
    ),
    (
        "select count(*) as n from (select id from orders where status = 'paid' "
        'union all select id from orders where amount > 5) u',
        {
            "'paid'": 'select count(*) as n from (select id from orders '
            'union all select id from orders where amount > 5) u',
            '> 5': "select count(*) as n from (select id from orders where status = 'paid' "
            'union all select id from orders) u',
        },
        {},
    ),
    (
        "select count(*) as n from (select customer_id from orders where status = 'paid' "
        'union select customer_id from orders where amount > 5) u',
        {
            "'paid'": 'select count(*) as n from (select customer_id from orders '
            'union select customer_id from orders where amount > 5) u',
            '> 5': "select count(*) as n from (select customer_id from orders where status = 'paid' "
            'union select customer_id from orders) u',
            'DISTINCT': "select count(*) as n from (select customer_id from orders where status = 'paid' "
            'union all select customer_id from orders where amount > 5) u',
        },
        {},
    ),
    (
        PAID + 'select count(*) as n from t where amount > 1',
        {
            "'paid'": UNPAID + 'select count(*) as n from t where amount > 1',
            '> 1': PAID + 'select count(*) as n from t',
        },
        {},
    ),
    (
        'with t as (select o.id from orders o join payments p on p.order_id = o.id) select count(*) as n from t',
        {'JOIN ON': 'with t as (select o.id from orders o) select count(*) as n from t'},
        {},
    ),
    (
        'with p as (select * from payments where amount > 0) '
        'select count(*) as n from orders o left join p on p.order_id = o.id',
        {
            'LEFT JOIN ON': 'with p as (select * from payments) '
            'select count(*) as n from orders o left join p on p.order_id = o.id'
        },
        {},
    ),
    (
        'with p as (select * from payments where amount > 0) '
        'select o.id, count(*) over () as n from orders o join p on p.order_id = o.id',
        {
            'JOIN ON': 'with p as (select * from payments where amount > 0) '
            'select o.id, count(*) over () as n from orders o, p',
            '> 0': 'with p as (select * from payments) '
            'select o.id, count(*) over () as n from orders o join p on p.order_id = o.id',
        },
        {},
    ),
    (
        PAID + 'select count(*) as n from t a join t b on a.customer_id = b.customer_id',
        {
            "'paid'": UNPAID + 'select count(*) as n from t a join t b on a.customer_id = b.customer_id',
            'JOIN ON': PAID + 'select count(*) as n from t a, t b',
        },
        {},
    ),
    (
        'with t as (select customer_id from orders group by customer_id) select count(*) as n from t',
        {'GROUP BY': 'with t as (select customer_id from orders) select count(*) as n from t'},
        {},
    ),
    (
        'with t as (select customer_id from orders group by customer_id having count(*) > 1) '
        'select count(*) as n from t',
        {
            'HAVING': 'with t as (select customer_id from orders group by customer_id) select count(*) as n from t',
            'GROUP BY': 'with t as (select customer_id from orders group by customer_id, id '
            'having count(*) > 1) select count(*) as n from t',
        },
        {},
    ),
    (
        'with t as (select * from orders qualify row_number() over (partition by customer_id order by id) = 1) '
        'select count(*) as n from t',
        {'QUALIFY': 'with t as (select * from orders) select count(*) as n from t'},
        {},
    ),
    (
        'with t as (select distinct customer_id from orders) select count(*) as n from t',
        {'DISTINCT': 'with t as (select customer_id from orders) select count(*) as n from t'},
        {},
    ),
    (
        # How many rows a LIMIT leaves is the same whichever it picks: its ORDER BY does not shape a count.
        'with t as (select * from orders order by amount limit 2) select count(*) as n from t',
        {'LIMIT': 'with t as (select * from orders order by amount) select count(*) as n from t'},
        {
            'ORDER BY': 'with t as (select * from orders order by amount desc limit 2) select count(*) as n from t'
        },
    ),
    (
        # Which rows it picks are filtered above, so its ORDER BY shapes the count.
        "with t as (select * from orders order by amount limit 3) select count(*) as n from t where status = 'paid'",
        {
            'LIMIT': "with t as (select * from orders order by amount) select count(*) as n from t where status = 'paid'",
            'ORDER BY': 'with t as (select * from orders order by amount desc limit 3) '
            "select count(*) as n from t where status = 'paid'",
            "'paid'": 'with t as (select * from orders order by amount limit 3) select count(*) as n from t',
        },
        {},
    ),
    (
        # An aggregate with no GROUP BY makes one row, however many it reads.
        "select count(*) as n from (select max(amount) as m from orders where status = 'paid') s",
        {},
        {"'paid'": 'select count(*) as n from (select max(amount) as m from orders) s'},
    ),
]


def _check_shaping(sql: str, shaping: dict[str, str], not_shaping: dict[str, str], key: str = '') -> None:
    """``n`` of ``sql`` is shaped by the conditions ``shaping`` names, each by a word of it, and by
    no other: on :data:`ROWS_SHAPED`, the statement each maps to, without that clause or with
    another, gives another ``n``, and each statement ``not_shaping`` maps to gives the same. With a
    ``key``, a column of each statement, ``n`` is compared by the values it takes for each key,
    however many rows have them."""
    statement = one(sql)
    words = {**shaping, **not_shaping}

    def word(condition: str) -> str:
        [found] = [w for w in words if w in condition]
        return found

    shaped = {word(statement.conditions[i]) for i in statement.shaped_by['n']}
    assert shaped == set(shaping)
    assert {word(c) for c in statement.conditions} == set(words)
    connection = duckdb.connect()
    connection.execute(ROWS_SHAPED)

    def values(query: str) -> list[Any]:
        selected = f'distinct {key}, n' if key else 'n'
        return sorted(connection.execute(f'select {selected} from ({query}) as q').fetchall(), key=repr)

    assert all(values(other) != values(sql) for other in shaping.values())
    assert all(values(other) == values(sql) for other in not_shaping.values())


@pytest.mark.parametrize(('sql', 'shaping', 'not_shaping'), NO_INPUT)
def test_a_value_that_reads_no_column_is_shaped_by_the_rows_its_query_reads(
    sql: str, shaping: dict[str, str], not_shaping: dict[str, str]
) -> None:
    """A value that reads no column (``COUNT(*)``, ``COUNT(1)``, a constant, ``SUM(1)``,
    ``ROW_NUMBER() OVER ()``) is shaped by each clause that changes how many rows its query reads,
    in that query or in a CTE, subquery or UNION branch it reads rows from, and below a clause
    that picks some rows over others by each clause that picks them, as for a value that reads
    their columns. Each clause it is shaped by changes its value on some data, and each other
    clause does not on the same data."""
    _check_shaping(sql, shaping, not_shaping)


CASH = "with c as (select * from payments where method = 'cash') "
ANY_METHOD = 'with c as (select * from payments) '
IN_A_FILTER: list[tuple[str, dict[str, str], dict[str, str]]] = [
    (
        CASH + 'select count(*) as n from orders where id in (select order_id from c)',
        {
            "'cash'": ANY_METHOD + 'select count(*) as n from orders where id in (select order_id from c)',
            'IN (': CASH + 'select count(*) as n from orders',
        },
        {},
    ),
    (
        CASH + 'select o.id as n from orders o where o.id in (select order_id from c)',
        {
            "'cash'": ANY_METHOD + 'select o.id as n from orders o where o.id in (select order_id from c)',
            'IN (': CASH + 'select o.id as n from orders o',
        },
        {},
    ),
    (
        CASH + 'select count(*) as n from orders o where exists (select 1 from c where c.order_id = o.id)',
        {
            "'cash'": ANY_METHOD
            + 'select count(*) as n from orders o where exists (select 1 from c where c.order_id = o.id)',
            'EXISTS': CASH + 'select count(*) as n from orders o',
            'WHERE: db.main.payments.order_id': CASH
            + 'select count(*) as n from orders o where exists (select 1 from c)',
        },
        {},
    ),
    (
        CASH + 'select count(*) as n from orders where amount > (select max(amount) from c)',
        {
            "'cash'": ANY_METHOD
            + 'select count(*) as n from orders where amount > (select max(amount) from c)',
            '> (': CASH + 'select count(*) as n from orders',
        },
        {},
    ),
    (
        CASH
        + ', t as (select * from orders where id in (select order_id from c)) select count(*) as n from t',
        {
            "'cash'": ANY_METHOD
            + ', t as (select * from orders where id in (select order_id from c)) select count(*) as n from t',
            'IN (': CASH + ', t as (select * from orders) select count(*) as n from t',
        },
        {},
    ),
    (
        # Whether a row exists follows how many the subquery gives, which its ORDER BY never changes.
        CASH
        + 'select count(*) as n from orders where exists (select 1 from c where amount > 0 order by id limit 1)',
        {
            "'cash'": "with c as (select * from payments where method = 'cheque') "
            'select count(*) as n from orders where exists (select 1 from c where amount > 0 order by id limit 1)',
            'LIMIT: db.main.payments.amount': CASH
            + 'select count(*) as n from orders where exists (select 1 from c where amount > 1 order by id limit 1)',
            'LIMIT: 1': CASH
            + 'select count(*) as n from orders where exists (select 1 from c where amount > 0 order by id limit 0)',
            'EXISTS': CASH + 'select count(*) as n from orders where false',
        },
        {
            'ORDER BY:': CASH + 'select count(*) as n from orders '
            'where exists (select 1 from c where amount > 0 order by id desc limit 1)'
        },
    ),
]


@pytest.mark.parametrize(('sql', 'shaping', 'not_shaping'), IN_A_FILTER)
def test_a_value_is_shaped_by_the_rows_a_subquery_in_its_filters_reads(
    sql: str, shaping: dict[str, str], not_shaping: dict[str, str]
) -> None:
    """A filter that reads a subquery (``IN``, ``EXISTS``, a comparison with a scalar subquery)
    decides its rows by what the subquery gives, so a value it shapes is shaped by the conditions
    of that subquery and of the CTEs and subqueries it reads rows from: by every one of them, or for
    an ``EXISTS``, by those that can change whether it gives a row."""
    _check_shaping(sql, shaping, not_shaping)


PAID_PAYMENTS = 'with p as (select * from payments where amount > 0) '
EVERY_PAYMENT = 'with p as (select * from payments) '
JOINED = ' from orders o join p on p.order_id = o.id'
COUNTING: list[tuple[str, dict[str, str], dict[str, str]]] = [
    (
        PAID_PAYMENTS + 'select count(*) filter (where o.amount > 1) as n' + JOINED,
        {
            '> 0': EVERY_PAYMENT + 'select count(*) filter (where o.amount > 1) as n' + JOINED,
            'JOIN ON': PAID_PAYMENTS + 'select count(*) filter (where o.amount > 1) as n from orders o, p',
        },
        {},
    ),
    (
        PAID_PAYMENTS + 'select count(*) over (partition by o.customer_id) as n' + JOINED,
        {
            '> 0': EVERY_PAYMENT + 'select count(*) over (partition by o.customer_id) as n' + JOINED,
            'JOIN ON': PAID_PAYMENTS
            + 'select count(*) over (partition by o.customer_id) as n from orders o, p',
        },
        {},
    ),
    (
        PAID_PAYMENTS + 'select row_number() over (order by o.id) as n' + JOINED,
        {
            '> 0': EVERY_PAYMENT + 'select row_number() over (order by o.id) as n' + JOINED,
            'JOIN ON': PAID_PAYMENTS + 'select row_number() over (order by o.id) as n from orders o, p',
        },
        {},
    ),
    (
        PAID_PAYMENTS + 'select sum(o.amount) as n' + JOINED,
        {
            '> 0': EVERY_PAYMENT + 'select sum(o.amount) as n' + JOINED,
            'JOIN ON': PAID_PAYMENTS + 'select sum(o.amount) as n from orders o, p',
        },
        {},
    ),
    (
        # A left join keeps each order, and a filter folded into its ON decides how many times.
        PAID_PAYMENTS + 'select sum(o.amount) as n from orders o left join p on p.order_id = o.id',
        {
            'LEFT JOIN ON': EVERY_PAYMENT
            + 'select sum(o.amount) as n from orders o left join p on p.order_id = o.id'
        },
        {},
    ),
    (
        # The largest amount is the same however many times an order is read.
        PAID_PAYMENTS + 'select max(o.amount) as n from orders o left join p on p.order_id = o.id',
        {},
        {'LEFT JOIN ON': EVERY_PAYMENT + 'select max(o.amount) as n from orders o left join p on true'},
    ),
    (
        PAID_PAYMENTS + 'select count(distinct o.id) as n from orders o left join p on p.order_id = o.id',
        {},
        {
            'LEFT JOIN ON': EVERY_PAYMENT
            + 'select count(distinct o.id) as n from orders o left join p on true'
        },
    ),
    (
        # A join to a query grouped by the key it is joined on reads each order once, whichever
        # rows that query keeps.
        'with p as (select order_id, sum(amount) as paid from payments where amount < 6 group by order_id) '
        'select sum(o.amount) as n from orders o left join p on p.order_id = o.id',
        {
            'LEFT JOIN ON': 'with p as (select order_id, sum(amount) as paid from payments '
            'where amount < 6 group by order_id) select sum(o.amount) as n from orders o left join p on true',
            'GROUP BY': 'with p as (select order_id, amount as paid from payments where amount < 6) '
            'select sum(o.amount) as n from orders o left join p on p.order_id = o.id',
        },
        {
            '< 6': 'with p as (select order_id, sum(amount) as paid from payments where amount < 1 '
            'group by order_id) select sum(o.amount) as n from orders o left join p on p.order_id = o.id'
        },
    ),
    (
        'with p as (select order_id, sum(amount) as paid from payments where amount < 6 group by order_id) '
        'select count(*) as n from orders o left join p on p.order_id = o.id',
        {
            'LEFT JOIN ON': 'with p as (select order_id, sum(amount) as paid from payments '
            'where amount < 6 group by order_id) select count(*) as n from orders o left join p on true',
            'GROUP BY': 'with p as (select order_id, amount as paid from payments where amount < 6) '
            'select count(*) as n from orders o left join p on p.order_id = o.id',
        },
        {
            '< 6': 'with p as (select order_id, sum(amount) as paid from payments where amount < 1 '
            'group by order_id) select count(*) as n from orders o left join p on p.order_id = o.id'
        },
    ),
    (
        # A filter on another reading of orders decides how many times each order is summed.
        "select sum(a.amount) as n from orders a join orders b on a.customer_id = b.customer_id where b.status = 'paid'",
        {
            "'paid'": 'select sum(a.amount) as n from orders a join orders b on a.customer_id = b.customer_id',
            'JOIN ON': "select sum(a.amount) as n from orders a, orders b where b.status = 'paid'",
        },
        {},
    ),
]


@pytest.mark.parametrize(('sql', 'shaping', 'not_shaping'), COUNTING)
def test_a_value_that_counts_rows_is_shaped_by_the_rows_its_query_reads(
    sql: str, shaping: dict[str, str], not_shaping: dict[str, str]
) -> None:
    """An aggregate or window whose value follows how many times each row is read (``COUNT``,
    ``SUM``, ``ROW_NUMBER``), unlike ``MAX`` or a ``COUNT(DISTINCT ...)``, is shaped like
    ``COUNT(*)`` by the rows its query reads: by the conditions of a CTE or subquery joined to the
    one it reads, which decide how many rows match. A left join to a query grouped by the key it
    is joined on reads each row once, so that query's filters shape none of the values beside it."""
    _check_shaping(sql, shaping, not_shaping)


INNER_CASH = ' from orders o join c on c.order_id = o.id'
LEFT_CASH = ' from orders o left join c on c.order_id = o.id'
SPARED: list[tuple[str, dict[str, str], dict[str, str], str]] = [
    # (as for COUNTING, and the key ``n`` is compared by, if any)
    *(
        (
            CASH + f'select {value} as n' + INNER_CASH,
            {
                "'cash'": ANY_METHOD + f'select {value} as n' + INNER_CASH,
                'JOIN ON': CASH + f'select {value} as n from orders o, c',
            },
            {},
            '',
        )
        for value in (
            'max(o.amount)',
            'count(distinct o.amount)',
            'dense_rank() over (order by o.amount)',
            'first_value(o.amount) over (order by o.id)',
            'arg_max(o.id, o.amount)',
            'bool_and(o.amount < 2)',
            'approx_count_distinct(o.amount)',
        )
    ),
    *(
        (
            # Over a ROWS frame, an order read twice pushes another out of the frame.
            CASH + f'select o.id, {value} over (order by o.id desc rows between 1 preceding and current row) '
            'as n' + LEFT_CASH,
            {
                'LEFT JOIN ON': ANY_METHOD
                + f'select o.id, {value} over (order by o.id desc rows between 1 preceding and current row) '
                'as n' + LEFT_CASH
            },
            {},
            'id',
        )
        for value in ('min(o.amount)', 'first_value(o.amount)')
    ),
    *(
        (
            # A RANGE or GROUPS frame holds an order read twice twice, and no other order.
            CASH + f'select o.id, min(o.amount) over (order by o.id desc {frame} between 1 preceding and '
            'current row) as n' + LEFT_CASH,
            {},
            {
                'LEFT JOIN ON': ANY_METHOD
                + f'select o.id, min(o.amount) over (order by o.id desc {frame} between 1 preceding and '
                'current row) as n' + LEFT_CASH
            },
            'id',
        )
        for frame in ('range', 'groups')
    ),
    (
        # A filter on the side of a left join that can find no row decides which orders are read.
        CASH + 'select max(o.amount) as n' + LEFT_CASH + ' where c.id is not null',
        {
            'LEFT JOIN ON': ANY_METHOD + 'select max(o.amount) as n' + LEFT_CASH + ' where c.id is not null',
            'IS NULL': CASH + 'select max(o.amount) as n' + LEFT_CASH,
        },
        {},
        '',
    ),
    (
        CASH + 'select max(o.amount) as n' + LEFT_CASH + ' group by c.method',
        {
            'LEFT JOIN ON': ANY_METHOD + 'select max(o.amount) as n' + LEFT_CASH + ' group by c.method',
            'GROUP BY': CASH + 'select max(o.amount) as n' + LEFT_CASH,
        },
        {},
        '',
    ),
    *(
        (
            # A left join read only through the ON of another, which a filter reads, decides
            # through it which orders are read.
            CASH + 'select max(o.amount) as n' + LEFT_CASH + f' {join} where {read} is not null',
            {
                "'cash'": ANY_METHOD
                + 'select max(o.amount) as n'
                + LEFT_CASH
                + f' {join} where {read} is not null',
                word: CASH
                + 'select max(o.amount) as n'
                + LEFT_CASH
                + f' {join.partition(" on ")[0]} on true '
                f'where {read} is not null',
                'IS NULL': CASH + 'select max(o.amount) as n' + LEFT_CASH + f' {join}',
            },
            {},
            '',
        )
        for join, read, word in (
            ('left join customers d on d.id = c.order_id', 'd.id', 'customers.id ='),
            ('left join payments p2 on p2.id = c.id', 'p2.method', '.id = '),
        )
    ),
    (
        CASH
        + 'select max(o.amount) as n'
        + LEFT_CASH
        + ' left join c c2 on c2.id = c.id where c2.id is not null',
        {
            "'cash'": ANY_METHOD
            + 'select max(o.amount) as n'
            + LEFT_CASH
            + ' left join c c2 on c2.id = c.id where c2.id is not null',
            'order_id': CASH + 'select max(o.amount) as n from orders o left join c on true '
            'left join c c2 on c2.id = c.id where c2.id is not null',
            '.id = ': CASH
            + 'select max(o.amount) as n'
            + LEFT_CASH
            + ' left join c c2 on true where c2.id is not null',
            'IS NULL': CASH + 'select max(o.amount) as n' + LEFT_CASH + ' left join c c2 on c2.id = c.id',
        },
        {},
        '',
    ),
    *(
        (
            # DuckDB's top-n forms list an order once each time it is read.
            CASH + f'select {value} as n' + LEFT_CASH,
            {'LEFT JOIN ON': ANY_METHOD + f'select {value} as n' + LEFT_CASH},
            {},
            '',
        )
        for value in (
            'max(o.amount, 6)',
            'min(o.amount, 6)',
            'arg_max(o.id, o.amount, 6)',
            'min_by(o.id, o.amount, 6)',
        )
    ),
    (
        # DuckDB's PRODUCT, as SUM, follows how many times each order is read.
        CASH + 'select product(o.amount) as n' + LEFT_CASH,
        {'LEFT JOIN ON': ANY_METHOD + 'select product(o.amount) as n' + LEFT_CASH},
        {},
        '',
    ),
]


@pytest.mark.parametrize(('sql', 'shaping', 'not_shaping', 'key'), SPARED)
def test_a_value_the_same_however_many_times_a_row_is_read_is_shaped_by_which_rows_are(
    sql: str, shaping: dict[str, str], not_shaping: dict[str, str], key: str
) -> None:
    """``MAX``, ``COUNT(DISTINCT ...)``, ``DENSE_RANK`` and the like give the same value however
    many times each row is read, but not whichever rows are: an inner join and the filters of the
    query it joins decide whether a row is read at all, and so does the ON of a left join where a
    filter or the grouping reads the side that can find no row. Over a ROWS frame, how many times
    matters too."""
    _check_shaping(sql, shaping, not_shaping, key)


def test_a_chain_of_left_joins_a_filter_reads_the_end_of_decides_which_rows_are_read() -> None:
    """Each left join of a chain whose last side a filter reads decides, through the ONs after it,
    whether an order is read, and so shapes a ``MAX`` of the orders, however long the chain."""
    chain = ' '.join(f'left join c c{i} on c{i}.id = c{i - 1}.id' for i in range(1, 50))
    statement = one(
        CASH + f'select max(o.amount) as n from orders o left join c c0 on c0.order_id = o.id {chain} '
        'where c49.id is null'
    )
    assert len(statement.conditions) == 52
    assert statement.shaped_by['n'] == list(range(52))


FOUND = 'select o.id, {value} as n' + LEFT_CASH + ' left join customers d on d.id = {key}'
FOUND_THROUGH: list[tuple[str, dict[str, str], dict[str, str], str]] = [
    # (as for SPARED)
    *(
        (
            # The customer is found by the cash payment's order: no cash payment, no customer.
            CASH + FOUND.format(value=value, key=key) + after,
            {
                "'cash'": ANY_METHOD + FOUND.format(value=value, key=key) + after,
                'customers.id =': CASH
                + FOUND.format(value=value, key=key).partition(' on d.id')[0]
                + ' on true'
                + after,
            },
            {},
            'id',
        )
        for value, key, after in (
            ('d.first_name', 'c.order_id', ''),
            ('min(d.first_name) over ()', 'c.order_id', ''),
            ('d.first_name', 'coalesce(c.order_id, 2)', ''),
        )
    ),
    (
        CASH + 'select min(d.first_name) as n' + LEFT_CASH + ' left join customers d on d.id = c.order_id',
        {
            "'cash'": ANY_METHOD
            + 'select min(d.first_name) as n'
            + LEFT_CASH
            + ' left join customers d on d.id = c.order_id',
            'customers.id =': CASH
            + 'select min(d.first_name) as n'
            + LEFT_CASH
            + ' left join customers d on true',
        },
        {},
        '',
    ),
    (
        # A customer found by the order alone is the same whichever payments are found.
        CASH + FOUND.format(value='d.first_name', key='o.customer_id'),
        {
            'customers.id =': CASH
            + FOUND.format(value='d.first_name', key='o.customer_id').partition(' on d.id')[0]
            + ' on true'
        },
        {"'cash'": ANY_METHOD + FOUND.format(value='d.first_name', key='o.customer_id')},
        'id',
    ),
    (
        # Through each ON in turn: the customer's orders are found by the customer.
        CASH
        + FOUND.format(value='e.amount', key='c.order_id')
        + ' left join orders e on e.customer_id = d.id',
        {
            "'cash'": ANY_METHOD
            + FOUND.format(value='e.amount', key='c.order_id')
            + ' left join orders e on e.customer_id = d.id',
            '= db.main.payments.order_id': CASH
            + 'select o.id, e.amount as n'
            + LEFT_CASH
            + ' left join customers d on true left join orders e on e.customer_id = d.id',
            'customer_id =': CASH
            + FOUND.format(value='e.amount', key='c.order_id')
            + ' left join orders e on true',
        },
        {},
        'id',
    ),
    (
        # A RIGHT JOIN is the LEFT JOIN of its sides reversed.
        CASH + 'select o.id, d.first_name as n from c right join orders o on c.order_id = o.id '
        'left join customers d on d.id = c.order_id',
        {
            "'cash'": ANY_METHOD
            + 'select o.id, d.first_name as n from c right join orders o on c.order_id = o.id '
            'left join customers d on d.id = c.order_id',
            'customers.id =': CASH
            + 'select o.id, d.first_name as n from c right join orders o on c.order_id = o.id '
            'left join customers d on true',
        },
        {},
        'id',
    ),
]


@pytest.mark.parametrize(('sql', 'shaping', 'not_shaping', 'key'), FOUND_THROUGH)
def test_a_left_join_shapes_the_values_of_the_sides_found_through_its_on(
    sql: str, shaping: dict[str, str], not_shaping: dict[str, str], key: str
) -> None:
    """A side a left join finds by an ON that reads the side of an earlier left join is found
    through what that side holds, NULL where its ON found no row: the earlier ON, and the filters
    folded into it, shape the values read from the later side, and through each ON in turn those
    of the sides found after it. A side whose ON reads neither is not shaped by them."""
    _check_shaping(sql, shaping, not_shaping, key)


def test_an_on_that_shapes_a_side_found_through_it_holds_there_only_if_it_rejects_null() -> None:
    """``COALESCE`` finds a customer where the cash payment's ON found no row, so that ON shapes
    the customer's values without holding on their rows."""
    statement = one(CASH + FOUND.format(value='d.first_name', key='coalesce(c.order_id, 2)'))
    cash = next(i for i, c in enumerate(statement.conditions) if "'cash'" in c)
    assert cash in statement.shaped_by['n'] and cash not in statement.row_conditions['n']


KEPT = 'select o.id, o.amount as n' + LEFT_CASH
CASH_RIGHT = 'select o.id, o.amount as n from c right join orders o on c.order_id = o.id'
CASH_FULL = (
    "select o.id, o.amount as n from orders o full join payments p on p.order_id = o.id and p.method = 'cash'"
)
ANY_FULL = 'select o.id, o.amount as n from orders o full join payments p on p.order_id = o.id'
KEPT_BY: list[tuple[str, dict[str, str], dict[str, str], str]] = [
    # (as for SPARED)
    *(
        (
            # A filter that reads the side that can find no row decides which orders are kept: an
            # order is kept or dropped by what the ON finds for it, or that it finds none.
            CASH + KEPT + f' where {where}',
            {"'cash'": ANY_METHOD + KEPT + f' where {where}', word: CASH + KEPT},
            {},
            'id',
        )
        for where, word in (
            ('c.id is not null', 'NOT '),
            ('c.id is null', 'IS NULL'),
            ('coalesce(c.amount, 0) = 0', 'COALESCE'),
        )
    ),
    (
        # So does a filter that reads a side found through the ON.
        CASH + KEPT + ' left join customers d on d.id = c.order_id where d.id is not null',
        {
            "'cash'": ANY_METHOD
            + KEPT
            + ' left join customers d on d.id = c.order_id where d.id is not null',
            '= db.main.payments.order_id': CASH
            + KEPT
            + ' left join customers d on true where d.id is not null',
            'NOT ': CASH + KEPT + ' left join customers d on d.id = c.order_id',
        },
        {},
        'id',
    ),
    (
        # And an inner join's ON, which drops the rows it finds nothing for.
        CASH + KEPT + ' join customers d on d.id = c.order_id and d.id = o.customer_id',
        {
            "'cash'": ANY_METHOD + KEPT + ' join customers d on d.id = c.order_id and d.id = o.customer_id',
            'customers.id': CASH + KEPT + ' join customers d on true',
        },
        {},
        'id',
    ),
    (
        CASH + KEPT + ' right join customers e on e.id = c.order_id',
        {
            "'cash'": ANY_METHOD + KEPT + ' right join customers e on e.id = c.order_id',
            'customers.id': CASH + KEPT + ' right join customers e on true',
        },
        {},
        'id',
    ),
    (
        CASH + KEPT + ' qualify count(c.id) over (partition by o.id) = 0',
        {
            "'cash'": ANY_METHOD + KEPT + ' qualify count(c.id) over (partition by o.id) = 0',
            'QUALIFY': CASH + KEPT,
        },
        {},
        'id',
    ),
    (
        # A LIMIT picks rows by how many there are, which the ON decides.
        CASH + KEPT + ' order by o.id limit 3',
        {
            "'cash'": ANY_METHOD + KEPT + ' order by o.id limit 3',
            'LIMIT: 3': CASH + KEPT + ' order by o.id',
            'ORDER BY': CASH + KEPT + ' order by o.id desc limit 3',
        },
        {},
        'id',
    ),
    (
        CASH + CASH_RIGHT + ' where c.id is not null',
        {"'cash'": ANY_METHOD + CASH_RIGHT + ' where c.id is not null', 'NOT ': CASH + CASH_RIGHT},
        {},
        'id',
    ),
    (
        CASH_FULL + ' where p.id is not null',
        {"'cash'": ANY_FULL + ' where p.id is not null', 'NOT ': CASH_FULL},
        {},
        'id',
    ),
    # Every order is kept whatever the ON finds, where no clause that drops rows reads its side.
    (CASH + KEPT, {}, {"'cash'": ANY_METHOD + KEPT}, 'id'),
    (CASH + CASH_RIGHT, {}, {"'cash'": ANY_METHOD + CASH_RIGHT}, 'id'),
    (
        CASH + KEPT + " where o.status <> 'x'",
        {"'x'": CASH + KEPT + " where o.status <> 'paid'"},
        {"'cash'": ANY_METHOD + KEPT + " where o.status <> 'x'"},
        'id',
    ),
    (
        # The select list reads the sides the ONs find, and keeps every order.
        CASH + KEPT.replace(' as n', ' as n, d.first_name') + ' left join customers d on d.id = c.order_id',
        {},
        {
            "'cash'": ANY_METHOD
            + KEPT.replace(' as n', ' as n, d.first_name')
            + ' left join customers d on d.id = c.order_id',
            'customers.id': CASH
            + KEPT.replace(' as n', ' as n, d.first_name')
            + ' left join customers d on true',
        },
        'id',
    ),
]


@pytest.mark.parametrize(('sql', 'shaping', 'not_shaping', 'key'), KEPT_BY)
def test_a_left_join_whose_side_a_clause_that_drops_rows_reads_shapes_every_value(
    sql: str, shaping: dict[str, str], not_shaping: dict[str, str], key: str
) -> None:
    """Where a WHERE, an inner or RIGHT JOIN's ON, a QUALIFY or the like reads the side of a left
    join that can find no row, itself or through the ON of another, what the ON finds decides which
    rows of the other side are kept, so the ON and the filters folded into it shape every value.
    So does a LIMIT, which picks rows by how many the ON makes, and a FULL JOIN's ON shapes the
    values of both its sides. Where nothing that drops rows reads that side, every row of the other
    side is kept whatever the ON finds."""
    _check_shaping(sql, shaping, not_shaping, key)


FOUND_BY_O = 'select o.id, d.first_name as n' + LEFT_CASH + ' left join customers d on d.id = o.customer_id'
IN_PAYMENTS = ' and d.id in (select c.order_id from payments c{0})'
EXISTS_PAYMENT = ' and exists (select 1 from payments c where c.order_id = d.id{0})'
WITHIN: list[tuple[str, dict[str, str], dict[str, str], str]] = [
    # (as for SPARED)
    (
        # The subquery's ``c`` is its own reading of payments, not the side the cash ON finds.
        CASH + FOUND_BY_O + IN_PAYMENTS.format(' where c.amount > 1'),
        {
            'IN (': CASH + FOUND_BY_O,
            'WHERE: ': CASH + FOUND_BY_O + IN_PAYMENTS.format(''),
        },
        {"'cash'": ANY_METHOD + FOUND_BY_O + IN_PAYMENTS.format(' where c.amount > 1')},
        'id',
    ),
    (
        CASH + FOUND_BY_O + EXISTS_PAYMENT.format(' and c.amount > 1'),
        {
            'EXISTS': CASH + FOUND_BY_O,
            'WHERE: ': CASH + FOUND_BY_O + EXISTS_PAYMENT.format(''),
        },
        {"'cash'": ANY_METHOD + FOUND_BY_O + EXISTS_PAYMENT.format(' and c.amount > 1')},
        'id',
    ),
    (
        CASH
        + 'select max(o.amount) as n'
        + LEFT_CASH
        + ' where exists (select 1 from payments c where c.order_id = o.id)',
        {
            'EXISTS': CASH + 'select max(o.amount) as n' + LEFT_CASH,
            'WHERE: db': CASH
            + 'select max(o.amount) as n'
            + LEFT_CASH
            + ' where exists (select 1 from payments c)',
        },
        {
            "'cash'": ANY_METHOD
            + 'select max(o.amount) as n'
            + LEFT_CASH
            + ' where exists (select 1 from payments c where c.order_id = o.id)'
        },
        '',
    ),
    (
        # A correlated subquery that reads the side the cash ON finds reads it as the WHERE does.
        CASH + KEPT + ' where exists (select 1 from customers k where k.id = c.order_id)',
        {
            "'cash'": ANY_METHOD + KEPT + ' where exists (select 1 from customers k where k.id = c.order_id)',
            'EXISTS': CASH + KEPT,
            'WHERE: db': CASH + KEPT + ' where exists (select 1 from customers k)',
        },
        {},
        'id',
    ),
]


@pytest.mark.parametrize(('sql', 'shaping', 'not_shaping', 'key'), WITHIN)
def test_a_query_within_a_clause_reads_a_side_of_the_query_around_it_only_by_a_name_it_does_not_take(
    sql: str, shaping: dict[str, str], not_shaping: dict[str, str], key: str
) -> None:
    """A subquery in an ON or a filter that names one of its own relations as the query around it
    names a side reads its own relation, not that side, which it reads only where it names an alias
    none of its relations take, as a correlated subquery does."""
    _check_shaping(sql, shaping, not_shaping, key)


CASH_KEPT: list[tuple[str, str, bool]] = [
    # (a statement after CASH, the key ``n`` is compared by, if any, and whether the cash ON shapes
    # ``n``: whether, on ROWS_SHAPED, it is another without the cash filter)
    # A RIGHT JOIN keeps every customer, whatever the ON before it found.
    (
        'select d.id, d.first_name as n' + LEFT_CASH + ' right join customers d on d.id = c.order_id',
        'id',
        False,
    ),
    # The first row of each order is that order, however many times it is read.
    (KEPT + ' qualify row_number() over (partition by o.id order by o.amount) = 1', 'id', False),
    (
        'select o.id, o.amount as n, row_number() over (partition by o.id order by o.amount) as rn'
        + LEFT_CASH
        + ' qualify rn = 1',
        'id',
        False,
    ),
    # A HAVING over the largest amount keeps the same customers however many times an order is read.
    ('select o.customer_id as n' + LEFT_CASH + ' group by o.customer_id having max(o.amount) > 1', '', False),
    (
        'select o.customer_id, max(o.amount) as n'
        + LEFT_CASH
        + ' group by o.customer_id having max(o.amount) > 1',
        'customer_id',
        False,
    ),
    # A GROUP BY merges rows and drops none.
    ('select o.id, o.amount as n' + LEFT_CASH + ' group by o.id, o.amount, c.method', 'id', False),
    # A LEFT JOIN of a LATERAL subquery or a table function keeps every order.
    (
        KEPT + ' left join lateral (select id as x from customers where id = c.order_id) d on true',
        'id',
        False,
    ),
    (KEPT + ' left join unnest([c.amount, 1]) u(x) on true', 'id', False),
    # A DISTINCT ON picks a row of each order, and the customer is the order's whichever it is.
    (
        'select distinct on (o.id) o.id, d.first_name as n'
        + LEFT_CASH
        + ' left join customers d on d.id = o.customer_id order by o.id, c.amount',
        'id',
        False,
    ),
    # These pick rows by how many there are, or group by what the ON finds.
    ('select o.id, o.amount as n' + LEFT_CASH + ' group by o.id, o.amount having count(*) > 1', 'id', True),
    (KEPT + ' qualify row_number() over (order by o.id) <= 2', 'id', True),
    ('select max(o.amount) as n' + LEFT_CASH + ' group by c.method', '', True),
]


@pytest.mark.parametrize(('sql', 'key', 'shaped'), CASH_KEPT)
def test_a_clause_that_keeps_a_row_of_every_row_does_not_bring_a_left_joins_on(
    sql: str, key: str, shaped: bool
) -> None:
    """A RIGHT JOIN after a left join, a GROUP BY, a DISTINCT ON, a LEFT JOIN of a LATERAL subquery
    or a table function, or a HAVING or QUALIFY that neither reads the side the left join finds nor
    counts rows keeps a row of each row the left join keeps, whatever its ON finds, so the ON does
    not shape the values of the other sides. A HAVING or QUALIFY that counts rows, or a GROUP BY
    of what the ON finds under an aggregate, does."""
    statement = one(CASH + sql)
    cash = {i for i, c in enumerate(statement.conditions) if "'cash'" in c}
    assert bool(cash & set(statement.shaped_by['n'])) == shaped
    connection = duckdb.connect()
    connection.execute(ROWS_SHAPED)

    def values(query: str) -> list[Any]:
        selected = f'distinct {key}, n' if key else 'n'
        return sorted(connection.execute(f'select {selected} from ({query}) as q').fetchall(), key=repr)

    assert (values(CASH + sql) != values(ANY_METHOD + sql)) == shaped


def test_a_value_that_reads_columns_keeps_the_clauses_on_its_way() -> None:
    """Beside a value that reads no column, which is shaped by a CTE joined to its query, a value
    that reads columns is shaped only by the clauses on its own way to them."""
    statement = one(
        'with p as (select * from payments where amount > 0), '
        "c as (select * from customers where first_name = 'a') "
        'select o.id, count(*) over () as n from orders o join p on p.order_id = o.id '
        'left join c on c.id = o.customer_id'
    )

    def shaped(name: str) -> list[str]:
        return [_unread(statement.conditions[i]) for i in statement.shaped_by[name]]

    join = 'JOIN ON BEFORE WINDOW: db.main.payments.order_id = db.main.orders.id'
    left = (
        'LEFT JOIN ON BEFORE WINDOW: db.main.customers.id = db.main.orders.customer_id '
        "AND db.main.customers.first_name = 'a'"
    )
    paid = 'WHERE BEFORE WINDOW: db.main.payments.amount > 0'
    assert shaped('id') == [join]
    assert sorted(shaped('n')) == sorted([join, left, paid])


def _unread(condition: str) -> str:
    """A condition with each reading named by its relation."""
    label, _, text = condition.partition(': ')
    return f'{label}: {without_readings(text, "duckdb")}'


def _held(statement: StatementLineage, name: str) -> list[str]:
    return [statement.conditions[i] for i in statement.row_conditions[name]]


def test_a_condition_holds_on_a_value_only_where_it_holds_on_every_input() -> None:
    """A value computed from a filtered CTE and an unfiltered one (COALESCE, +), or from the
    branches of a UNION ALL in a subquery of which one is filtered, does not hold the filter."""
    returned = "WHERE: db.main.orders.status <> 'returned'"
    both = one(
        """
        with net as (select customer_id, sum(amount) as net from db.main.orders where status <> 'returned'
                     group by customer_id),
             gross as (select customer_id, sum(amount) as gross from db.main.orders group by customer_id)
        select gross.customer_id, coalesce(net.net, gross.gross) as either, net.net + gross.gross as plus,
               net.net as kept
        from gross left join net on net.customer_id = gross.customer_id
        """
    )
    assert not any("status <> 'returned'" in c for c in _held(both, 'either') + _held(both, 'plus'))
    assert any("status <> 'returned'" in c for c in _held(both, 'kept'))
    union = one(
        """
        select customer_id, sum(amount) as total from (
            select customer_id, amount from db.main.orders where status <> 'returned'
            union all
            select customer_id, amount from db.main.orders
        ) u group by customer_id
        """
    )
    assert returned not in _held(union, 'total')


def test_a_condition_above_a_window_or_an_aggregate_does_not_hold_on_its_inputs() -> None:
    """A filter on the query that reads a window's or an aggregate's value chooses rows of the
    result, not the rows the value was computed from."""
    window = one(
        """
        with w as (select customer_id, status, sum(amount) over (partition by customer_id) as total
                   from db.main.orders)
        select distinct customer_id, total from w where status <> 'returned'
        """
    )
    returned = "WHERE: db.main.orders.status <> 'returned'"
    assert returned in _held(window, 'customer_id')
    assert returned not in _held(window, 'total')
    # The relations that read it are told the value is a window's, so their filters do not hold on it.
    assert window.aggregated == ['total']
    assert StatementLineage.from_dict(window.to_dict()).aggregated == ['total']
    assert one('select customer_id, count(*) over () as n from db.main.orders').aggregated == ['n']
    assert one('select customer_id, amount from db.main.orders').aggregated == []
    grouped = one(
        'select customer_id, a from (select customer_id, sum(amount) as a from db.main.orders '
        "where status = 'x' group by 1) q where a > 0"
    )
    assert "WHERE: db.main.orders.status = 'x'" in _held(grouped, 'a')
    assert 'WHERE: (SUM(db.main.orders.amount)) > 0' not in _held(grouped, 'a')


MIRRORED_TABLES = {
    'db.main.a': {'id': 'int', 'x': 'int'},
    'db.main.b': {'id': 'int', 'y': 'int'},
    'db.main.c': {'id': 'int', 'z': 'int'},
    'db.main.d': {'id': 'int', 'w': 'int'},
}
MIRRORED_ROWS = (
    'create table a as select * from (values (1, 5), (2, -3), (3, 7), (4, 8), (5, 9)) v(id, x); '
    'create table b as select * from (values (1, 10), (2, 20), (3, 0), (5, 50)) v(id, y); '
    'create table c as select * from (values (1, 100), (2, -1), (3, 300), (4, 400), (6, 600)) v(id, z); '
)
# Two contents of d: one some rows of each other relation match, and one none does, under which an
# inner join of d empties every row the query makes, whatever the relations around it hold.
MIRRORED_DATA = (
    MIRRORED_ROWS + 'create table d as select * from (values (1, 1), (3, -2), (4, 4), (7, 70)) v(id, w)',
    MIRRORED_ROWS + 'create table d as select * from (values (9, -1)) v(id, w)',
)
# Each RIGHT JOIN, as a template of the conditions it is written with, those conditions, and the
# LEFT JOIN with its sides the other way round, which keeps the same rows.
MIRRORED: dict[str, tuple[str, tuple[str, ...], str]] = {
    'right join': (
        'select a.x, b.y from a right join b on {0}',
        ('a.id = b.id and a.x > 0',),
        'select a.x, b.y from b left join a on a.id = b.id and a.x > 0',
    ),
    'right outer join': (
        'select a.x, b.y from a right outer join b on {0} where {1}',
        ('a.id = b.id', 'b.y > 1'),
        'select a.x, b.y from b left outer join a on a.id = b.id where b.y > 1',
    ),
    'after an inner join': (
        'select a.x, c.z, b.y from a join c on {0} right join b on {1}',
        ('a.id = c.id', 'a.id = b.id'),
        'select s.x, s.z, b.y from b left join (select a.id, a.x, c.z from a join c on a.id = c.id) s '
        'on s.id = b.id',
    ),
    'after a left join': (
        'select a.x, c.z, b.y from a left join c on {0} right join b on {1}',
        ('a.id = c.id and c.z > 0', 'a.id = b.id'),
        'select s.x, s.z, b.y from b left join '
        '(select a.id, a.x, c.z from a left join c on a.id = c.id and c.z > 0) s on s.id = b.id',
    ),
    'of a filtered subquery': (
        'select s.x, b.y from (select * from a where {0}) s right join b on {1}',
        ('a.x > 0', 's.id = b.id'),
        'select s.x, b.y from b left join (select * from a where a.x > 0) s on s.id = b.id',
    ),
    'after a comma': (
        'select a.x, c.z, b.y from a, c right join b on {0}',
        ('c.id = b.id and c.z > 0',),
        'select a.x, c.z, b.y from a, b left join c on c.id = b.id and c.z > 0',
    ),
}


def _as_left(condition: str) -> str:
    """A condition with its label as the LEFT JOIN of the sides the other way round says it."""
    label, sep, text = condition.partition(': ')
    words = [w for w in label.split() if w != 'OUTER']
    if words[:1] == ['RIGHT']:
        words[0] = 'LEFT'
    return f'{" ".join(words)}{sep}{text}'


def _recorded(statement: StatementLineage) -> dict[str, Any]:
    """What a statement records of each column's rows, its join labels as a LEFT JOIN says them."""

    def named(positions: list[int]) -> list[str]:
        return sorted(_as_left(statement.conditions[i]) for i in positions)

    return {
        'conditions': sorted(_as_left(c) for c in statement.conditions),
        'row_conditions': {k: named(v) for k, v in statement.row_conditions.items()},
        'shaped_by': {k: named(v) for k, v in statement.shaped_by.items()},
        'nullable': {k: 'LEFT' if v == 'RIGHT' else v for k, v in statement.nullable.items()},
    }


@pytest.mark.parametrize('dialect', ['duckdb', 'snowflake', 'bigquery', 'postgres', 'spark'])
@pytest.mark.parametrize('case', list(MIRRORED))
def test_a_right_join_records_what_the_left_join_of_its_sides_the_other_way_round_does(
    case: str, dialect: str
) -> None:
    """``a RIGHT JOIN b ON q`` is ``b LEFT JOIN a ON q``: its ON holds on the rows of what it joins
    to, the side that may find no row, and a join before it does not hold on the rows of ``b``,
    which it keeps whatever the earlier joins found. A RIGHT JOIN recorded no condition on any
    column's rows, and the ON of a join before it on the rows of ``b`` too."""
    template, terms, mirrored = MIRRORED[case]
    if (
        ',' in template.partition(' from ')[2]
        and Dialect.get_or_raise(dialect).parser_class.JOINS_HAVE_EQUAL_PRECEDENCE
    ):
        pytest.skip('a comma binds as a CROSS JOIN does here, so the LEFT JOIN joins another relation')
    right = one(template.format(*terms), schema=MIRRORED_TABLES, dialect=dialect)
    left = one(mirrored, schema=MIRRORED_TABLES, dialect=dialect)
    assert _recorded(right) == _recorded(left)


# The joins whose conditions DuckDB checks: each RIGHT JOIN above, and a FULL JOIN after an inner
# join, which keeps every row of what it joins as a RIGHT JOIN does.
DECIDED: dict[str, tuple[str, tuple[str, ...]]] = {
    **{case: (template, terms) for case, (template, terms, _) in MIRRORED.items()},
    'a full join after an inner join': (
        'select a.x, c.z, b.y from a join c on {0} full join b on {1}',
        ('a.id = c.id', 'a.id = b.id'),
    ),
    # A comma binds looser than a JOIN: `a, c RIGHT JOIN b ON q` is `a` with every row of
    # `c RIGHT JOIN b ON q`, which keeps every row of a, and `a CROSS JOIN c RIGHT JOIN b ON q` is
    # `(a CROSS JOIN c) RIGHT JOIN b ON q`. An inner join's ON on either side of a comma may leave
    # no row at all.
    'a left join after a right join after a comma': (
        'select a.x, c.z, b.y from a, c right join b on {0} left join d on {1}',
        ('c.id = b.id and c.z > 0', 'd.id = c.id'),
    ),
    'a join after a right join after a comma': (
        'select a.x, c.z, b.y from a, c right join b on {0} join d on {1}',
        ('c.id = b.id and c.z > 0', 'd.id = b.id'),
    ),
    'a right join after a comma after a join': (
        'select a.x, d.w, c.z, b.y from a join d on {0}, c right join b on {1}',
        ('a.id = d.id and d.w > 0', 'c.id = b.id'),
    ),
    'a left join after a comma': (
        'select a.x, c.z, b.y from a, b left join c on {0}',
        ('c.id = b.id and c.z > 0',),
    ),
    'a right join after a cross join': (
        'select a.x, c.z, b.y from a cross join c right join b on {0}',
        ('a.id = b.id and c.z > 0',),
    ),
}


def _distinct(connection: duckdb.DuckDBPyConnection, sql: str) -> dict[str, set[Any]]:
    cursor = connection.execute(sql)
    names = [d[0] for d in cursor.description]
    rows = cursor.fetchall()
    return {name: {row[i] for row in rows if row[i] is not None} for i, name in enumerate(names)}


@pytest.mark.parametrize('case', list(DECIDED))
def test_the_conditions_a_right_join_records_on_a_columns_rows_are_those_that_decide_its_values(
    case: str,
) -> None:
    """On DuckDB, a condition is recorded on a column's rows exactly where taking it away, or
    negating it, changes which values the column has in some contents of the relations."""
    template, terms = DECIDED[case]
    connections = [duckdb.connect() for _ in MIRRORED_DATA]
    for connection, rows in zip(connections, MIRRORED_DATA, strict=True):
        connection.execute(rows)
    sql = template.format(*terms)
    statement = one(sql, schema=MIRRORED_TABLES)
    values = [_distinct(connection, sql) for connection in connections]
    for column in values[0]:
        recorded: set[int] = set()
        decided: set[int] = set()
        for index in range(len(terms)):
            for altered in ('TRUE', f'NOT ({terms[index]})'):
                changed = template.format(*(altered if i == index else t for i, t in enumerate(terms)))
                for connection, before in zip(connections, values, strict=True):
                    if _distinct(connection, changed)[column] != before[column]:
                        decided.add(index)
            # The condition the term is part of: the one taking it away rewrites.
            gone = set(statement.conditions) - set(
                one(
                    template.format(*('TRUE' if i == index else t for i, t in enumerate(terms))),
                    schema=MIRRORED_TABLES,
                ).conditions
            )
            held = {statement.conditions[i] for i in statement.row_conditions[column]}
            shaping = {statement.conditions[i] for i in statement.shaped_by[column]}
            assert bool(gone & held) == bool(gone & shaping), (column, terms[index])
            if gone & held:
                recorded.add(index)
        assert recorded == decided, (column, [terms[i] for i in recorded], [terms[i] for i in decided])


SHOP = {
    'db.main.orders': {'order_id': 'int', 'customer_id': 'int', 'amount': 'int', 'status': 'text'},
    'db.main.customers': {'customer_id': 'int', 'region': 'text'},
}


@pytest.mark.parametrize(
    'sql',
    [
        """
        select c.region, o.amount as a, o2.amount as b from db.main.orders o
        join db.main.customers c on c.customer_id = o.customer_id
        left join db.main.orders o2 on o2.order_id = o.order_id and o2.status <> 'returned'
        """,
        """
        with f as (select * from db.main.orders)
        select c.region, f2.amount as a, f1.amount as b from db.main.customers c
        left join f f1 on f1.customer_id = c.customer_id and f1.status <> 'returned'
        left join f f2 on f2.order_id = f1.order_id
        """,
        """
        with f as (select * from db.main.orders)
        select c.region, f2.amount as a, f1.amount as b from db.main.customers c
        left join f f1 on f1.customer_id = c.customer_id and f1.status <> 'returned'
        left join (select * from f) f2 on f2.order_id = f1.order_id
        """,
        """
        select o.amount as a, o2.amount as b from db.main.orders o
        join db.main.orders o2 on o2.customer_id = o.customer_id where o2.status <> 'returned'
        """,
    ],
    ids=['a self left join', 'a CTE read twice', 'a subquery over a CTE read twice', 'a self join'],
)
def test_a_filter_on_one_reading_of_a_relation_holds_only_on_values_read_through_it(sql: str) -> None:
    """The filter of a LEFT JOIN's ON holds on the rows of the side that can find no row, read
    through that join's alias; and a filter on one alias of a relation read twice says nothing of
    the rows of the other, though both are the same relation's."""
    statement = one(sql, schema=SHOP)
    assert not any("status <> 'returned'" in c for c in _held(statement, 'a'))
    assert any("status <> 'returned'" in c for c in _held(statement, 'b'))


_PAIRED = (
    'select a.order_id, a.customer_id, a.amount, b.status as pst from db.main.orders a '
    'left join db.main.orders b on b.order_id = a.order_id - 1'
)


@pytest.mark.parametrize(
    'sql',
    [
        f"""
        with sj as ({_PAIRED})
        select c.region, sj.amount as a, sj.pst as b from db.main.customers c
        left join sj on sj.customer_id = c.customer_id and sj.pst <> 'returned'
        """,
        f"""
        with sj as ({_PAIRED})
        select c.region, sj.amount as a, sj.pst as b from db.main.customers c
        join sj on sj.customer_id = c.customer_id where sj.pst <> 'returned'
        """,
        f"""
        select c.region, x.amount as a, x.pst as b from db.main.customers c
        left join ({_PAIRED}) x on x.customer_id = c.customer_id and x.pst <> 'returned'
        """,
        """
        with last as (select customer_id, max(order_id) as last_id from db.main.orders group by 1),
             x as (select o.order_id, o.customer_id, o.amount, l2.status as last_status
                   from db.main.orders o join last l on l.customer_id = o.customer_id
                   join db.main.orders l2 on l2.order_id = l.last_id)
        select c.region, x.amount as a, x.last_status as b from db.main.customers c
        join x on x.customer_id = c.customer_id where x.last_status <> 'returned'
        """,
    ],
    ids=['a left join of a CTE', 'a join of a CTE', 'a subquery', 'the last order'],
)
def test_a_filter_on_a_column_copied_from_another_reading_does_not_hold_on_the_values_rows(
    sql: str,
) -> None:
    """The filter names one alias, but the column it filters was copied there from another reading
    of the table than the value's: it says nothing of the rows the value comes from."""
    statement = one(sql, schema=SHOP)
    assert not any("status <> 'returned'" in c for c in _held(statement, 'a'))
    assert any("status <> 'returned'" in c for c in _held(statement, 'b'))
    # The relation records each column's reading, for the relations that read it in turn.
    assert statement.readings['a'] != statement.readings['b']
    # Named as the conditions name them, whatever the aliases.
    assert {statement.readings['a'], statement.readings['b']} <= {
        f'db.main.orders#{n}' for n in ('1', '2', '3', '1/1', '2/1', '3/1')
    }
    assert any(statement.readings['a'] in c.replace('"', '') for c in statement.conditions)
    assert 'region' in statement.readings
    assert StatementLineage.from_dict(statement.to_dict()).readings == statement.readings


def test_readings_are_apart_only_as_two_names_of_one_relation_or_one_not_known() -> None:
    from konstruct.core.sql import _apart

    orders = 'db.main.orders'
    assert _apart((orders, 'tok1'), (orders, 'tok2'))
    assert not _apart((orders, orders), (orders, orders))  # a relation read once
    assert not _apart((orders, 'tok1'), ('db.main.customers', 'db.main.customers'))
    # A column whose reading could not be traced may be any reading of any relation.
    assert _apart(('*', '/o'), (orders, orders)) and _apart((orders, orders), ('*', '/o'))


def test_a_columns_reading_does_not_depend_on_aliases() -> None:
    sql = (
        'with sj as ({}) select c.region, sj.amount as a, sj.pst as b from db.main.customers c '
        "join sj on sj.customer_id = c.customer_id where sj.pst <> 'returned'"
    )
    first = one(sql.format(_PAIRED), schema=SHOP)
    renamed = (
        'select x.order_id, x.customer_id, x.amount, y.status as pst from db.main.orders x '
        'left join db.main.orders y on y.order_id = x.order_id - 1'
    )
    second = one(sql.format(renamed), schema=SHOP)
    assert first.readings == second.readings and first.row_conditions == second.row_conditions


def test_a_join_labelled_with_the_reading_it_joins_holds_on_no_row() -> None:
    """A LEFT JOIN of a relation to itself whose ON names only the other reading is listed again
    with the reading it joins in its label: that copy holds on no column's rows, and the ON itself
    holds on neither side, as it filters the side that keeps every row."""
    statement = one(
        'select o.amount as a, o2.amount as b from db.main.orders o '
        "left join db.main.orders o2 on o.status <> 'returned'",
        schema=SHOP,
    )
    labelled = [
        i for i, c in enumerate(statement.conditions) if re.match(r'LEFT JOIN db\.main\."orders#\d" ON', c)
    ]
    assert labelled, statement.conditions
    assert not any(set(labelled) & set(found) for found in statement.row_conditions.values())
    assert not any('status' in c for c in _held(statement, 'a') + _held(statement, 'b'))


def test_one_filter_on_each_of_two_readings_holds_on_a_value_of_both() -> None:
    """Each CTE filters its own reading of orders: a value of both has the filter on every row it
    is computed from, on each reading's own text."""
    statement = one(
        """
        with a as (select customer_id, amount from db.main.orders where status <> 'returned'),
             b as (select customer_id, amount from db.main.orders where status <> 'returned')
        select a.customer_id, coalesce(a.amount, b.amount) as either from a join b on b.customer_id = a.customer_id
        """,
        schema=SHOP,
    )
    held = [_unread(c) for c in _held(statement, 'either')]
    assert held.count("WHERE: db.main.orders.status <> 'returned'") == 2


def test_the_filter_of_a_left_join_holds_on_neither_side_but_the_one_that_can_find_no_row() -> None:
    statement = one(
        schema=SHOP,
        sql="""
        select o.amount, c.region from db.main.orders o
        left join db.main.customers c on c.customer_id = o.customer_id and c.region <> 'X'
        """,
    )
    assert _held(statement, 'amount') == []
    assert _held(statement, 'region') == [
        'LEFT JOIN ON: db.main.customers.customer_id = '
        "db.main.orders.customer_id AND db.main.customers.region <> 'X'"
    ]


@pytest.mark.parametrize('dialect', ['duckdb', 'snowflake', 'databricks', 'bigquery'])
def test_group_by_all_groups_by_the_select_items_without_an_aggregate(dialect: str) -> None:
    select = """
    with o as (select * from orders)
    select customer_id, upper(status) as status_code, count(*) as order_count, sum(amount) as total
    from o
    """
    kwargs: dict[str, Any] = {'dialect': dialect}
    grouped = one(f'{select} group by all', **kwargs)
    assert grouped.conditions == one(f'{select} group by 1, 2', **kwargs).conditions
    assert set(grouped.references) == {(ORDERS, 'customer_id'), (ORDERS, 'status')}
    if dialect == 'duckdb':
        assert grouped.conditions == ['GROUP BY: UPPER(db.main.orders.status), db.main.orders.customer_id']


def test_group_by_all_leaves_out_window_functions() -> None:
    sql = """
    select customer_id, sum(amount) as total, rank() over (order by sum(amount)) as position
    from orders group by all
    """
    assert one(sql).conditions == ['GROUP BY BEFORE WINDOW: db.main.orders.customer_id']


def test_group_by_all_of_aggregates_alone_and_with_named_keys() -> None:
    assert one('select sum(amount) as total from orders group by all').conditions == []
    named = one('select status, count(*) as n from orders group by all status', dialect='postgres')
    assert named.conditions == ['GROUP BY: db.main.orders.status']


def test_group_by_all_leaves_out_functions_sqlglot_does_not_know() -> None:
    # my_udaf is a user-defined aggregate, and sqlglot does not know DuckDB's product as one.
    sql = 'select customer_id, my_udaf(amount) as spread, product(amount) as factor from orders group by all'
    result = one(sql)
    assert result.conditions == ['GROUP BY: db.main.orders.customer_id']
    assert result.references == [(ORDERS, 'customer_id')]


@pytest.mark.parametrize('schema', [SCHEMA, {}], ids=['known columns', 'unknown columns'])
@pytest.mark.parametrize(
    ('condition', 'outer', 'inner'),
    [
        ('o.id in (select order_id from payments)', 'id', {'order_id'}),
        ('o.id not in (select order_id from payments where amount > 0)', 'id', {'order_id', 'amount'}),
        ('exists (select 1 from payments where order_id = o.id)', 'id', {'order_id'}),
        ('not exists (select 1 from payments p where p.order_id = o.id)', 'id', {'order_id'}),
        ('o.amount > (select avg(amount) from payments)', 'amount', {'amount'}),
    ],
)
def test_a_subquery_filter_beside_a_join(
    condition: str, outer: str, inner: set[str], schema: dict[str, Any]
) -> None:
    sql = f"""
    select o.id, c.first_name
    from orders o join customers c on o.customer_id = c.id
    where {condition}
    """
    result = one(sql, schema=schema)
    assert [e for e in result.errors if 'a correlated subquery' not in e] == []
    assert result.columns == {'id': [src(ORDERS, 'id')], 'first_name': [src(CUSTOMERS, 'first_name')]}
    assert set(result.references) == {
        (ORDERS, 'customer_id'),
        (CUSTOMERS, 'id'),
        (ORDERS, outer),
        *((PAYMENTS, column) for column in inner),
    }


@pytest.mark.parametrize('schema', [SCHEMA, {}], ids=['known', 'unknown'])
def test_a_subquery_that_reuses_an_outer_alias_reads_its_own_relation(schema: dict[str, Any]) -> None:
    result = one(
        'select o.id from orders o join customers c on c.id = o.customer_id '
        'where o.id in (select c.order_id from payments c)',
        schema=schema,
    )
    assert (PAYMENTS, 'order_id') in result.references
    assert (CUSTOMERS, 'order_id') not in result.references
    assert f'WHERE: {ORDERS}.id IN (SELECT {PAYMENTS}.order_id AS order_id FROM {PAYMENTS})' in (
        result.conditions
    )


def test_a_subquery_that_reuses_a_lateral_alias_reads_its_own_relation() -> None:
    result = one(
        'select o.id, l.t from orders o cross join lateral '
        '(select sum(p.amount) as t from payments p where p.order_id = o.id) l '
        'where o.id in (select l.id from customers l)'
    )
    assert set(result.references) == {(ORDERS, 'id'), (PAYMENTS, 'order_id'), (CUSTOMERS, 'id')}
    assert f'WHERE: {ORDERS}.id IN (SELECT {CUSTOMERS}.id AS id FROM {CUSTOMERS})' in result.conditions


TREE = {ORDERS: {'id': 'int', 'parent_id': 'int', 'amount': 'int', 'status': 'text'}}
# Each pair reads one relation twice and differs only in which reading each column is from; the
# third of each is the first with other aliases.
SELF_JOINS = {
    'join': (
        'select o.id from orders o join orders p on p.parent_id = o.id',
        'select o.id from orders o join orders p on o.parent_id = p.id',
        'select a.id from orders a join orders b on b.parent_id = a.id',
    ),
    'exists': (
        'select o.id from orders o where exists (select 1 from orders p where p.parent_id = o.id)',
        'select o.id from orders o where exists (select 1 from orders p where o.parent_id = p.id)',
        'select x.id from orders x where exists (select 1 from orders y where y.parent_id = x.id)',
    ),
    'in': (
        'select o.id from orders o where o.id in (select p.parent_id from orders p where p.amount > o.amount)',
        'select o.id from orders o where o.id in (select p.parent_id from orders p where o.amount > p.amount)',
        'select c.id from orders c where c.id in (select d.parent_id from orders d where d.amount > c.amount)',
    ),
    'cte': (
        'with t as (select o.id from orders o join orders p on p.parent_id = o.id) select id from t',
        'with t as (select o.id from orders o join orders p on o.parent_id = p.id) select id from t',
        'with t as (select k.id from orders k join orders m on m.parent_id = k.id) select id from t',
    ),
    'cte read twice': (
        'with t as (select * from orders) select x.id from t x join t y on y.parent_id = x.id',
        'with t as (select * from orders) select x.id from t x join t y on x.parent_id = y.id',
        'with t as (select * from orders) select a.id from t a join t b on b.parent_id = a.id',
    ),
    'cte read twice in exists': (
        'with t as (select * from orders) select x.id from t x where exists (select 1 from t y where y.parent_id = x.id)',
        'with t as (select * from orders) select x.id from t x where exists (select 1 from t y where x.parent_id = y.id)',
        'with t as (select * from orders) select a.id from t a where exists (select 1 from t b where b.parent_id = a.id)',
    ),
}


@pytest.mark.parametrize('schema', [TREE, {}], ids=['known', 'unknown'])
@pytest.mark.parametrize('case', SELF_JOINS)
def test_each_reading_of_a_relation_read_twice_has_a_name_of_its_own(
    case: str, schema: dict[str, Any]
) -> None:
    """A self-join that follows the parent rather than the child reads the same columns but means
    something else, so its conditions print differently; other aliases print the same."""
    child, parent, renamed = (
        (result.conditions, result.expressions)
        for result in (one(sql, schema=schema) for sql in SELF_JOINS[case])
    )
    assert child != parent
    assert child == renamed


def test_the_readings_of_a_relation_read_twice_are_numbered_in_order() -> None:
    result = one('select o.id from orders o join orders p on p.parent_id = o.id', schema=TREE)
    assert result.conditions == ['JOIN ON: db.main."orders#1".parent_id = db.main."orders#2".id']
    assert result.expressions == {'id': 'db.main."orders#2".id'}
    # The columns the rows depend on are the relation's own, whichever reading they are from.
    assert set(result.references) == {(ORDERS, 'id'), (ORDERS, 'parent_id')}


def test_a_cte_read_twice_names_the_readings_of_what_it_reads() -> None:
    """Each reference to a CTE reads the relations it reads once more, so a self-join in a CTE that
    is itself joined to itself has four readings, told apart by what is said of each."""
    sql = (
        'with t as (select o.id, p.amount from orders o join orders p on p.parent_id = o.id) '
        'select x.id, x.amount - y.amount as gap from t x join t y on y.id > x.id'
    )
    gap = one(sql, schema=TREE).expressions['gap']
    assert len(set(re.findall(r'orders#[\d/]+', gap))) == 2
    assert (
        one(sql.replace('x.amount - y.amount', 'y.amount - x.amount'), schema=TREE).expressions['gap'] != gap
    )
    assert (
        one(sql.replace('x.', 'a.').replace(' x ', ' a ').replace('= x', '= a'), schema=TREE).expressions[
            'gap'
        ]
        == gap
    )


def test_a_relation_whose_name_has_a_hash_is_not_a_reading() -> None:
    """Canonical text doubles a ``#`` in a relation's name, so ``events#2`` is never read back as
    the second reading of ``events``."""
    result = one(
        'select e.id, f.id as other from main."events#2" e join main.events f on f.id = e.id', schema={}
    )
    assert result.expressions == {'id': 'db.main."events##2".id', 'other': 'db.main.events.id'}
    assert result.conditions == ['JOIN ON: db.main.events.id = db.main."events##2".id']


def test_a_name_that_needs_quotes_is_quoted_in_canonical_text() -> None:
    """A database named ``ds6-module-2`` printed bare reads back as a subtraction, so each part of a
    name the dialect would not read back as one name is quoted, as the dialect quotes."""
    result = one(
        'select o."order-id", a.price - b.price as gap from "ds6-module-2".ingestion.orders o '
        'join "ds6-module-2".ingestion.orders a on a.id = o.id '
        'join "ds6-module-2".ingestion.orders b on b.id = o.id',
        schema={},
    )
    assert result.expressions == {
        'order-id': '"ds6-module-2".ingestion."orders#1"."order-id"',
        'gap': '"ds6-module-2".ingestion."orders#3".price - "ds6-module-2".ingestion."orders#2".price',
    }
    assert result.conditions == [
        'JOIN ON: "ds6-module-2".ingestion."orders#2".id = "ds6-module-2".ingestion."orders#1".id',
        'JOIN ON: "ds6-module-2".ingestion."orders#3".id = "ds6-module-2".ingestion."orders#1".id',
    ]
    bigquery = one('select o.price from `ds6-module-2.ingestion.orders` o', dialect='bigquery', schema={})
    assert bigquery.expressions == {'price': '`ds6-module-2`.ingestion.orders.price'}


def _read_back(part: str, dialect: str | None) -> bool:
    """Whether ``dialect`` reads ``part``, alone, as an unquoted column of that name and does not
    reserve it: the rule :func:`needs_quotes` gives, parsed every time."""
    if part.lower() in Dialect.get_or_raise(dialect).generator_class.RESERVED_KEYWORDS:
        return False
    try:
        tree = sqlglot.parse_one(part, read=dialect)
    except PARSE_ERRORS:
        return False
    return (
        isinstance(tree, exp.Column)
        and not tree.table
        and isinstance(tree.this, exp.Identifier)
        and not tree.this.quoted
        and tree.name == part
    )


@functools.cache
def _every_word() -> frozenset[str]:
    """The words any dialect gives a meaning: its keywords, its functions (with brackets, without
    them, or parsed specially), the words its printer quotes, and those that start a statement or
    a property, in every dialect, as one dialect may read a word another does not know."""
    found: set[str] = set()
    for dialect in [None, *sorted(set(DIALECTS.values()))]:
        resolved = Dialect.get_or_raise(dialect)
        for table in (
            resolved.tokenizer_class.KEYWORDS,
            resolved.parser_class.FUNCTIONS,
            resolved.parser_class.FUNCTION_PARSERS,
            resolved.parser_class.NO_PAREN_FUNCTION_PARSERS,
            resolved.parser_class.PROPERTY_PARSERS,
            resolved.parser_class.STATEMENT_PARSERS,
            resolved.generator_class.RESERVED_KEYWORDS,
        ):
            found.update(w.lower() for w in table if isinstance(w, str))
    return frozenset(found)


@pytest.mark.parametrize('dialect', [None, *sorted(set(DIALECTS.values()))])
def test_a_plain_word_is_quoted_as_parsing_it_says(dialect: str | None) -> None:
    """``needs_quotes`` answers a plain lower-case word without parsing it: every word any dialect
    gives a meaning of its own (``while``, which starts a loop, among them) and others drawn at
    random are quoted exactly where parsing each says."""
    words = set(_every_word())
    rng = random.Random(7)
    words |= {
        ''.join(rng.choice('abcdefghijklmnopqrstuvwxyz_0123456789') for _ in range(rng.randint(1, 8)))
        for _ in range(500)
    }
    words |= {'amount', 'customer_id', 'range', 'date', 'value', 'user', 'level', 'rownum', 'sysdate'}
    for word in sorted(w for w in words if re.fullmatch(r'[a-z_][a-z0-9_]*', w)):
        assert needs_quotes(word, dialect) is not _read_back(word, dialect), (dialect, word)


def test_conditions_quote_the_names_that_need_quotes() -> None:
    """A condition names its columns as a formula does: printed bare, ``order-id`` reads back as a
    subtraction and ``order id`` as a column with an alias."""
    assert one('select o.id from main.orders o where o."order-id" > 1', schema={}).conditions == [
        'WHERE: db.main.orders."order-id" > 1'
    ]
    joined = one(
        'select o.id from main.orders o join main.items i on i."order id" = o."order id" group by o."order id"',
        schema={},
    )
    assert joined.conditions == [
        'GROUP BY: db.main.orders."order id"',
        'JOIN ON: db.main.items."order id" = db.main.orders."order id"',
    ]
    # A quoted name is still a name, which needs no brackets inside another expression.
    assert one('select "my col" + 1 as x from main.t', schema={}).expressions == {
        'x': 'db.main.t."my col" + 1'
    }
    assert (
        without_readings('db.main."my-t#2".x = db.main."my-t#1".x') == 'db.main."my-t".x = db.main."my-t".x'
    )


NAMES = [
    *(
        'select order user date from group table true false null current_date current_user interval case end'.split()
    ),
    *('by limit key value values all any default left join natural comment not'.split()),
    *('MyCol café 日本 1abc 2024 1 1e5 0x1f nan inf e _ __ _1 x1 a$b $x $1 @x ? + - * % /'.split()),
    *[
        'a b',
        'a-b',
        'ds6-module-2',
        'a"b',
        'a`b',
        "a'b",
        'a#b',
        'x--y',
        'x/*y*/',
        'a\\b',
        '[x]',
        '{x}',
        'tab\tx',
    ],
]


@pytest.mark.parametrize(
    'dialect', ['duckdb', 'postgres', 'snowflake', 'bigquery', 'databricks', 'redshift', 'tsql', 'trino']
)
def test_every_name_in_canonical_text_reads_back_as_the_name_it_is(dialect: str) -> None:
    """A part of a name is quoted unless the dialect reads it back, alone, as a column of that name:
    a word that is a literal (``2024``, ``true``), a keyword (``end``, ``current_date``) or an
    operator would otherwise read back as something else, here or as a column of a table function."""
    import sqlglot
    from sqlglot import exp
    from sqlglot.dialects.dialect import Dialect

    from konstruct.core.sql import _sql_name

    keywords = {
        k.lower()
        for k in Dialect.get_or_raise(dialect).tokenizer_class.KEYWORDS
        if k.replace('_', '').isalpha()
    }
    for name in [*NAMES, *sorted(keywords)]:
        qualified = sqlglot.parse_one(_sql_name(f'cat.sch.tbl.{name}', dialect), read=dialect)
        assert isinstance(qualified, exp.Column) and [p.name for p in qualified.parts] == [
            'cat',
            'sch',
            'tbl',
            name,
        ], name
        bare = sqlglot.parse_one(_sql_name(name, dialect), read=dialect)
        assert isinstance(bare, exp.Column) and bare.name == name and not bare.table, name


def test_a_column_of_a_table_function_is_named_without_a_relation() -> None:
    """A table function's rows have no relation where it reads no files by a literal path, as an
    UNNEST's or VALUES' have none: its column is named alone, not as a column of the default schema
    (``db.main.country``), which reads back as a relation ``main`` that a reading of the query would
    then be put on."""
    result = one(
        "select a.country, a.n * 2 as n2 from read_parquet(getvariable('x')) a "
        'join generate_series(1, 3) b(id) on b.id = a.id',
        schema={},
    )
    named = '"read_parquet(getvariable(\'x\'))"'
    assert result.expressions == {'country': f'{named}.country', 'n2': f'{named}.n * 2'}
    assert result.references == []
    assert one('select country from read_parquet($path)', schema={}).expressions == {
        'country': '"read_parquet($path)".country'
    }
    # Its conditions name it as its formula does, quoted where it would read back as a literal.
    made = one(
        'select a.x, "2024" * 2 as y, "true" as t from read_parquet($p) a where a.x > 1 and "end" = 1',
        schema={},
    )
    rows = '"read_parquet($p)"'
    assert made.expressions == {'x': f'{rows}.x', 'y': f'{rows}."2024" * 2', 't': f'{rows}."true"'}
    assert made.conditions == ['ROWS FROM: READ_PARQUET($p)', f'WHERE: {rows}.x > 1 AND {rows}."end" = 1']


SALES = 'file.parquet.data/sales/*%2eparquet'


def test_a_file_read_by_a_literal_path_is_a_relation_of_its_own() -> None:
    """``read_parquet('data/sales/*.parquet')`` reads files, which are a relation keyed by their
    format and path: its columns are the sources of what the query computes from them."""
    result = one(
        "select country, sum(amount) from read_parquet('data/sales/*.parquet') group by 1", schema={}
    )
    assert result.reads == [SALES]
    assert result.columns == {
        'country': [src(SALES, 'country')],
        '_col_1': [src(SALES, 'amount', 'transformed')],
    }
    # Written with the path as it is, not as the key escapes it.
    assert result.expressions['_col_1'] == 'SUM(file.parquet."data/sales/*.parquet".amount)'
    assert result.references == [(SALES, 'country')]
    assert result.files == {
        SALES: {
            'format': 'parquet',
            'paths': ['data/sales/*.parquet'],
            'columns': [],
            'complete': False,
            'extra': False,
        }
    }
    assert StatementLineage.from_dict(result.to_dict()) == result


def test_an_absolute_path_is_one_key_whatever_its_slashes() -> None:
    keys = {
        k
        for text in ('/data/x.csv', '//data//x.csv', '///data/x.csv')
        for k in files_read(f"select a from read_csv('{text}')", dialect='duckdb')
    }
    assert keys == {'file.csv./data/x%2ecsv'}


def test_two_reads_of_the_same_files_are_one_relation() -> None:
    """The same files read twice, by two readers of one format or through ``./``, are one relation,
    and a self-join of them names each reading."""
    result = one(
        "select a.id, b.amount from read_csv('x.csv') a join read_csv_auto('./x.csv') b on b.id = a.id",
        schema={},
    )
    assert result.reads == ['file.csv.x%2ecsv']
    assert result.columns == {
        'id': [src('file.csv.x%2ecsv', 'id')],
        'amount': [src('file.csv.x%2ecsv', 'amount')],
    }
    assert result.conditions == ['JOIN ON: file.csv."x.csv#1".id = file.csv."x.csv#2".id']


def test_the_columns_a_csv_read_lists_are_its_columns() -> None:
    """``read_csv(..., columns={...})`` lists every column the file has, with its type, so a star
    expands to them; ``names=[...]`` names some, and others may follow."""
    listed = one("select * from read_csv('x.csv', columns={'a': 'INT', 'B': 'VARCHAR'})", schema={})
    assert listed.columns == {'a': [src('file.csv.x%2ecsv', 'a')], 'b': [src('file.csv.x%2ecsv', 'b')]}
    assert listed.errors == []
    assert listed.files['file.csv.x%2ecsv']['columns'] == [['a', 'INT'], ['B', 'VARCHAR']]
    assert listed.files['file.csv.x%2ecsv']['complete'] is True
    named = one("select a, c from read_csv(['x.csv', 'y.csv'], names=['a', 'b'], delim='|', header=false)")
    read = named.files['file.csv.x%2ecsv,y%2ecsv']
    assert read == {
        'format': 'csv',
        'paths': ['x.csv', 'y.csv'],
        'columns': [['a', ''], ['b', '']],
        'complete': False,
        'extra': False,
        'delimiter': '|',
        'header': False,
    }
    assert named.columns == {
        'a': [src('file.csv.x%2ecsv,y%2ecsv', 'a')],
        'c': [src('file.csv.x%2ecsv,y%2ecsv', 'c')],
    }


@pytest.mark.parametrize(
    'path', ["getvariable('p')", '$p', "'data/' || current_date", '\'{{ var("x") }}/x.parquet\'']
)
def test_a_path_that_is_not_a_literal_reads_no_relation(path: str) -> None:
    result = one(f'select amount from read_parquet({path})', schema={})
    assert (result.reads, result.files, result.columns) == ([], {}, {'amount': []})


def test_two_table_functions_in_one_query_name_their_columns_apart() -> None:
    """The rows of a table function that reads no files by a literal path are of no relation, but
    two such functions are not one: each is named by its call, and two readings of one call by a
    number, so ``a.n - b.n`` is not ``n - n``, which is 0."""
    apart = one(
        "select a.n - b.n as d from read_parquet(getvariable('a')) a "
        "join read_parquet(getvariable('b')) b on a.id = b.id",
        schema={},
    )
    a, b = '"read_parquet(getvariable(\'a\'))"', '"read_parquet(getvariable(\'b\'))"'
    assert apart.expressions == {'d': f'{a}.n - {b}.n'}
    assert f'JOIN ON: {a}.id = {b}.id' in apart.conditions
    assert (apart.reads, apart.references, apart.columns) == ([], [], {'d': []})
    twice = one('select a.x - b.x as d from range(3) a(x) join range(3) b(x) on a.x < b.x', schema={})
    assert twice.expressions == {'d': '"range(0, 3)#2".x - "range(0, 3)#1".x'}
    assert 'JOIN ON: "range(0, 3)#1".x > "range(0, 3)#2".x' in twice.conditions or (
        'JOIN ON: "range(0, 3)#2".x < "range(0, 3)#1".x' in twice.conditions
    )
    for formula in (*apart.expressions.values(), *twice.expressions.values()):
        assert not equivalent(formula, '0', dialect='duckdb').equal_without_nulls
    # Files read by a literal path are relations, and two of them are two.
    files = one(
        "select a.n - b.n as d from read_parquet('a') a join read_parquet('b') b on a.id = b.id", schema={}
    )
    assert files.expressions == {'d': 'file.parquet.a.n - file.parquet.b.n'}
    assert files.columns == {
        'd': [src('file.parquet.a', 'n', 'transformed'), src('file.parquet.b', 'n', 'transformed')]
    }


def test_a_local_path_is_taken_from_the_repository_root() -> None:
    """A dbt project's reader finds a relative path from the project's folder; the relation is named
    by the path from the repository's root. A URL or an absolute path is as written."""
    [result] = analyse(
        "select a.x, b.y, c.z from read_parquet('../data/a.parquet') a, read_parquet('s3://b/K/*.parquet') b, "
        "read_json('/srv/c.json') c",
        dialect='duckdb',
        base='dbt',
    )
    assert sorted(r['paths'][0] for r in result.files.values()) == [
        '/srv/c.json',
        'data/a.parquet',
        's3://b/K/*.parquet',
    ]
    assert sorted(result.files) == [
        'file.json./srv/c%2ejson',
        'file.parquet.data/a%2eparquet',
        'file.parquet.s3://b/k/*%2eparquet',
    ]


def test_spark_paths_are_tables_as_they_were() -> None:
    """A Spark path read has its table's key and kind, which graph.json has always given it: files
    are a relation only for the table functions that read them."""
    [result] = analyse('select a, sum(b) as b from parquet.`/data/x` group by a', dialect='databricks')
    assert result.reads == ['parquet./data/x'] and result.files == {}
    [table] = analyse('select a from delta.events', dialect='databricks')
    assert (table.reads, table.files) == (['delta.events'], {})


@pytest.mark.parametrize(
    'options',
    [
        "names=[lower('A'), 'b']",
        "names=getvariable('n')",
        "columns=getvariable('c')",
        "columns={'a': 'INT', lower('b'): 'INT'}",
        'header=(1=0)',
        "header=getvariable('h')",
        "delim=getvariable('d')",
        'sep=chr(9)',
    ],
)
def test_an_option_that_is_not_a_literal_leaves_the_columns_unknown(options: str) -> None:
    """DuckDB computes the option, so the file's header may not be what the call reads."""
    table = sqlglot.parse_one(f"select * from read_csv('data/x.csv', {options})", read='duckdb').find(
        exp.Table
    )
    assert table is not None
    found = file_relation(table, 'duckdb')
    assert found is not None and not plain_read(found[1])


@pytest.mark.parametrize(
    'options', ['', 'header=true', "names=['a','b']", "delim=';'", 'ignore_errors=true', "types={'a': 'INT'}"]
)
def test_an_option_that_is_a_literal_keeps_what_the_read_says(options: str) -> None:
    sql = f"select * from read_csv('data/x.csv'{', ' + options if options else ''})"
    table = sqlglot.parse_one(sql, read='duckdb').find(exp.Table)
    assert table is not None
    found = file_relation(table, 'duckdb')
    assert found is not None
    assert plain_read(found[1]) is (
        options in ('', 'header=true', 'ignore_errors=true', "types={'a': 'INT'}")
    )


def test_only_the_table_functions_that_read_files_may_read_them() -> None:
    assert may_read_files("select * from read_csv('x.csv')")
    assert may_read_files("select * from PARQUET_SCAN('x')")
    assert not may_read_files('select * from read_events()')
    assert not may_read_files('select * from t, lateral get_scan(t)')


def test_the_relations_named_include_the_files_read() -> None:
    assert relations_named("select * from read_parquet('x.parquet') join t using (id)", dialect='duckdb') == [
        'file.parquet.x%2eparquet',
        't',
    ]
    assert files_read('select 1', dialect='duckdb') == {}
    assert list(files_read("select * from read_csv('a/b.csv')", dialect='duckdb', base='p')) == [
        'file.csv.p/a/b%2ecsv'
    ]


def test_a_cte_read_by_two_others_names_each_reference_and_moving_a_filter_between_them_shows() -> None:
    """jaffle_shop's customers reads stg_orders through one CTE that two others read, each joined to
    customers on its own: the two readings meet through customers, so each is named, and a filter
    moved from one to the other, which changes the rows, changes what is printed. Putting the two
    CTEs the other way round changes nothing."""
    orders = 'orders as (select * from stg_orders)'

    def customers(counted_where: str, paid_where: str, swap: bool = False) -> StatementLineage:
        counted = (
            f'counted as (select customer_id, count(*) as n from orders {counted_where} group by customer_id)'
        )
        paid = (
            'paid as (select orders.customer_id, sum(p.amount) as total from payments p '
            f'left join orders on p.order_id = orders.order_id {paid_where} group by orders.customer_id)'
        )
        ctes = [orders, paid, counted] if swap else [orders, counted, paid]
        final = (
            'select c.id, counted.n, paid.total from customers c left join counted on counted.customer_id = c.id '
            'left join paid on paid.customer_id = c.id'
        )
        return one(f'with {", ".join(ctes)} {final}', schema={})

    def printed(result: StatementLineage) -> tuple[list[str], dict[str, str]]:
        return result.conditions, result.expressions

    first = customers("where status = 'done'", '')
    assert any('stg_orders#' in c for c in first.conditions)
    assert printed(first) == printed(customers("where status = 'done'", '', swap=True))
    assert printed(first) != printed(customers('', "where orders.status = 'done'"))


def test_the_order_of_scalar_subqueries_over_one_relation_does_not_matter() -> None:
    top = '(select max(p.amount) from orders p where p.parent_id = o.id) as top'
    low = '(select min(p.amount) from orders p where p.id = o.parent_id) as low'
    first, second = (
        one(f'select o.id, {x}, {y} from orders o', schema=TREE) for x, y in ((top, low), (low, top))
    )
    assert (first.conditions, first.expressions) == (second.conditions, second.expressions)


def test_a_self_join_in_t_sql_prints_each_reading_once_bracketed() -> None:
    gap = one(
        'select o.amount - p.amount as gap from orders o join orders p on p.id = o.parent_id',
        schema=TREE,
        dialect='tsql',
    ).expressions['gap']
    assert re.fullmatch(r'db\.main\.\[orders#\d\]\.amount - db\.main\.\[orders#\d\]\.amount', gap), gap


def test_a_formula_over_a_relation_read_twice_names_each_reading() -> None:
    sql = 'select o.amount - p.amount as gap from orders o join orders p on p.id = o.parent_id'
    gap = one(sql, schema=TREE).expressions['gap']
    swapped = one(sql.replace('o.amount - p.amount', 'p.amount - o.amount'), schema=TREE).expressions['gap']
    assert gap == 'db.main."orders#1".amount - db.main."orders#2".amount' and swapped != gap
    # A relation read once keeps its plain name.
    assert one('select o.amount from orders o', schema=TREE).expressions['amount'] == 'db.main.orders.amount'


def test_a_correlated_subquery_names_the_outer_column() -> None:
    sql = 'select o.id from orders o where exists (select 1 from payments where order_id = o.id)'
    assert 'WHERE: db.main.payments.order_id = db.main.orders.id' in one(sql, schema={}).conditions


@pytest.mark.parametrize('schema', [SCHEMA, {}], ids=['known columns', 'unknown columns'])
@pytest.mark.parametrize(
    'join',
    [
        'join (select order_id, sum(amount) as total from payments group by order_id) l on l.order_id = o.id',
        'cross join lateral (select sum(p.amount) as total from payments p where p.order_id = o.id) l',
        'left join lateral (select sum(p.amount) as total from payments p where p.order_id = o.id) l on true',
    ],
)
def test_the_columns_a_joined_subquery_selects_are_not_references(join: str, schema: dict[str, Any]) -> None:
    result = one(f'select o.id, l.total from orders o {join}', schema=schema)
    assert set(result.references) == {(PAYMENTS, 'order_id'), (ORDERS, 'id')}


def test_the_columns_of_a_join_using_are_references() -> None:
    result = one('select o.amount from orders o join payments p using (id)')
    assert set(result.references) == {(ORDERS, 'id'), (PAYMENTS, 'id')}


USING_TABLES = {
    'db.main.a': {'id': 'int', 'x': 'int'},
    'db.main.b': {'id': 'int', 'y': 'int'},
    'db.main.c': {'id': 'int', 'z': 'int'},
}
USING_ROWS = (
    'create table a as select * from (values (1, 10), (2, 20)) v(id, x); '
    'create table b as select * from (values (1, 100), (3, 300)) v(id, y); '
    'create table c as select * from (values (3, 1000), (4, 4000)) v(id, z)'
)


@pytest.mark.parametrize('join', ['join', 'left join', 'right join'])
def test_a_join_using_after_a_comma_compares_the_relation_after_the_comma(join: str) -> None:
    """A JOIN binds tighter than a comma: ``a, c JOIN b USING (id)`` is ``a`` with every row of
    ``c JOIN b USING (id)``, so it keeps the rows ``ON c.id = b.id`` keeps, as DuckDB shows, and
    records what that ON records. sqlglot compares the first relation of the FROM, ``a.id = b.id``.
    Where a comma binds as a CROSS JOIN does (BigQuery, Spark), the USING compares the columns of
    the joins before it, the first of them that has the column, as before."""
    using = f'select a.x, c.z, b.y from a, c {join} b using (id)'
    connection = duckdb.connect()
    connection.execute(USING_ROWS)

    def rows(sql: str) -> list[tuple[Any, ...]]:
        return sorted(connection.execute(sql).fetchall(), key=repr)

    on = using.replace('using (id)', 'on {}.id = b.id')
    assert rows(using) == rows(on.format('c')) != rows(on.format('a'))
    for dialect in ('duckdb', 'postgres', 'snowflake', 'bigquery', 'spark'):
        first = 'a' if Dialect.get_or_raise(dialect).parser_class.JOINS_HAVE_EQUAL_PRECEDENCE else 'c'
        found, written = (one(sql, schema=USING_TABLES, dialect=dialect) for sql in (using, on.format(first)))
        assert f'{join.upper()} ON: db.main.{first}.id = db.main.b.id' in found.conditions, dialect
        assert (found.conditions, found.row_conditions, found.shaped_by, found.nullable) == (
            written.conditions,
            written.row_conditions,
            written.shaped_by,
            written.nullable,
        ), dialect


@pytest.mark.parametrize('join', ['join', 'left join', 'right join'])
def test_a_column_a_using_after_a_comma_merges_is_that_of_the_relations_after_the_comma(join: str) -> None:
    """``id`` unqualified in ``FROM a, c JOIN b USING (id)`` is the column the USING merges, the
    COALESCE of ``c.id`` and ``b.id``, as DuckDB returns it; it read as ``COALESCE(a.id, b.id)``.
    A star of such a query keeps sqlglot's columns."""
    using = f'select id, a.x from a, c {join} b using (id) where id > 1 order by id'
    written = (
        f'select coalesce(c.id, b.id) as id, a.x from a, c {join} b on c.id = b.id '
        'where coalesce(c.id, b.id) > 1 order by coalesce(c.id, b.id)'
    )
    connection = duckdb.connect()
    connection.execute(USING_ROWS)
    assert connection.execute(using).fetchall() == connection.execute(written).fetchall()
    found, expected = (one(sql, schema=USING_TABLES) for sql in (using, written))
    assert (found.columns, found.expressions, found.conditions, found.row_conditions) == (
        expected.columns,
        expected.expressions,
        expected.conditions,
        expected.row_conditions,
    )
    assert {s.relation for s in found.columns['id']} == {'db.main.c', 'db.main.b'}


def test_guessing_the_relation_of_a_column_in_a_subquery_is_reported() -> None:
    sql = "select o.id from orders o where exists (select 1 from payments where order_id = o.id and status = 'x')"
    warning = (
        "unqualified columns in a subquery taken to be its own relation's, though a relation of the outer query "
        'could also have them (a correlated subquery): '
    )
    # orders has unknown columns too, so it could have them.
    assert one(sql, schema={}).errors == [f'{warning}payments.order_id, payments.status']
    # Not when the subquery's relation has known columns, or no outer relation could have the name.
    assert one(sql).errors == []
    assert one('select id from orders where id in (select order_id from payments)', schema={}).errors == [
        f'{warning}payments.order_id'
    ]
    known = {ORDERS: SCHEMA[ORDERS]}
    assert one('select id from orders where id in (select order_id from payments)', schema=known).errors == []


@pytest.mark.parametrize(
    ('sql', 'dialect'),
    [
        ('select id from arrs cross join unnest(arr) as t(x)', 'duckdb'),
        ('select id from arrs, unnest(arr) as x', 'bigquery'),
        ('select a.id from arrs a, lateral flatten(input => a.arr) f', 'snowflake'),
    ],
)
def test_the_list_a_join_unnests_is_a_reference(sql: str, dialect: str) -> None:
    # An empty list joins no row: the list decides which rows there are.
    result = one(sql, dialect=dialect, schema={'db.main.arrs': {'id': 'int', 'arr': 'int[]'}})
    assert ('db.main.arrs', 'arr') in result.references


@pytest.mark.parametrize(
    ('sql', 'inner', 'condition'),
    [
        (
            "select o.id from orders o where o.customer_id in (select id from customers where country = 'NL')",
            'customers.id',
            'IN (SELECT db.main.customers.id',
        ),
        (
            'select o.id from orders o where o.amount > (select avg(amount) from payments)',
            'payments.amount',
            'AVG(db.main.payments.amount)',
        ),
        (
            'select id from orders where exists (select 1 from order_lines where order_id = id)',
            'order_lines.id',
            'db.main.order_lines.order_id = db.main.order_lines.id',
        ),
        (
            'with c as (select id, amount from orders) select c.id from c where c.amount > (select avg(amount) from payments)',
            'payments.amount',
            'AVG(db.main.payments.amount)',
        ),
    ],
)
def test_a_bare_name_in_a_subquery_is_its_own_relations_as_sql_reads_it(
    sql: str, inner: str, condition: str
) -> None:
    # SQL looks the name up in the subquery first, and its relation, with unknown columns, may well
    # have it. That a relation of the outer query has the name too is reported.
    result = one(sql, schema={ORDERS: SCHEMA[ORDERS]})
    assert (f'db.main.{inner.split(".")[0]}', inner.split('.')[1]) in result.references
    assert any(condition in c for c in result.conditions)
    assert result.errors == [
        "unqualified columns in a subquery taken to be its own relation's, though a relation of the outer query "
        f'could also have them (a correlated subquery): {inner}'
    ]


@pytest.mark.parametrize(
    'schema', [SCHEMA, {}, {ORDERS: SCHEMA[ORDERS]}], ids=['known', 'unknown', 'outer known']
)
@pytest.mark.parametrize(
    'lateral',
    [
        'cross join lateral (select sum(amount) as total from payments where order_id = o.id) l',
        'left join lateral (select sum(p.amount) as total from payments p where p.order_id = o.id) l on true',
        ', lateral (select sum(amount) as total from payments where order_id = o.id) l',
    ],
    ids=['cross join', 'left join', 'comma'],
)
def test_a_lateral_subquerys_columns_are_traced_through_its_select(
    lateral: str, schema: dict[str, Any]
) -> None:
    """The outer column a lateral subquery is correlated on picks its rows; what it selects is
    its own."""
    result = one(f'select o.id, l.total from orders o {lateral}', schema=schema)
    assert result.columns == {'id': [src(ORDERS, 'id')], 'total': [src(PAYMENTS, 'amount', 'transformed')]}
    assert set(result.references) == {(PAYMENTS, 'order_id'), (ORDERS, 'id')}


@pytest.mark.parametrize('schema', [SCHEMA, {}], ids=['known', 'unknown'])
def test_a_lateral_subquery_can_select_the_outer_columns_it_is_correlated_on(schema: dict[str, Any]) -> None:
    result = one(
        'select o.id, l.share from orders o cross join lateral '
        '(select o.amount / sum(p.amount) as share from payments p where p.order_id = o.id) l',
        schema=schema,
    )
    assert result.columns['share'] == [
        src(ORDERS, 'amount', 'transformed'),
        src(PAYMENTS, 'amount', 'transformed'),
    ]


def test_a_filter_on_a_lateral_subquerys_column_is_the_select_that_makes_it() -> None:
    result = one(
        'select o.id from orders o cross join lateral '
        '(select sum(p.amount) as total from payments p where p.order_id = o.id) l where l.total > 10'
    )
    assert f'WHERE: (SUM({PAYMENTS}.amount)) > 10' in result.conditions
    assert (PAYMENTS, 'amount') in result.references


def test_a_relation_whose_columns_were_guessed_keeps_a_name_it_was_seen_to_have() -> None:
    schema = {ORDERS: SCHEMA[ORDERS], PAYMENTS: {'amount': 'UNKNOWN', 'order_id': 'UNKNOWN'}}
    result = one(
        'select o.id from orders o where o.amount > (select avg(amount) from payments)',
        schema=schema,
        guessed={PAYMENTS},
    )
    assert (PAYMENTS, 'amount') in result.references


def test_unqualified_columns_of_a_relation_with_unknown_columns_are_references() -> None:
    result = one("select id from orders where status = 'completed' group by id", schema={})
    assert result.references == [(ORDERS, 'status'), (ORDERS, 'id')]


def test_what_distinct_on_and_a_limit_pick_rows_by_are_references() -> None:
    picked = one(
        'select distinct on (customer_id) id from orders order by customer_id, ordered_at desc',
        dialect='postgres',
    )
    assert set(picked.references) == {(ORDERS, 'customer_id'), (ORDERS, 'ordered_at')}
    assert one('select id from orders order by amount desc limit 3').references == [(ORDERS, 'amount')]
    # A name an ORDER BY gives a select item is that item.
    named = one('select id, amount * 2 as doubled from orders order by doubled desc limit 3')
    assert named.references == [(ORDERS, 'amount')]
    assert one('select id from orders order by amount').references == []


@pytest.mark.parametrize('schema', [SCHEMA, {}], ids=['known columns', 'unknown columns'])
@pytest.mark.parametrize(
    ('sql', 'references'),
    [
        (
            'with d as (select distinct customer_id, upper(status) as s from orders) select count(*) as n from d',
            {(ORDERS, 'customer_id'), (ORDERS, 'status')},
        ),
        (
            'select id, amount from orders union select id, amount from payments',
            {(ORDERS, 'id'), (ORDERS, 'amount'), (PAYMENTS, 'id'), (PAYMENTS, 'amount')},
        ),
        (
            'select id from orders intersect all select order_id from payments',
            {(ORDERS, 'id'), (PAYMENTS, 'order_id')},
        ),
        (
            'select id from orders except select order_id from payments',
            {(ORDERS, 'id'), (PAYMENTS, 'order_id')},
        ),
        ('select id from orders union all select id from payments', set()),
    ],
)
def test_the_columns_that_distinct_and_a_union_compare_rows_by_are_references(
    sql: str, references: set[tuple[str, str]], schema: dict[str, Any]
) -> None:
    assert set(one(sql, schema=schema).references) == references


@pytest.mark.parametrize('schema', [SCHEMA, {}], ids=['known columns', 'unknown columns'])
def test_a_distinct_star_is_the_same_condition_whatever_is_selected_from_it(schema: dict[str, Any]) -> None:
    def distinct(columns: str) -> tuple[list[str], set[tuple[str, str]]]:
        result = one(f'with x as (select distinct * from orders) select {columns} from x', schema=schema)
        return result.conditions, set(result.references)

    assert distinct('amount') == distinct('amount, status') == distinct('count(*) as n')
    if not schema:
        assert distinct('amount') == (['DISTINCT: db.main.orders.*'], set())


@pytest.mark.parametrize('schema', [SCHEMA, {}], ids=['known columns', 'unknown columns'])
@pytest.mark.parametrize(
    ('sql', 'condition'),
    [
        (
            'select id, amount from orders union all select id, amount from payments order by amount desc limit 5',
            'ORDER BY: UNION(db.main.orders.amount, db.main.payments.amount) DESC',
        ),
        (
            'with u as (select id, amount from orders union all select id, amount from payments order by 2 limit 5) '
            'select id from u',
            'ORDER BY: UNION(db.main.orders.amount, db.main.payments.amount)',
        ),
    ],
)
def test_the_order_by_of_a_set_operation_names_the_items_of_every_branch(
    sql: str, condition: str, schema: dict[str, Any]
) -> None:
    result = one(sql, schema=schema)
    assert set(result.references) == {(ORDERS, 'amount'), (PAYMENTS, 'amount')}
    assert result.conditions == ['LIMIT: 5', condition]


def test_a_distinct_star_through_a_cte_names_the_relation_it_reads() -> None:
    def distinct(relation: str) -> list[str]:
        return one(f'with s as (select * from {relation}) select distinct * from s', schema={}).conditions

    assert distinct('raw.a') == ['DISTINCT: db.raw.a.*']
    assert distinct('raw.b') == ['DISTINCT: db.raw.b.*']


def test_an_expression_a_set_operation_orders_by_names_the_items_of_every_branch() -> None:
    schema = {'db.main.t1': {'a': 'int', 'b': 'int'}, 'db.main.t2': {'c': 'int', 'd': 'int'}}
    result = one('select a, b from t1 union all select c, d from t2 order by a + b limit 5', schema=schema)
    assert set(result.references) == {
        ('db.main.t1', 'a'),
        ('db.main.t1', 'b'),
        ('db.main.t2', 'c'),
        ('db.main.t2', 'd'),
    }
    assert (
        'ORDER BY: UNION(db.main.t1.a, db.main.t2.c) + UNION(db.main.t1.b, db.main.t2.d)' in result.conditions
    )


def test_a_join_is_labelled_with_its_kind_as_written() -> None:
    """The labels of the reviewing-changes guide: a join's kind is part of its condition."""
    semi = one('select o.id from db.main.orders o semi join db.main.payments p on p.order_id = o.id')
    assert semi.conditions == ['SEMI JOIN ON: db.main.payments.order_id = db.main.orders.id']
    inner = one('select o.id from db.main.orders o inner join db.main.payments p on p.order_id = o.id')
    assert inner.conditions == ['INNER JOIN ON: db.main.payments.order_id = db.main.orders.id']


def test_the_relations_a_star_it_could_not_expand_reads() -> None:
    """Every column of a relation with unknown columns reaches the output of a ``SELECT *`` over it,
    beside any other item and through a CTE, except those it leaves out."""
    assert one('select *, total * 2 as t2 from db.other.ltv').star_reads == {'db.other.ltv': []}
    assert one('select * exclude (region) from db.other.ltv').star_reads == {'db.other.ltv': ['region']}
    assert one('with x as (select * from db.other.ltv) select l.* from x l').star_reads == {
        'db.other.ltv': []
    }
    assert one('with x as (select * from db.other.ltv) select total from x').star_reads == {}


def test_rows_from_a_table_function_or_values_are_a_condition() -> None:
    """No relation describes them, so the SQL that makes them is what they are."""
    assert one('select o.id from db.main.orders o cross join range(2) t(d)').conditions == [
        'ROWS FROM: RANGE(0, 2)'
    ]
    made = one(
        "select o.id from db.main.orders o join (values ('paid', 1)) v(status, w) on v.status = o.status"
    )
    assert "ROWS FROM: VALUES ('paid', 1)" in made.conditions


def test_rows_from_unnest_and_lateral_are_a_condition() -> None:
    """An UNNEST or a LATERAL makes rows from each row of another source, so the rows a query keeps
    depend on it as on a table function."""
    assert one('select o.id, t.x from db.main.orders o cross join unnest([1, 2]) as t(x)').conditions == [
        'ROWS FROM: UNNEST([1, 2])'
    ]
    lateral = one('select o.id, l.y from db.main.orders o, lateral (select o.id + 1 as y) as l')
    assert [c for c in lateral.conditions if c.startswith('ROWS FROM: LATERAL')]
    exploded = one(
        'select o.id, e.x from db.main.orders o lateral view explode(array(o.id)) e as x', dialect='spark'
    )
    assert [c for c in exploded.conditions if c.startswith('ROWS FROM: LATERAL VIEW')]


def test_a_set_returning_function_selected_is_a_condition() -> None:
    """A set-returning function a SELECT selects makes rows of each row it reads, as one joined
    does, in a CTE as in the outer query; one inside a subquery is that subquery's, and a function
    nested in another is one condition."""
    selected = one('select o.id, unnest(o.status) as item from db.main.orders o')
    assert selected.conditions == ['ROWS FROM: UNNEST(db.main.orders.status)']
    assert selected.row_conditions == {'id': [0], 'item': [0]}
    made = one('with t as (select id, unnest(range(amount)) as k from db.main.orders) select id from t')
    assert made.conditions == ['ROWS FROM: UNNEST(RANGE(0, db.main.orders.amount))']
    exploded = one('select explode(o.status) as item from db.main.orders o', dialect='spark')
    assert exploded.conditions == ['ROWS FROM: EXPLODE(db.main.orders.status)']
    assert one('select (select max(x) from unnest([1, 2]) t(x)) as m from db.main.orders').conditions == [
        'ROWS FROM: UNNEST([1, 2])'
    ]


def test_a_join_whose_on_names_no_column_of_what_it_joins_names_the_relation() -> None:
    """``JOIN c ON TRUE`` joins every row of c, and ``JOIN c ON a.amount > 10`` every row of c to
    some rows of a: which relation it joins is which rows it adds, so a relation that no ON of the
    query's inner joins names is listed as joined, as each reading of a relation read more than once
    is. Two such joins to different relations are two conditions, not one; a relation whose column
    an ON names needs no name. An outer join names what it joins on its own side."""
    joined = one(
        f'select o.id, p.method from {ORDERS} o join {CUSTOMERS} c on o.customer_id = c.id join {PAYMENTS} p on TRUE'
    )
    assert joined.conditions == [
        f'JOIN ON: {ORDERS}.customer_id = {CUSTOMERS}.id',
        f'JOIN {PAYMENTS} ON: TRUE',
    ]
    assert one(f'select o.id from {ORDERS} o left join {PAYMENTS} p on o.amount > 10').conditions == [
        f'LEFT JOIN ON: {ORDERS}.amount > 10',
        f'LEFT JOIN {PAYMENTS} ON: {ORDERS}.amount > 10',
    ]
    both = one(f'select count(*) from {ORDERS} o join {CUSTOMERS} c on TRUE join {PAYMENTS} p on TRUE')
    assert both.conditions == [
        f'JOIN {CUSTOMERS} ON: TRUE',
        f'JOIN {ORDERS} ON: TRUE',
        f'JOIN {PAYMENTS} ON: TRUE',
    ]
    assert (
        one(f'select count(*) from {ORDERS} o join {CUSTOMERS} c on TRUE').conditions
        != one(f'select count(*) from {ORDERS} o join {PAYMENTS} p on TRUE').conditions
    )


JOINED_TABLES = {
    'db.main.o': {'id': 'int', 'amount': 'int'},
    'db.main.p': {'id': 'int', 'order_id': 'int'},
    'db.main.c': {'id': 'int'},
    'db.main.e': {'id': 'int'},
}
JOINED_ROWS = (
    'create table o as select * from (values (1, 5), (2, 20), (3, 30)) v(id, amount); '
    'create table p as select * from (values (1, 1), (2, 1), (3, 2)) v(id, order_id); '
    'create table c as select * from (values (1), (2)) v(id); '
    'create table e (id int)'
)


def _joined(sql: str) -> tuple[list[tuple[Any, ...]], tuple[Any, ...]]:
    """The rows DuckDB returns for ``sql`` over o, p and c, and what the build records of it: its
    conditions in the form diff and the lockfile compare them in, its formulas, and the relations
    on the side of an outer join that may find no row."""
    connection = duckdb.connect()
    connection.execute(JOINED_ROWS)
    rows = sorted(connection.execute(sql).fetchall())
    result = one(sql, schema=JOINED_TABLES)
    conditions = sorted(canonical_condition(c, 'duckdb') for c in result.conditions)
    return rows, (conditions, result.expressions, result.nullable)


@pytest.mark.parametrize(
    ('first', 'second'),
    [
        ('select count(*) from o join p on TRUE', 'select count(*) from p join o on TRUE'),
        ('select count(*) from o join p on o.amount > 10', 'select count(*) from p join o on o.amount > 10'),
        (
            'select count(*) from o join p on o.amount > 10 join c on TRUE',
            'select count(*) from o join p on TRUE join c on o.amount > 10',
        ),
        (
            'select count(*) from o join c on TRUE join p on p.order_id = o.id',
            'select count(*) from p join o on o.id = p.order_id join c on TRUE',
        ),
        ('select count(*) from o cross join p', 'select count(*) from o join p on TRUE'),
        ('select count(*) from o, p', 'select count(*) from p cross join o'),
    ],
)
def test_inner_joins_print_the_same_whichever_side_each_relation_is_written_on(
    first: str, second: str
) -> None:
    """An inner join is commutative and associative: which relation is written first, and which of
    two inner joins a whole ON is written on, change no row, and change nothing printed. A cross
    join, a comma join and ``ON TRUE`` are the same join. An ON split into its conjuncts across two
    inner joins (``ON a AND b`` against ``ON a`` and ``ON b``) changes no row either, yet prints
    differently, as each ON is one condition."""
    (rows, printed), (other_rows, other) = _joined(first), _joined(second)
    assert rows == other_rows
    assert printed == other


@pytest.mark.parametrize(
    ('first', 'second'),
    [
        ('select count(*) from o join p on TRUE', 'select count(*) from o join p on TRUE join c on TRUE'),
        ('select count(*) from o join p on o.amount > 10', 'select count(*) from o join c on o.amount > 10'),
        ('select count(*) from o join p on o.amount > 10', 'select count(*) from o join p on TRUE'),
        (
            'select count(*) from o left join p on p.order_id = o.id',
            'select count(*) from p left join o on p.order_id = o.id',
        ),
        # A SEMI or ANTI join keeps the rows of o that find a row of what it joins, or find none:
        # an empty e finds none.
        ('select o.id from o anti join p on TRUE', 'select o.id from o anti join e on TRUE'),
        (
            'select o.id from o semi join p on o.amount > 10',
            'select o.id from o semi join e on o.amount > 10',
        ),
    ],
)
def test_joins_that_return_other_rows_print_differently(first: str, second: str) -> None:
    (rows, printed), (other_rows, other) = _joined(first), _joined(second)
    assert rows != other_rows
    assert printed != other


def test_an_outer_join_prints_which_side_it_keeps() -> None:
    """A LEFT JOIN is not commutative: written the other way round, it keeps the other side's rows."""
    assert (
        _joined('select count(*) from o left join p on TRUE')[1]
        != _joined('select count(*) from p left join o on TRUE')[1]
    )


def test_every_column_the_sql_names_is_read_even_where_nothing_uses_it() -> None:
    """A column a CTE selects and passes on, which neither the output nor a filter reads, is still
    read: without it the statement fails. A correlated subquery's columns are of the relation they
    name, a table function's are of none, and a star names none: it selects what the relation has."""
    assert one(
        f'with a as (select id, amount from {ORDERS}), b as (select id, amount from a) select id from b'
    ).columns_read == [(ORDERS, 'amount'), (ORDERS, 'id')]
    assert one(
        f'select o.id from {ORDERS} o where exists (select 1 from {PAYMENTS} p where p.order_id = o.id) '
        'order by o.amount'
    ).columns_read == [(ORDERS, 'amount'), (ORDERS, 'id'), (PAYMENTS, 'order_id')]
    assert one(f'select o.id, x.n from {ORDERS} o, range(3) x(n)').columns_read == [(ORDERS, 'id')]
    assert one(f'with p as (select * from {PAYMENTS}) select order_id from p').columns_read == []


def test_a_column_a_star_leaves_out_renames_or_replaces_is_read() -> None:
    """``SELECT * EXCLUDE (total)`` fails without total as surely as ``SELECT total``, and so does a
    REPLACE of it, through a CTE as from the relation. A RENAME of it is counted too, with caution:
    DuckDB passes over a name it cannot find."""
    assert one(f'select * exclude (total) from {ORDERS}', schema=STARRED).columns_read == [(ORDERS, 'total')]
    assert one(f'select o.* rename (total as t2) from {ORDERS} o', schema=STARRED).columns_read == [
        (ORDERS, 'total')
    ]
    assert one(f'select * replace (1 as total) from {ORDERS}', schema=STARRED).columns_read == [
        (ORDERS, 'total')
    ]
    assert one(
        f'with x as (select * from {ORDERS}) select * exclude (total) from x', schema=STARRED
    ).columns_read == [(ORDERS, 'total')]
    assert one(
        f'select * exclude (total) from {ORDERS} o join {PAYMENTS} p on p.order_id = o.id', schema=STARRED
    ).columns_read == [(ORDERS, 'id'), (ORDERS, 'total'), (PAYMENTS, 'order_id')]


STARRED = {ORDERS: {'id': 'int', 'total': 'int'}, PAYMENTS: {'id': 'int', 'order_id': 'int'}}


def test_a_sample_is_a_condition() -> None:
    """TABLESAMPLE and DuckDB's USING SAMPLE keep some of the rows they read."""
    assert one(f'select id from {ORDERS} tablesample reservoir(1 rows)').conditions == [
        'SAMPLE: TABLESAMPLE RESERVOIR (1 ROWS)'
    ]
    assert one(f'select id from {ORDERS} using sample 10%').conditions == [
        'SAMPLE: TABLESAMPLE SYSTEM (10 PERCENT)'
    ]


def test_rows_of_a_source_that_reads_no_relation_are_a_condition() -> None:
    """A CTE or subquery that reads no relation makes its rows itself, as VALUES does: joined, it
    keeps or repeats the rows of what it is joined to as its SQL says."""
    assert one(
        f'with params as (select 2 as wanted) select t.id from {ORDERS} t join params p on t.id = p.wanted'
    ).conditions == [f'JOIN ON: {ORDERS}.id = 2', 'ROWS FROM: SELECT 2 AS wanted']
    once = one(f'select o.id from {ORDERS} o left join (select 1 as x) s on TRUE').conditions
    twice = one(
        f'select o.id from {ORDERS} o left join (select 1 as x union all select 1) s on TRUE'
    ).conditions
    assert 'ROWS FROM: SELECT 1 AS x' in once
    assert once != twice


def test_rows_a_pivot_or_unpivot_makes_are_a_condition() -> None:
    """A PIVOT groups the rows it reads, one row per value of the columns it does not pivot, and an
    UNPIVOT makes several rows of each: the rows either keeps are those of its SQL, whatever the
    source is called."""
    pivoted = "ROWS FROM: PIVOT(SUM(db.main.orders.amount) FOR db.main.orders.status IN ('a', 'b'))"
    for sql in (
        "select p.id, p.a from db.main.orders pivot (sum(amount) for status in ('a', 'b')) p",
        "select q.id, q.a from db.main.orders pivot (sum(amount) for status in ('a', 'b')) q",
        "select p.id from (select * from db.main.orders) s pivot (sum(amount) for status in ('a', 'b')) p",
    ):
        assert one(sql).conditions == [pivoted], sql
    assert one(
        'select u.id, u.k, u.v from db.main.orders unpivot (v for k in (amount, customer_id)) u'
    ).conditions == ['ROWS FROM: UNPIVOT(v FOR k IN (db.main.orders.amount, db.main.orders.customer_id))']


def test_conditions_do_not_depend_on_alias_names() -> None:
    """A Snowflake TABLE(...) source, a table function in FROM and a subquery in a filter name
    their columns by relation and drop their aliases, so renaming an alias changes no condition."""
    spellings = [
        (
            'select o.amount as v from db.main.orders o, table(flatten(input => o.status)) f',
            'select q.amount as v from db.main.orders q, table(flatten(input => q.status)) g',
            'snowflake',
        ),
        (
            'select o.amount from db.main.orders o, table(generator(rowcount => 3)) g',
            'select q.amount from db.main.orders q, table(generator(rowcount => 3)) h',
            'snowflake',
        ),
        (
            'select o.id from db.main.orders o, jsonb_array_elements(o.status) e',
            'select q.id from db.main.orders q, jsonb_array_elements(q.status) x',
            'postgres',
        ),
        (
            'select o.id from db.main.orders o where exists '
            '(select 1 from db.main.payments p where p.order_id = o.id)',
            'select q.id from db.main.orders q where exists '
            '(select 1 from db.main.payments r where r.order_id = q.id)',
            'duckdb',
        ),
        (
            'select o.id from db.main.orders o where o.id in (select p.order_id from db.main.payments p)',
            'select q.id from db.main.orders q where q.id in (select r.order_id from db.main.payments r)',
            'duckdb',
        ),
    ]
    for first, second, dialect in spellings:
        conditions = one(first, dialect=dialect).conditions
        assert conditions and conditions == one(second, dialect=dialect).conditions, (first, conditions)
    assert one(spellings[0][0], dialect='snowflake').conditions == [
        'ROWS FROM: TABLE(FLATTEN(input => db.main.orders.status))'
    ]
    assert one(spellings[3][0]).conditions == [
        'WHERE: EXISTS(SELECT 1 AS "1" FROM db.main.payments WHERE db.main.payments.order_id = db.main.orders.id)',
        'WHERE: db.main.payments.order_id = db.main.orders.id',
    ]


def test_rows_from_unnest_and_lateral_do_not_depend_on_alias_names() -> None:
    """Renaming an alias changes no condition, so it makes no lockfile pin or receipt stale."""
    spellings = [
        (
            'select o.id, t.n from db.main.orders o cross join unnest([o.amount, o.customer_id]) as t(n)',
            'select ord.id, x.n from db.main.orders ord cross join unnest([ord.amount, ord.customer_id]) as x(n)',
        ),
        (
            'select o.id, l.m from db.main.orders o, lateral (select p.method as m from db.main.payments p '
            'where p.order_id = o.id) as l',
            'select ord.id, z.m from db.main.orders ord, lateral (select pay.method as m from db.main.payments pay '
            'where pay.order_id = ord.id) as z',
        ),
    ]
    for first, second in spellings:
        made = [c for c in one(first).conditions if c.startswith('ROWS FROM')]
        assert made and made == [c for c in one(second).conditions if c.startswith('ROWS FROM')]
    exploded = [
        one(
            f'select {a}.id, {b}.x from db.main.orders {a} lateral view explode(array({a}.amount)) {b} as x',
            dialect='spark',
        ).conditions
        for a, b in (('o', 'e'), ('ord', 'items'))
    ]
    assert exploded[0] == exploded[1] == ['ROWS FROM: LATERAL VIEW EXPLODE(ARRAY(db.main.orders.amount))']
    assert one(spellings[0][0]).conditions == [
        'ROWS FROM: UNNEST([db.main.orders.amount, db.main.orders.customer_id])'
    ]


@pytest.mark.parametrize(
    ('a', 'b'),
    [
        (
            "WHERE: o.status <> 'x' AND o.d >= DATE '2020-01-01'",
            "WHERE: o.d >= '2020-01-01' AND 'x' != o.status",
        ),
        ("WHERE: o.status IN ('x')", "WHERE: NOT o.status <> 'x'"),
        (
            "WHERE: o.d BETWEEN '2020-01-01' AND '2020-12-31'",
            "WHERE: o.d <= '2020-12-31' AND '2020-01-01' <= o.d",
        ),
        ("WHERE: NOT o.status = ANY(['x'])", "WHERE: o.status <> 'x'"),
        ("WHERE: o.status NOT IN (VALUES ('x'), ('y'))", "WHERE: NOT o.status IN ('x', 'y')"),
        ("WHERE: o.status NOT LIKE 'x'", "WHERE: o.status <> 'x'"),
        ("WHERE: o.d >= TIMESTAMP '2020-01-01 00:00:00'", "WHERE: o.d >= DATE '2020-01-01'"),
        ("WHERE: o.status IN ('y', 'x', 'x')", "WHERE: o.status IN ('x', 'y')"),
        ("WHERE: o.status NOT IN ('x', 'x')", "WHERE: o.status <> 'x'"),
    ],
)
def test_conditions_that_filter_alike_have_one_key(a: str, b: str) -> None:
    from konstruct.core.sql import condition_key

    assert condition_key(a, 'duckdb') == condition_key(b, 'duckdb')
    assert condition_key("WHERE: o.status = 'x'", 'duckdb') != condition_key(
        "WHERE: o.status <> 'x'", 'duckdb'
    )


@pytest.mark.parametrize(
    ('a', 'b', 'dialect'),
    [
        ("WHERE: o.status NOT IN UNNEST(['x'])", "WHERE: o.status <> 'x'", 'bigquery'),
        ("WHERE: o.status IN UNNEST(['x', 'y'])", "WHERE: o.status IN ('x', 'y')", 'bigquery'),
    ],
)
def test_a_list_written_as_an_array_is_a_list(a: str, b: str, dialect: str) -> None:
    from konstruct.core.sql import condition_key

    assert condition_key(a, dialect) == condition_key(b, dialect)


def test_a_typed_literal_on_a_column_of_another_type_keeps_its_type() -> None:
    import sqlglot

    from konstruct.core.sql import normal_condition

    def normal(text: str, untimed: tuple[str, ...] = ()) -> str:
        return normal_condition(sqlglot.parse_one(text, read='duckdb'), 'duckdb', untimed=untimed).sql()

    assert normal("note = DATE '2020-01-01'", ('note',)) != normal("note = '2020-01-01'", ('note',))
    assert normal("d = DATE '2020-01-01'") == normal("d = '2020-01-01'")
    assert normal('d >= MAKE_DATE(2020, 1, 1)') == normal("d >= '2020-01-01'")


def test_patterns_and_untyped_times_keep_their_meaning() -> None:
    from konstruct.core.sql import condition_key

    # A wildcard is a pattern, not a value.
    assert condition_key("WHERE: o.status NOT LIKE 'x%'", 'duckdb') != condition_key(
        "WHERE: o.status <> 'x%'", 'duckdb'
    )
    # A string that looks like a midnight timestamp is only a day where the column is a date or time.
    assert condition_key("WHERE: o.note = '2020-01-01 00:00:00'", 'duckdb') != condition_key(
        "WHERE: o.note = '2020-01-01'", 'duckdb'
    )


# check-sql: one small case for each finding, against the shop of tests/test_checksql.py (or, for
# a rule about ontology packs, its Stripe warehouse)

CHECK_SQL_CASES = [
    (
        'missing-filter',
        'select c.region, sum(o.amount) as net_revenue from raw.orders o '
        'join raw.customers c on c.customer_id = o.customer_id group by 1',
    ),
    ('formula-differs', "select sum(amount * 2) as net_revenue from raw.orders where status <> 'returned'"),
    ('recomputes-measure', "select sum(amount) as net_revenue from raw.orders where status <> 'returned'"),
    ('retired-column', 'select sum(gross_revenue) as total from mart.customer_revenue'),
    (
        'fan-out',
        'select sum(o.amount) as total from raw.orders o join raw.payments p on p.order_id = o.order_id',
    ),
    (
        'mixed-grain',
        'select o.order_id, r.net_revenue from raw.orders o '
        'join mart.customer_revenue r on r.customer_id = o.customer_id',
    ),
    (
        'join-off-relationship',
        'select o.order_id, c.name from raw.orders o join raw.customers c on o.order_id = c.customer_id',
    ),
    ('unknown-join', 'select o.order_id from raw.orders o join raw.payments p on o.status = p.method'),
    # Against Stripe's tables, which an ontology pack binds: its ids are presumed unique.
    (
        'presumed-key',
        'select sum(c.amount) from stripe.charge c join stripe.customer u on u.id = c.customer_id',
    ),
    ('conflicting-column', 'select sum(p.amount) as order_total from raw.payments p'),
    # Against a shop whose raw amounts are in cents.
    ('minor-units', 'select sum(tax_paid) from raw.orders'),
    ('unknown-relation', 'select * from raw.orderz'),
    ('unknown-column', 'select amount_total from raw.orders'),
    ('unparsed', 'select sum(amount from raw.orders'),
    (
        'unchecked',
        'select p.customer_id, p.returned from (pivot raw.orders on status using sum(amount) group by customer_id) p',
    ),
]


@pytest.fixture(scope='module')
def check_sql_shop(tmp_path_factory: pytest.TempPathFactory) -> Any:
    from konstruct.analysis.checksql import Checker
    from tests.test_checksql import make_shop

    return Checker(make_shop(tmp_path_factory.mktemp('check_sql_shop')))


def test_every_check_sql_rule_has_a_case() -> None:
    from konstruct.analysis.checksql import RULES

    assert sorted({rule for rule, _ in CHECK_SQL_CASES}) == sorted(RULES)


PACK_RULES = frozenset({'presumed-key'})
"""The rules whose case runs against tables an ontology pack binds."""
ITEMS_RULES = frozenset({'minor-units'})
"""The rules whose case runs against the shop whose raw amounts are in cents."""


@pytest.fixture(scope='module')
def check_sql_items(tmp_path_factory: pytest.TempPathFactory) -> Any:
    from konstruct.analysis.checksql import Checker
    from tests.test_checksql import make_items

    return Checker(make_items(tmp_path_factory.mktemp('check_sql_items')))


@pytest.fixture(scope='module')
def check_sql_stripe(tmp_path_factory: pytest.TempPathFactory) -> Any:
    import duckdb

    from konstruct import Project
    from konstruct.analysis.checksql import Checker
    from tests.test_checksql import STRIPE

    root = tmp_path_factory.mktemp('check_sql_stripe')
    con = duckdb.connect(str(root / 'warehouse.duckdb'))
    con.execute(STRIPE)
    con.close()
    return Checker(Project(root).build(run_dbt=False).graph)


@pytest.mark.parametrize(('rule', 'sql'), CHECK_SQL_CASES)
def test_check_sql_finds_each_rule(
    check_sql_shop: Any, check_sql_stripe: Any, check_sql_items: Any, rule: str, sql: str
) -> None:
    checker = (
        check_sql_stripe if rule in PACK_RULES else check_sql_items if rule in ITEMS_RULES else check_sql_shop
    )
    result = checker.check(sql)
    assert [f.rule for f in result.findings] == [rule], str(result)


# Self-joins of two small tables, two or three readings of them, to check the readings' names
# against what DuckDB returns.
PAIRS_TABLE = {
    'db.main.t': {'id': 'int', 'parent_id': 'int', 'amount': 'int', 'kind': 'text'},
    'db.main.u': {'id': 'int', 'region': 'text', 'score': 'int'},
}
PAIRS_ROWS = (
    "create table t as select * from (values (1, null, 10, 'x'), (2, 1, 20, 'y'), (3, 1, 30, 'x'), "
    "(4, 2, 15, 'y'), (5, 3, 30, 'x'), (6, 2, 5, 'y')) v(id, parent_id, amount, kind); "
    "create table u as select * from (values (1, 'n', 10), (2, 's', 25), (3, 'n', 30)) v(id, region, score)"
)
# The conditions joining reading Y to an earlier reading X, by their relations: X and Y the same
# relation or not, tautologies among them, and ONs that do not name the reading they join.
JOINS = {
    ('t', 't'): [
        'TRUE',
        "X.kind = 'x'",
        'Y.parent_id = X.id',
        'X.parent_id = Y.id',
        'X.kind = Y.kind',
        'Y.amount > X.amount',
        'Y.parent_id = X.parent_id',
        'X.kind = X.kind',
        'Y.kind = Y.kind',
    ],
    ('t', 'u'): ['TRUE', 'X.amount > 10', 'Y.id = X.parent_id', 'Y.id = X.id', 'Y.score > X.amount'],
    ('u', 't'): ['Y.parent_id = X.id', 'Y.amount < X.score'],
    ('u', 'u'): ['TRUE', "X.region = 'n'", 'X.region = Y.region', 'Y.id = X.id', 'X.region = X.region'],
}
FILTERS = {'t': ["R.kind = 'x'", 'R.amount > 10'], 'u': ["R.region = 'n'"]}
COLUMNS = {'t': ['id', 'amount', 'parent_id'], 'u': ['id', 'score']}
ALIASES = 'abc'
_ALIAS = re.compile(r'\b([abc])\.')


# How a self-join reads t: itself, or through CTEs, each a reading of t that every reference reads
# once more; with the CTEs it defines and those its readings of t reference in turn.
_UNION = "select * from t union all select * from t where kind = 'y'"
SELF_JOIN_CTES: dict[str, tuple[list[str], list[str]]] = {
    'plain': ([], []),
    'one cte': (['r as (select * from t)'], ['r']),
    'two ctes': (['ra as (select * from t)', 'rb as (select * from t)'], ['ra', 'rb']),
    'a union cte': ([f'r as ({_UNION})'], ['r']),
    'a cte of a union cte': (
        ['q as (select * from t union all select * from t)', 'r as (select * from q)'],
        ['r'],
    ),
}


@st.composite
def self_joins(draw: st.DrawFn) -> dict[str, Any]:
    """Two or three readings of t and u, the first of t, each joined to an earlier one, with a
    filter, and as output two of their columns or a difference, COUNT(*) alone, or a star."""
    relations = ['t', *draw(st.lists(st.sampled_from('tu'), min_size=1, max_size=2))]
    readings = list(zip(ALIASES, relations, strict=False))
    joins = []
    for index, (alias, relation) in enumerate(readings[1:], 1):
        earlier, kind = draw(st.sampled_from(readings[:index]))
        condition = draw(st.sampled_from(JOINS[kind, relation]))
        joins.append(
            (
                draw(st.sampled_from(['', 'left '])),
                condition.replace('X.', f'{earlier}.').replace('Y.', f'{alias}.'),
            )
        )
    filtered, kind = draw(st.sampled_from(readings))
    filter_ = draw(st.sampled_from(['', *FILTERS[kind]])).replace('R.', f'{filtered}.')
    pool = [f'{alias}.{c}' for alias, relation in readings for c in COLUMNS[relation]]
    pool += [
        f'{x}.amount - {y}.amount' for x, rx in readings for y, ry in readings if x != y and rx == ry == 't'
    ]
    output = draw(st.sampled_from(['columns', 'count', 'star']))
    if output == 'count':
        items = ['count(*)']
    elif output == 'star':
        items = [f'{draw(st.sampled_from(readings))[0]}.*']
    else:
        items = draw(st.lists(st.sampled_from(pool), min_size=1, max_size=2, unique=True))
    return {
        'relations': relations,
        'joins': joins,
        'filter': filter_,
        'items': items,
        'form': draw(st.sampled_from(list(SELF_JOIN_CTES))),
        'unknown': draw(st.booleans()),
    }


@st.composite
def changed(draw: st.DrawFn, spec: dict[str, Any]) -> dict[str, Any]:
    """``spec`` with one of its parts reading another reading of the same relation."""
    readings = list(zip(ALIASES, spec['relations'], strict=False))
    pairs = [(x, y) for x, rx in readings for y, ry in readings if x != y and rx == ry]
    if not pairs:
        return spec
    x, y = draw(st.sampled_from(pairs))
    swap = draw(st.booleans())

    def moved(text: str) -> str:
        return _ALIAS.sub(lambda m: (y if m[1] == x else x if swap and m[1] == y else m[1]) + '.', text)

    parts = [('join', i) for i in range(len(spec['joins']))] + [('filter', 0), ('items', 0)]
    part, index = draw(st.sampled_from(parts))
    other = {**spec, 'joins': list(spec['joins']), 'items': list(spec['items'])}
    if part == 'join':
        side, condition = other['joins'][index]
        condition = moved(condition)
        if any(ALIASES.index(m[1]) > index + 1 for m in _ALIAS.finditer(condition)):
            return spec  # a reading joined later is not there yet
        other['joins'][index] = (draw(st.sampled_from([side, 'left ' if not side else ''])), condition)
    elif part == 'filter':
        other['filter'] = moved(spec['filter'])
    else:
        other['items'] = [moved(item) for item in spec['items']]
    return other


def _self_join(spec: dict[str, Any], *, reorder: bool = False) -> str:
    """The SQL of ``spec``; with ``reorder``, with other aliases and its select items and CTEs the
    other way round."""
    names = dict(zip(ALIASES, 'zyx' if reorder else ALIASES, strict=True))

    def aliased(text: str) -> str:
        return _ALIAS.sub(lambda m: names[m[1]] + '.', text)

    items = [
        f'{aliased(item)} as c{i}' if '*' not in item else aliased(item)
        for i, item in enumerate(spec['items'])
    ]
    if reorder:
        items.reverse()
    defined, ctes = SELF_JOIN_CTES[spec['form']]
    sources = []
    t_readings = 0
    for relation in spec['relations']:
        if relation == 't' and ctes:
            sources.append(ctes[t_readings % len(ctes)])
            t_readings += 1
        else:
            sources.append(relation)
    first = f'{sources[0]} {names["a"]}'
    joined = ''.join(
        f' {side}join {source} {names[alias]} on {aliased(condition)}'
        for (side, condition), source, alias in zip(spec['joins'], sources[1:], ALIASES[1:], strict=False)
    )
    where = f' where {aliased(spec["filter"])}' if spec['filter'] else ''
    body = f'select {", ".join(items)} from {first}{joined}{where}'
    if reorder and len(defined) == len(ctes):
        # CTEs that read each other stay in order; those that do not are written the other way.
        defined = list(reversed(defined))
    return f'with {", ".join(defined)} {body}' if defined else body


def _left_self_join(item: str, unknown: bool) -> dict[str, Any]:
    """``with r as (select * from t) select <item> as c0 from r a left join r b on b.parent_id =
    a.parent_id``: through a CTE, ``b`` is the reading on the nullable side."""
    return {
        'relations': ['t', 't'],
        'joins': [('left ', 'b.parent_id = a.parent_id')],
        'filter': '',
        'items': [item],
        'form': 'one cte',
        'unknown': unknown,
    }


def _union_self_join(first: str, second: str) -> dict[str, Any]:
    """``with q as (select * from t union all select * from t), r as (select * from q) select
    <first>.amount as c0, <second>.id as c1 from r a left join r b on b.amount > a.amount where
    <first>.kind = 'x'``: each reference to r reads both branches of q once more."""
    return {
        'relations': ['t', 't'],
        'joins': [('left ', 'b.amount > a.amount')],
        'filter': f"{first}.kind = 'x'",
        'items': [f'{first}.amount', f'{second}.id'],
        'form': 'a cte of a union cte',
        'unknown': False,
    }


def _cross_self_join(relations: list[str]) -> dict[str, Any]:
    """``select count(*) from t a join <b> on TRUE [join <c> on TRUE]``: every reading joined to
    every row of the others."""
    return {
        'relations': relations,
        'joins': [('', 'TRUE')] * (len(relations) - 1),
        'filter': '',
        'items': ['count(*)'],
        'form': 'plain',
        'unknown': False,
    }


def _printed(sql: str, unknown: bool = False) -> tuple[Any, ...]:
    """What the build records of a statement's rows and columns, its conditions in the form diff
    and the lockfile compare them in."""
    result = one(sql, schema={} if unknown else PAIRS_TABLE)
    conditions = sorted(canonical_condition(c, 'duckdb') for c in result.conditions)
    return conditions, result.expressions, result.nullable, result.star_reads


def _analysed(sql: str, unknown: bool = False) -> bool:
    """Whether the build traces the lineage of ``sql``."""
    errors = one(sql, schema={} if unknown else PAIRS_TABLE).errors
    return not any(error.startswith(LINEAGE_FAILED) for error in errors)


def _rows(sql: str) -> list[tuple[Any, ...]]:
    connection = duckdb.connect()
    connection.execute(PAIRS_ROWS)
    cursor = connection.execute(sql)
    names = [d[0] for d in cursor.description]
    rows = [tuple(sorted(zip(names, row, strict=True), key=lambda p: p[0])) for row in cursor.fetchall()]
    return sorted(rows, key=repr)


@settings(max_examples=200, deadline=None)
@given(self_joins())
def test_a_self_join_prints_the_same_whatever_its_aliases_and_the_order_of_its_items_and_ctes(
    spec: dict[str, Any],
) -> None:
    assert _printed(_self_join(spec), spec['unknown']) == _printed(
        _self_join(spec, reorder=True), spec['unknown']
    )


def _through_one_reference(printed: Any) -> Any:
    """``printed`` with each reading of t, ``t#2``, named as read through a CTE's reference,
    ``t#1/2``."""
    if isinstance(printed, str):
        return re.sub(r'(?<!\w)t#(\d+)', r't#1/\1', printed)
    if isinstance(printed, dict):
        return {_through_one_reference(k): _through_one_reference(v) for k, v in printed.items()}
    if isinstance(printed, (list, tuple)):
        return type(printed)(_through_one_reference(item) for item in printed)
    return printed


@settings(max_examples=200, deadline=None)
@given(self_joins())
@example(_left_self_join('b.id', False))
def test_a_self_join_through_a_cte_prints_as_it_does_over_the_relation_itself(spec: dict[str, Any]) -> None:
    """Each reference to ``with r as (select * from t)`` reads t once more, on its own side of the
    join: a self-join of r prints as the same self-join of t, with each reading ``t#2`` named
    ``t#1/2``, the CTE's one reading of t through the reference's."""
    plain = _printed(_self_join({**spec, 'form': 'plain'}), spec['unknown'])
    through = _printed(_self_join({**spec, 'form': 'one cte'}), spec['unknown'])
    assert through == _through_one_reference(plain)


@settings(max_examples=150, deadline=None)
@given(self_joins(), st.sampled_from(['a', 'b']))
def test_the_branches_of_a_union_print_the_same_either_way_round(spec: dict[str, Any], kept: str) -> None:
    spec = {**spec, 'items': ['a.id', 'a.amount']}
    other = f"select {kept}.id as c0, {kept}.amount as c1 from t {kept} where {kept}.kind = 'y'"
    first = _self_join(spec)
    assert _printed(f'{first} union all {other}') == _printed(f'{other} union all {first}')


@st.composite
def self_join_pairs(draw: st.DrawFn) -> tuple[dict[str, Any], dict[str, Any]]:
    """A self-join, and one of its parts moved to another reading or another self-join in the same
    form, both with columns known or both without."""
    spec = draw(self_joins())
    other = draw(st.one_of(changed(spec), self_joins().map(lambda o: {**o, 'form': spec['form']})))
    return spec, {**other, 'unknown': spec['unknown']}


@settings(max_examples=400, deadline=None)
@given(self_join_pairs())
@example((_left_self_join('a.id', False), _left_self_join('b.id', False)))
@example((_left_self_join('a.id', True), _left_self_join('b.id', True)))
@example((_union_self_join('a', 'b'), _union_self_join('b', 'a')))
@example((_cross_self_join(['t', 't']), _cross_self_join(['t', 't', 'u'])))
def test_self_joins_that_return_other_rows_print_differently(
    pair: tuple[dict[str, Any], dict[str, Any]],
) -> None:
    """A change to which reading a self-join's parts read, or another self-join of the same
    readings, that changes its rows is a change to what it prints."""
    spec, other = pair
    first, second = _self_join(spec), _self_join(other)
    # A statement the build cannot analyse is reported as such, and prints nothing to compare.
    assume(_analysed(first, spec['unknown']) and _analysed(second, spec['unknown']))
    if _rows(first) != _rows(second):
        assert _printed(first, spec['unknown']) != _printed(second, spec['unknown']), (first, second)


# A self-join of t on its parent, read directly, through a CTE each reading references, through
# a CTE that reads another, and through one CTE and the CTE it reads; with the names it gives the
# two readings of t.
SELF_JOIN_FORMS = {
    'plain': ('select {s}.id as c0 from t a {j} join t b on b.parent_id = a.parent_id', ('1', '2')),
    'through a cte': (
        'with r as (select * from t) select {s}.id as c0 from r a {j} join r b on b.parent_id = a.parent_id',
        ('1/1', '1/2'),
    ),
    'through two ctes': (
        'with q as (select * from t), r as (select * from q) '
        'select {s}.id as c0 from r a {j} join r b on b.parent_id = a.parent_id',
        ('1/1', '1/2'),
    ),
    'through ctes two levels apart': (
        'with q as (select * from t), r as (select * from q) '
        'select {s}.id as c0 from r a {j} join q b on b.parent_id = a.parent_id',
        ('1/1', '1/2'),
    ),
}


@pytest.mark.parametrize('form', list(SELF_JOIN_FORMS))
@pytest.mark.parametrize(
    ('join', 'expected'),
    [
        # For a.id and then b.id as c0: the reading c0 is of, and the reading on the nullable side
        # (None where both are, as of t read once).
        ('left', ((2, 1), (2, 2))),
        ('right', ((1, 1), (2, 1))),
        ('full', ((2, None), (2, None))),
    ],
)
def test_which_reading_of_a_self_join_is_on_the_nullable_side_is_printed_through_ctes(
    form: str, join: str, expected: tuple[tuple[int, int | None], ...]
) -> None:
    """``r a LEFT JOIN r b`` finds no row of ``b``'s reading of t through ``r`` where ``a``'s has
    one: ``b.id`` can be NULL and ``a.id`` cannot, through CTEs as when the join reads t itself.
    Each reference to a CTE reads what the CTE reads once more, on its own side of the join. The
    symmetric FULL JOIN returns the same rows either way, and prints the same."""
    sql, names = SELF_JOIN_FORMS[form]
    one_way, other_way = (sql.format(s=s, j=join) for s in 'ab')
    reading = {n: f'db.main."t#{name}"' for n, name in enumerate(names, 1)}
    for statement, (column, nullable) in zip((one_way, other_way), expected, strict=True):
        side = join.upper()
        assert _printed(statement) == (
            [f'{side} JOIN ON: {reading[1]}.parent_id = {reading[2]}.parent_id'],
            {'c0': f'{reading[column]}.id'},
            {'db.main.t' if nullable is None else f'db.main.t#{names[nullable - 1]}': side},
            {},
        )
        assert _printed(statement, unknown=True) == _printed(statement)
    assert (_rows(one_way) != _rows(other_way)) == (join != 'full')
    assert (_printed(one_way) != _printed(other_way)) == (join != 'full')


UNION_SELF_JOIN = (
    "select {x}.amount as c0, {y}.id as c1 from r a left join r b on b.amount > a.amount where {x}.kind = 'x'"
)


def test_a_self_join_through_a_cte_of_a_union_names_the_readings_of_each_branch() -> None:
    """Each reference to r reads both branches of q once more: a column of r is the UNION of its
    branches' columns, each through the reading of r it is read in (``t#2/1`` is the second
    branch through the first reference), and the reading of r on the nullable side is both of
    its branches'. Moving the columns and the filter from one reading to the other prints so."""
    sql = 'with q as (select * from t union all select * from t), r as (select * from q) ' + UNION_SELF_JOIN

    def through(reference: int, column: str) -> str:
        return f'UNION(db.main."t#1/{reference}".{column}, db.main."t#2/{reference}".{column})'

    one_way, other_way = sql.format(x='a', y='b'), sql.format(x='b', y='a')
    assert _rows(one_way) != _rows(other_way)
    join = f'LEFT JOIN ON: (({through(1, "amount")})) > (({through(2, "amount")}))'
    nullable = {'db.main.t#1/1': 'LEFT', 'db.main.t#2/1': 'LEFT'}
    assert _printed(one_way) == (
        [join, f"WHERE: (({through(2, 'kind')})) = 'x'"],
        {'c0': through(2, 'amount'), 'c1': through(1, 'id')},
        nullable,
        {},
    )
    assert _printed(other_way) == (
        [join, f"WHERE: (({through(1, 'kind')})) = 'x'"],
        {'c0': through(1, 'amount'), 'c1': through(2, 'id')},
        nullable,
        {},
    )


@pytest.mark.parametrize(
    'ctes',
    [
        'r as (select * from t union all select * from t)',
        'q as (select * from t union all select * from t), r as (select * from q)',
        'q as (select * from t union all select * from t), r as (select * from q where amount > 15)',
        'q as (select id, amount, kind from t union all select id, score, region from u), r as (select * from q)',
    ],
    ids=['a union cte', 'a cte of a union cte', 'a filtered cte of a union cte', 'a union of two relations'],
)
@pytest.mark.parametrize('unknown', [False, True], ids=['known columns', 'unknown columns'])
def test_a_self_join_through_a_union_prints_which_reading_each_part_reads(ctes: str, unknown: bool) -> None:
    """A union read through a CTE referenced twice, or through a CTE that reads it, or filtered on
    the way: which reading the columns and the filter are of changes the rows, and the print."""
    one_way, other_way = (f'with {ctes} {UNION_SELF_JOIN.format(x=x, y=y)}' for x, y in ('ab', 'ba'))
    assert _rows(one_way) != _rows(other_way)
    assert _printed(one_way, unknown) != _printed(other_way, unknown)
    # Every column of the formulas is named by its relation, not by a CTE or an alias.
    assert not any(re.search(r'(?<![\w"])[abqr]\.', text) for text in _printed(one_way, unknown)[1].values())


@pytest.mark.parametrize('dialect', [None, 'duckdb', 'postgres', 'snowflake'])
def test_a_quoted_name_with_no_characters_is_an_empty_string(dialect: str | None) -> None:
    """BigQuery writes the empty string ``""``, which other dialects would read as a quoted name
    with no characters, a name no dialect accepts: a dbt project read with no adapter known lost
    the lineage of every column of a model that compares a column with ``""``."""
    sql = (
        'with e as (select * from raw.t), l as (select * from e qualify dense_rank() over (order by ts desc) = 1), '
        's as (select nullif(trim(a), "") as a from l) select * from s'
    )
    result = one(sql, dialect=dialect, schema={'raw.t': {'a': 'UNKNOWN', 'ts': 'UNKNOWN'}}, guessed=['raw.t'])
    assert result.errors == []
    assert [s.column for s in result.columns['a']] == ['a']
    assert "''" in result.expressions['a']


@pytest.mark.xfail(
    strict=True,
    reason=(
        'qualify meets an identifier with no name in a star of a CTE whose UNION branches are stars '
        'over a relation with unknown columns, and the build reports that column lineage failed'
    ),
)
def test_a_star_of_a_union_of_stars_over_unknown_columns_is_analysed() -> None:
    assert _analysed(
        "with r as (select * from t union all select * from t where kind = 'y') "
        "select a.* from r a where a.kind = 'x'",
        unknown=True,
    )


BY_NAME = 'with q as (select id, amount from t union all {op} select amount, id from t) '


def test_a_union_by_name_takes_its_branches_columns_by_name() -> None:
    """``UNION ALL BY NAME`` matches its branches' columns by name, and ``UNION ALL`` by position:
    the same branches return other rows, and a column and a condition of each print so."""
    query = 'select a.amount as c0 from q a where a.id > 2'
    by_name, by_position = (BY_NAME.format(op=op) + query for op in ('by name', ''))
    assert _rows(by_name) != _rows(by_position)
    assert _printed(by_name) == (
        ['WHERE: (UNION(db.main."t#1".id, db.main."t#2".id)) > 2'],
        {'c0': 'UNION(db.main."t#1".amount, db.main."t#2".amount)'},
        {},
        {},
    )
    assert _printed(by_position) != _printed(by_name)
    # BigQuery's CORRESPONDING is the same match by name.
    corresponding = one(
        BY_NAME.format(op='corresponding').replace('by name', '') + query,
        schema=PAIRS_TABLE,
        dialect='bigquery',
    )
    assert corresponding.expressions == {'c0': 'UNION(db.main.`t#1`.amount, db.main.`t#2`.amount)'}


def test_a_self_join_of_a_union_by_name_prints_which_reading_it_returns() -> None:
    """Each reading of a union by name reads its branches by name, on its own side of the join."""
    sql = BY_NAME.format(op='by name') + 'select {x}.amount as c0 from q a left join q b on b.id = a.amount'
    one_way, other_way = sql.format(x='a'), sql.format(x='b')
    assert _rows(one_way) != _rows(other_way)
    assert _printed(one_way) != _printed(other_way)
    # b, joined by its id, is the reading on the nullable side, and a.amount the other's column.
    nullable = {'db.main.t#1/1': 'LEFT', 'db.main.t#2/1': 'LEFT'}
    for statement, reference in ((one_way, 2), (other_way, 1)):
        column = f'UNION(db.main."t#1/{reference}".amount, db.main."t#2/{reference}".amount)'
        assert _printed(statement)[1:3] == ({'c0': column}, nullable)


def test_a_symmetric_self_join_is_not_a_tautology() -> None:
    """``on a.k = b.k`` joins each order to every order of its kind, ``on a.k = a.k`` to every
    order: 19 rows against 56 of PAIRS_ROWS's 6 orders, which the readings' names tell apart. The
    symmetric join prints the same whichever way round it is written."""
    sql = 'select count(*) from t a join t b on {on}'
    symmetric, tautology = (_printed(sql.format(on=on)) for on in ('a.kind = b.kind', 'a.kind = a.kind'))
    assert _rows(sql.format(on='a.kind = b.kind')) != _rows(sql.format(on='a.kind = a.kind'))
    assert symmetric != tautology
    assert symmetric == _printed(sql.format(on='b.kind = a.kind'))


def test_readings_said_the_same_of_are_still_numbered_apart() -> None:
    """Joined to the same order, b and c are said the same of; joined to each other, they are not:
    each reading has a number of its own either way."""
    first = 'select count(*) from t a join t b on b.parent_id = a.id join t c on c.parent_id = a.id'
    second = first.replace('on c.parent_id = a.id', 'on b.parent_id = c.id')
    assert _rows(first) != _rows(second)
    assert _printed(first) != _printed(second)
    assert len(set(re.findall(r't#\d', ' '.join(_printed(first)[0])))) == 3


@pytest.mark.parametrize(
    ('before', 'after'),
    [
        ("o.region = 'n'", "d.region = 'n'"),
        ('o.score', 'd.score'),
    ],
    ids=['a filter', 'a column'],
)
def test_a_relation_read_twice_through_another_has_two_readings(before: str, after: str) -> None:
    """A flight's origin and destination are two readings of the airports, joined through the
    flights: moving a filter, or a column, from one to the other changes the rows."""
    sql = 'select f.id, {x} as x from t f join u o on o.id = f.parent_id join u d on d.id = f.id where f.amount > 0'
    first, second = sql.format(x=before), sql.format(x=after)
    if 'region' in before:
        first = sql.format(x='f.amount') + f' and {before}'
        second = sql.format(x='f.amount') + f' and {after}'
    assert _rows(first) != _rows(second)
    assert _printed(first) != _printed(second)


@pytest.mark.parametrize('cte', [False, True], ids=['plain', 'through a cte'])
def test_which_reading_a_star_passes_on_is_printed(cte: bool) -> None:
    sql = 'select {s}.* from t a join t b on b.parent_id = a.id'
    if cte:
        sql = 'with r as (select * from t) ' + sql.replace(' t ', ' r ')
    one_way, other_way = (_printed(sql.format(s=s), unknown=True) for s in 'ab')
    assert _rows(sql.format(s='a')) != _rows(sql.format(s='b'))
    assert one_way != other_way
    assert any(c.startswith('SELECT: ') for c in one_way[0])


def test_a_distinct_star_through_a_cte_names_the_reference_it_passes_on() -> None:
    sql = 'with r as (select * from t) select distinct {s}.* from r x join r y on y.parent_id = x.id'
    assert _rows(sql.format(s='x')) != _rows(sql.format(s='y'))
    assert _printed(sql.format(s='x'), unknown=True) != _printed(sql.format(s='y'), unknown=True)


def test_without_readings_touches_only_relation_names_and_keeps_their_escapes() -> None:
    from konstruct.core.sql import without_readings

    assert (
        without_readings('db.main."orders#2".id = db.main.t."acct#2"')
        == 'db.main.orders.id = db.main.t."acct#2"'
    )
    assert without_readings('db.main."events##2#1".id') == 'db.main."events##2".id'
    assert (
        without_readings('EXISTS(SELECT 1 FROM db.main."orders#1/2")')
        == 'EXISTS(SELECT 1 FROM db.main.orders)'
    )


@pytest.mark.parametrize(
    ('first', 'second'),
    [
        (
            'select amount from t except select score as amount from u',
            'select score as amount from u except select amount from t',
        ),
        (
            "select amount from t where kind = 'x' except all select amount from t where kind = 'y'",
            "select amount from t where kind = 'y' except all select amount from t where kind = 'x'",
        ),
        (
            'with r as (select a.amount from t a join t b on b.parent_id = a.id) '
            'select amount from r except select amount from t where amount > 10',
            'with r as (select a.amount from t a join t b on b.parent_id = a.id) '
            'select amount from t where amount > 10 except select amount from r',
        ),
    ],
    ids=['two relations', 'except all over one relation', 'a self-join in a cte'],
)
def test_the_branches_of_an_except_are_in_their_order(first: str, second: str) -> None:
    """An EXCEPT takes the rows of its second branch from those of its first: the other way
    round, it returns other rows."""
    assert _rows(first) != _rows(second)
    assert _printed(first) != _printed(second)


@pytest.mark.parametrize('on', ['TRUE', "a.kind = 'x'"])
def test_a_join_whose_on_does_not_name_its_reading_names_it_in_its_label(on: str) -> None:
    """``b`` is joined on an ON that does not name it and ``c`` on one that names both the same way:
    which of them a column is from is which rows it has, as a ``b`` with no parent has no ``c``."""
    sql = f'select a.id, {{x}}.amount as amount from t a left join t b on {on} left join t c on c.parent_id = b.parent_id'
    assert _rows(sql.format(x='b')) != _rows(sql.format(x='c'))
    assert _printed(sql.format(x='b')) != _printed(sql.format(x='c'))


def test_a_comparison_between_readings_written_the_other_way_round_is_the_same() -> None:
    sql = 'select a.id, b.id as other from t a join t b on {on} where a.kind = {k}'
    for k in ("'x'", 'b.kind'):
        one_way, other_way = (
            _printed(sql.format(on=on, k=k)) for on in ('a.amount < b.amount', 'b.amount > a.amount')
        )
        assert one_way == other_way


@settings(max_examples=150, deadline=None)
@given(
    st.sampled_from(['TRUE', "a.kind = 'x'", 'a.amount > 10', 'a.parent_id IS NULL']),
    st.sampled_from([*JOINS['t', 't'], "b.kind = 'y'"]),
    st.sampled_from(['left ', '', 'full ']),
    st.sampled_from(['amount', 'id', 'parent_id']),
    st.booleans(),
)
def test_outer_joins_whose_on_does_not_name_the_reading_they_join_print_their_rows(
    on: str, then: str, side: str, column: str, also_a: bool
) -> None:
    """``b`` is joined on an ON that names only ``a``, ``c`` on one that names ``b``: which of
    the readings a column is from changes the rows, and so what is printed."""
    then = then.replace('X.', 'b.').replace('Y.', 'c.')
    outputs = {x: f'{"a.id, " if also_a else ""}{x}.{column} as v' for x in 'bc'}
    sql = 'select {o} from t a left join t b on ' + on + f' {side}join t c on {then}'
    first, second = (sql.format(o=outputs[x]) for x in 'bc')
    if _rows(first) != _rows(second):
        assert _printed(first) != _printed(second), (first, second)


@pytest.mark.parametrize('operator', ['IS DISTINCT FROM', 'IS NOT DISTINCT FROM'])
def test_a_null_safe_comparison_between_readings_written_the_other_way_round_is_the_same(
    operator: str,
) -> None:
    sql = 'select a.id, b.id as other from t a join t b on {on} and a.amount < b.amount'
    one_way, other_way = (
        _printed(sql.format(on=on))
        for on in (f'a.parent_id {operator} b.parent_id', f'b.parent_id {operator} a.parent_id')
    )
    assert one_way == other_way


@pytest.mark.timing
def test_a_formula_that_doubles_at_each_cte_stays_small_and_quick() -> None:
    """Each CTE reads the one before twice, so the formula inlined to its source doubles at every
    level: past a size, a part is named by the digest of its canonical text, so 30 levels take
    moments and the expression stays small, and the same formula still compares equal."""
    import time

    parts = ['c0 as (select x as a from db.main.t)']
    parts += [f'c{i} as (select a * 2 + a as a from c{i - 1})' for i in range(1, 31)]
    sql = 'create table db.main.out as with ' + ', '.join(parts) + ' select a from c30'
    started = time.process_time()
    first = one(sql)
    assert time.process_time() - started < 10
    assert len(first.expressions['a']) < 50_000
    assert 'KONSTRUCT_DIGEST(' in first.expressions['a']
    assert one(sql).expressions == first.expressions
    changed = one(sql.replace('select x as a', 'select x + 1 as a'))
    assert changed.expressions['a'] != first.expressions['a']


@pytest.mark.parametrize('schema', [{}, {'db.raw.orders': {'order_date': 'VARCHAR', 'amount': 'INT'}}])
def test_an_alias_that_shadows_its_own_source_column_is_read_as_that_column_elsewhere(
    schema: dict[str, dict[str, str]],
) -> None:
    """``nullif(order_date, '')::date as order_date`` reads the source's ``order_date``, so the
    source has it, and a name ``order_date`` elsewhere in the query is that column, as the warehouse
    reads it before the alias; with the source's columns unknown, the whole model was left out."""
    sql = (
        'with source as (select * from raw.orders), cleaned as (\n'
        "  select nullif(order_date, '')::date as order_date,\n"
        "    extract(year from nullif(order_date, '')::date) as order_year, amount from source\n"
        '  where order_date is not null\n'
        ')\nselect * from cleaned where amount > 0'
    )
    found = one(sql, schema=schema)
    assert not any(e.startswith('column lineage failed') for e in found.errors), found.errors
    assert found.expressions['order_date'] == "CAST(NULLIF(db.raw.orders.order_date, '') AS DATE)"
    assert found.expressions['order_year'] == (
        "EXTRACT(YEAR FROM CAST(NULLIF(db.raw.orders.order_date, '') AS DATE))"
    )
    assert {r.column for r in found.columns['order_year']} == {'order_date'}
    con = duckdb.connect()
    con.execute(
        "create schema raw; create table raw.orders as select '2026-03-04' as order_date, 5 as amount"
    )
    assert con.execute(sql).fetchall() == [(datetime.date(2026, 3, 4), 2026, 5)]


@pytest.mark.parametrize(
    ('written', 'expression'),
    [
        ('date_trunc(session_date, isoweek)', "DATE_TRUNC('ISOWEEK', db.main.sessions.session_date)"),
        ('date_trunc(s.session_date, month)', "DATE_TRUNC('MONTH', db.main.sessions.session_date)"),
        ('timestamp_trunc(session_date, hour)', 'TIMESTAMP_TRUNC(db.main.sessions.session_date, HOUR)'),
        ("date_trunc('month', week)", "DATE_TRUNC('MONTH', db.main.sessions.week)"),
    ],
)
def test_a_truncation_with_its_date_part_last_reads_the_column_it_truncates(
    written: str, expression: str
) -> None:
    """With no dialect known, BigQuery's ``DATE_TRUNC(session_date, ISOWEEK)`` was read as the
    unit-first dialects write it: the part as a column, and the column as the unit."""
    sql = f'select {written} as starts from db.main.sessions s'
    schema = {'db.main.sessions': {'session_date': 'date', 'week': 'date'}}
    found = one(sql, schema=schema, dialect=None)
    assert found.expressions['starts'] == expression
    assert {r.column for r in found.columns['starts']} == {
        'week' if written.endswith(' week)') else 'session_date'
    }


def _diamond(levels: int) -> str:
    """A statement whose CTEs each join the one before to itself: it reads ``db.main.t`` 2^levels times."""
    parts = ['c0 as (select id, x as a from db.main.t)']
    parts += [
        f'c{i} as (select l.id, l.a + r.a as a from c{i - 1} l join c{i - 1} r on l.id = r.id)'
        for i in range(1, levels + 1)
    ]
    return 'create table db.main.out as with ' + ', '.join(parts) + f' select a from c{levels}'


def test_a_statement_that_reads_a_relation_past_the_limit_is_not_analysed() -> None:
    """Each CTE joined to itself doubles the readings of the table under it, and every column's
    lineage walks each: past MAX_READINGS the statement's column lineage fails at once, naming the
    relation and the count, instead of taking minutes and gigabytes (16 levels took 34.5 s and
    961 MB), so the review names the model as unread; well under it, as main did, it is analysed."""
    import time

    from konstruct.core.sql import MAX_READINGS

    assert MAX_READINGS == 16_384
    schema = {'db.main.t': {'id': 'int', 'x': 'int'}}
    started = time.process_time()
    found = one(_diamond(20), schema=schema)
    assert time.process_time() - started < 5
    assert found.errors == [
        f'{LINEAGE_FAILED}: reads db.main.t 1,048,576 times through CTEs referenced more than once '
        '(more than 16,384)'
    ]
    assert not found.expressions
    assert not one(_diamond(11), schema=schema).errors  # 2,048 readings, which main analysed in 1 s


_GROUPED = 'select customer_id, sum(amount) as total from db.main.orders WHERE group by customer_id'
_TOTALS = f'with t as ({_GROUPED})\n'


def _keyed(sql: str) -> list[list[str]]:
    """The columns of each join ``sql`` records as keeping every row once."""
    return [join['columns'] for join in one(sql.replace('WHERE ', '')).keyed_joins]


def test_a_left_join_to_a_grouping_by_its_key_keeps_each_row_once() -> None:
    """A left join to a query grouped by the columns its ON sets equal to a column of the other side,
    as they are or both cast to text, keeps each row once, and is recorded with the columns read
    from it. Nothing after it may merge or match rows by their values: a UNION that removes
    duplicates, an EXCEPT or an INTERSECT, ALL or not, in the query, in a CTE that reads it or after a
    subquery it is in. A UNION ALL keeps every row. A collation or a cast to a number can match two
    keys to one row, and so can a key computed on the other side."""
    joined = f'{_TOTALS}select c.id, t.total from db.main.customers c left join t on ON\n'
    assert _keyed(joined.replace('ON', 't.customer_id = c.id')) == [['total']]
    assert _keyed(joined.replace('ON', 'c.id = t.customer_id')) == [['total']]
    assert _keyed(joined.replace('ON', 'cast(t.customer_id as varchar) = cast(c.id as varchar)')) == [
        ['total']
    ]
    for on in (
        't.customer_id = c.id collate nocase',
        't.customer_id collate nocase = c.id',
        'cast(t.customer_id as int) = c.id',
        'cast(t.customer_id as varchar) = c.id',
        't.customer_id = c.id + 1',
        't.customer_id = 1',
    ):
        assert _keyed(joined.replace('ON', on)) == [], on
    kept = joined.replace('ON', 't.customer_id = c.id').rstrip()
    for grouping in ('rollup (customer_id)', 'cube (customer_id)', 'grouping sets ((customer_id), ())'):
        assert _keyed(kept.replace('group by customer_id', f'group by {grouping}')) == [], grouping
    for grouping, dialect in (('with rollup', 'mysql'), ('with totals', 'clickhouse')):
        rolled = kept.replace('WHERE group by customer_id', f'group by customer_id {grouping}')
        assert one(rolled.replace('::varchar', ''), dialect=dialect).keyed_joins == [], grouping
        assert one(rolled.replace(f' {grouping}', ''), dialect=dialect).keyed_joins, grouping
    assert _keyed(f'{kept} union all select 1, 2') == [['total']]
    for tail in (
        'union select 1, 2',
        'except select 1, 2',
        'except all select 1, 2',
        'intersect select 1, 2',
        'intersect all select 1, 2',
    ):
        assert _keyed(f'{kept} {tail}') == [], tail
    inner = kept.removeprefix(_TOTALS).replace('left join t', f'left join ({_GROUPED}) t')
    assert _keyed(inner) == [['total']]
    assert _keyed(f'select * from ({inner}) j union select 1, 2') == []
    assert (
        _keyed(f'{_TOTALS[:-2]}, j as ({kept[len(_TOTALS) :]} union select 1, 2) select id, total from j')
        == []
    )
    assert (
        _keyed(f'{_TOTALS[:-2]}, j as ({kept[len(_TOTALS) :]}) select id, total from j union select 1, 2')
        == []
    )
    assert (
        _keyed(
            f'{_TOTALS[:-2]}, j as ({kept[len(_TOTALS) :]}), k as (select id, total from j union select 1, 2)\n'
            'select id, total from k'
        )
        == []
    )

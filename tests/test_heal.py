"""``konstruct heal``: a source table changed shape, the SQL that reads it rewritten, and a proof that
no number moved. The plain SQL fixture has no dbt project; jaffle_shop covers dbt and Jinja."""

from __future__ import annotations

import json
import shutil
import subprocess
from decimal import Decimal
from pathlib import Path
from typing import Any

import duckdb
import pytest

from konstruct import Project, _core
from konstruct.analysis import heal as healing
from konstruct.analysis.heal import FORMAT_VERSION, MAX_RUNS, PATCH, RECEIPT, Heal
from konstruct.analysis.query import QueryError
from tests.conftest import copy_example

FIXTURE = Path(__file__).parent / 'fixtures' / 'heal_shop'

RENAME = 'rename raw.orders.amount to total'
DERIVE = 'raw.orders.amount = amount_cents / 100'
MOVE = 'move raw.orders.email to raw.customers.email via customer_id'
RECODE = "recode raw.orders.status 'completed' -> 'done'"


def warehouse(root: Path, ddl: str) -> None:
    """Gives the project a DuckDB warehouse that holds the tables ``ddl`` creates, which is what lists
    their columns, in order, for the graph: the evidence a ``*`` is written out from."""
    con = duckdb.connect(str(root / 'warehouse.duckdb'))
    con.execute(ddl)
    con.close()
    toml = root / 'konstruct.toml'
    before = toml.read_text(encoding='utf-8') if toml.exists() else ''
    toml.write_text(
        before + '\n[[warehouse]]\ntype = "duckdb"\npath = "warehouse.duckdb"\n', encoding='utf-8'
    )


@pytest.fixture(scope='module')
def shop(tmp_path_factory: pytest.TempPathFactory) -> Project:
    root = tmp_path_factory.mktemp('heal_shop') / 'heal_shop'
    shutil.copytree(FIXTURE, root)
    warehouse(root, (FIXTURE / 'sql' / 'raw_schema.sql').read_text(encoding='utf-8'))
    project = Project(root)
    project.build(run_dbt=False, warehouses=True)
    return project


@pytest.fixture(scope='module')
def jaffle(tmp_path_factory: pytest.TempPathFactory) -> Project:
    project = Project(copy_example(tmp_path_factory.mktemp('heal_jaffle')))
    project.build(run_dbt=False, warehouses=False)
    return project


@pytest.fixture(scope='module')
def renamed(shop: Project, tmp_path_factory: pytest.TempPathFactory) -> Heal:
    return shop.heal(RENAME, out=tmp_path_factory.mktemp('rename') / 'heal')


def short(key: str) -> str:
    """A relation's schema and name: the warehouse that lists the tables adds its own catalog."""
    return key.removeprefix('warehouse.')


def status(result: Heal) -> dict[str, str]:
    return {short(r.relation): r.status for r in result.relations}


def files(result: Heal) -> set[str]:
    return {f['path'] for f in result.files}


# The grammar, in Rust


def test_the_grammar_reads_every_kind_of_statement() -> None:
    statements = json.loads(
        _core.heal_parse(f'{RENAME}; {DERIVE}; {MOVE}; {RECODE}; recode raw.orders.code 1 -> 2')
    )
    assert [s['kind'] for s in statements] == ['rename', 'replace', 'move', 'recode', 'recode']
    assert statements[1]['reads'] == ['amount_cents'] and statements[1]['expr'] == 'amount_cents / 100'
    assert statements[2]['target'] == 'raw.customers.email' and statements[2]['via'] == 'customer_id'


@pytest.mark.parametrize(
    'text',
    [
        '',
        'raw.orders.amount',
        'rename raw.orders.amount',
        'raw.orders.amount = 5',
        'raw.orders.amount = amount + 1',
        'move raw.orders.email to raw.customers.email',
        "recode raw.orders.status 'a' -> 'a'",
        'x' * 5000,
        'raw.orders.amount = amount_cents * 1e400',
        'raw.orders.amount = 0 / amount_cents',
        'raw.orders.amount = amount_cents / 0',
        "recode raw.orders.status 'a\\b' -> 'c'",
    ],
)
def test_text_that_is_not_the_grammar_is_refused(shop: Project, tmp_path: Path, text: str) -> None:
    with pytest.raises(QueryError):
        shop.heal(text, runs=1, out=tmp_path / 'heal')


def test_a_change_must_name_a_column_of_a_source_table(shop: Project, tmp_path: Path) -> None:
    for text in (
        'rename analytics.completed_orders.amount to total',
        'rename raw.orders to total',
        'rename raw.orders.nowhere to total',
        f'{RENAME}; recode raw.orders.amount 1 -> 2',
    ):
        with pytest.raises(QueryError):
            shop.heal(text, runs=1, out=tmp_path / 'heal')
    with pytest.raises(QueryError, match='runs'):
        shop.heal(RENAME, runs=MAX_RUNS + 1, out=tmp_path / 'heal')


# A rename, on plain SQL files and an Airflow SQL task


def test_a_rename_heals_every_relation_that_reads_the_column(renamed: Heal) -> None:
    assert status(renamed) == {
        'analytics.amount_text': 'healed',
        'analytics.completed_orders': 'healed',
        'analytics.customer_revenue': 'healed',
        'analytics.daily_orders': 'healed',
        'analytics.legacy_dump': 'refused',
        'analytics.monthly_revenue': 'healed',
        'analytics.order_emails': 'healed',
        'analytics.orders_copy': 'healed',
        'analytics.shipped_value': 'healed',
        'analytics.status_mix': 'healed',
    }
    # The Airflow task's file is among those rewritten, with both of its statements.
    assert 'dags/sql/daily_orders.sql' in files(renamed)
    assert renamed.checked >= 11 and renamed.identical >= 10


def test_a_rename_keeps_every_output_name_and_changes_only_the_reads(renamed: Heal) -> None:
    diff = renamed.diff
    assert '+    o.total AS amount,' in diff
    assert '+    SUM(o.total) AS revenue' in diff
    assert (
        '+SELECT "order_id", "customer_id", "status", total AS "amount", "email", "order_date" FROM raw.orders;'
        in diff
    )
    assert '+    SELECT order_id, total AS amount, DATE_TRUNC' in diff
    assert 'legacy_dump' not in diff
    assert renamed.patch == PATCH and (Path(renamed.out) / PATCH).read_text(encoding='utf-8') == diff


def test_what_cannot_be_rewritten_is_reported_with_why_and_never_patched(renamed: Heal) -> None:
    (refused,) = [r for r in renamed.unhealed if short(r.relation) == 'analytics.legacy_dump']
    assert refused.status == 'refused' and refused.edits == 0
    assert refused.reason is not None and 'EXCLUDE' in refused.reason
    assert not renamed.proved
    assert 'sql/models/legacy_dump.sql' not in files(renamed)


def test_the_receipt_holds_the_proof(renamed: Heal) -> None:
    receipt = json.loads((Path(renamed.out) / RECEIPT).read_text(encoding='utf-8'))
    assert receipt['format_version'] == FORMAT_VERSION
    assert receipt['change'] == RENAME and receipt['runs'] == 3
    assert [t['seed'] for t in receipt['twin']['runs']] == [1, 2, 3]
    assert receipt['totals']['healed'] == len(renamed.healed)
    assert receipt['patch_sha256'] and receipt['diff'] == renamed.diff
    assert {f['path'] for f in receipt['files']} == files(renamed)
    assert all(f['sha256_before'] != f['sha256_after'] for f in receipt['files'])
    assert all(entry['identical'] for entry in receipt['proof'])


def test_a_heal_changes_no_file_of_the_project(shop: Project, tmp_path: Path) -> None:
    def snapshot() -> dict[str, bytes]:
        return {
            str(p.relative_to(shop.root)): p.read_bytes()
            for p in shop.root.rglob('*')
            if p.is_file() and 'konstruct-out' not in p.parts
        }

    before = snapshot()
    shop.heal(RENAME, runs=1, out=tmp_path / 'heal')
    assert snapshot() == before


# The patch is checked on its own, not by the proof that cleared it


def hand_data(con: duckdb.DuckDBPyConnection) -> None:
    con.execute(
        """
        INSERT INTO raw.customers VALUES (1, 'smb', NULL), (2, 'enterprise', NULL), (3, 'smb', NULL), (4, NULL, NULL);
        INSERT INTO raw.orders VALUES
            (10, 1, 'completed', 120.50, 'a@x.io', DATE '2024-01-03'),
            (11, 1, 'pending', 20.00, 'a@x.io', DATE '2024-01-09'),
            (12, 2, 'completed', 300.25, 'b@x.io', DATE '2024-02-01'),
            (13, 2, 'shipped', 80.00, 'b@x.io', DATE '2024-02-14'),
            (14, 3, 'cancelled', 0.00, 'c@x.io', DATE '2024-02-20'),
            (15, 3, 'completed', 99.99, 'c@x.io', DATE '2024-03-05');
        INSERT INTO raw.payments VALUES (1, 10, 'card', 120.50), (2, 12, 'card', 300.25), (3, 12, 'coupon', 0.00);
        """
    )


SCHEMA = """
CREATE SCHEMA raw; CREATE SCHEMA analytics;
CREATE TABLE raw.customers (customer_id BIGINT, segment VARCHAR, signed_up_at TIMESTAMP);
CREATE TABLE raw.orders (order_id BIGINT, customer_id BIGINT, status VARCHAR, amount DECIMAL(12,2),
                         email VARCHAR, order_date DATE);
CREATE TABLE raw.payments (payment_id BIGINT, order_id BIGINT, payment_method VARCHAR, paid DECIMAL(12,2));
"""

NEW_SHAPE = {
    RENAME: 'ALTER TABLE raw.orders RENAME COLUMN amount TO total',
    DERIVE: (
        'ALTER TABLE raw.orders ADD COLUMN amount_cents BIGINT; '
        'UPDATE raw.orders SET amount_cents = CAST(round(amount * 100) AS BIGINT); '
        'ALTER TABLE raw.orders DROP COLUMN amount'
    ),
    MOVE: (
        'ALTER TABLE raw.customers ADD COLUMN email VARCHAR; '
        'UPDATE raw.customers SET email = (SELECT min(o.email) FROM raw.orders o '
        'WHERE o.customer_id = raw.customers.customer_id); '
        'ALTER TABLE raw.orders DROP COLUMN email'
    ),
    RECODE: "UPDATE raw.orders SET status = 'done' WHERE status = 'completed'",
}


def run_sql_files(root: Path, shape: str | None, texts: dict[str, str]) -> duckdb.DuckDBPyConnection:
    """The project's SQL files, as they are or as ``texts`` replaces them, run over hand-written rows
    in the old shape or in the new one."""
    con = duckdb.connect()
    con.execute(SCHEMA)
    hand_data(con)
    if shape is not None:
        con.execute(shape)
    paths = sorted([*root.glob('sql/models/*.sql'), *root.glob('dags/sql/*.sql')])
    for path in paths:
        relative = path.relative_to(root).as_posix()
        try:
            con.execute(texts.get(relative, path.read_text(encoding='utf-8')))
        except duckdb.Error:
            continue
    return con


def table(con: duckdb.DuckDBPyConnection, name: str) -> list[tuple[Any, ...]]:
    def tidy(value: Any) -> Any:
        return round(float(value), 6) if isinstance(value, (float, Decimal)) else value

    columns = [c[0] for c in con.execute(f'DESCRIBE analytics.{name}').fetchall()]
    rows = con.execute(f'SELECT {", ".join(sorted(columns))} FROM analytics.{name}').fetchall()
    return sorted((tuple(tidy(v) for v in row) for row in rows), key=repr)


@pytest.mark.parametrize('change', [RENAME, DERIVE, MOVE, RECODE])
def test_the_patch_gives_the_same_tables_over_the_new_shape_as_the_old_code_over_the_old(
    shop: Project, tmp_path: Path, change: str
) -> None:
    result = shop.heal(change, out=tmp_path / 'heal')
    assert result.healed
    patched = {f['path']: (shop.root / f['path']).read_text(encoding='utf-8') for f in result.files}
    # Apply the patch to the files with git, which is what a user does.
    scratch = tmp_path / 'apply'
    for path in patched:
        (scratch / path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(shop.root / path, scratch / path)
    applied = subprocess.run(
        ['git', 'apply', '--unsafe-paths', str(Path(result.out) / PATCH)],
        cwd=scratch,
        capture_output=True,
        text=True,
    )
    assert applied.returncode == 0, applied.stderr
    new_texts = {path: (scratch / path).read_text(encoding='utf-8') for path in patched}
    assert all(new_texts[p] != patched[p] for p in patched)
    old = run_sql_files(shop.root, None, {})
    new = run_sql_files(shop.root, NEW_SHAPE[change], new_texts)
    for relation in result.healed:
        name = relation.relation.split('.')[-1]
        assert table(new, name) == table(old, name), (change, name)


# A replacement, a move and a recode


def test_a_replacement_is_read_through_the_expression_and_keeps_the_type_text_depends_on(
    shop: Project, tmp_path: Path
) -> None:
    result = shop.heal(DERIVE, out=tmp_path / 'heal')
    assert status(result)['analytics.completed_orders'] == 'healed'
    cast = 'CAST(CAST(o.amount_cents AS DECIMAL(38, 8)) / 100 AS DECIMAL(12, 2))'
    assert f'+    {cast} AS amount,' in result.diff
    assert f'+    SUM({cast})' in result.diff
    # A cast of the amount to text reads its digits and its scale: the quotient is written as the
    # type the column had, so the text is the same and the proof clears it.
    assert status(result)['analytics.amount_text'] == 'healed'


def test_a_replacement_that_changes_the_type_of_an_output_is_not_proved_the_same(tmp_path: Path) -> None:
    # No definition gives the type of amount: the twin draws it as a decimal, the quotient is a double.
    project = small_project(
        tmp_path,
        {'sql/models/m.sql': 'CREATE TABLE analytics.m AS SELECT order_id, amount FROM raw.orders;\n'},
    )
    result = project.heal(DERIVE, runs=1, out=tmp_path / 'heal')
    assert not result.proved
    (m,) = [r for r in result.unhealed if short(r.relation) == 'analytics.m']
    assert m.status == 'unproved' and m.reason is not None and 'type' in m.reason, m.reason


def test_a_division_over_a_column_of_no_declared_type_is_refused_where_it_truncates(tmp_path: Path) -> None:
    project = small_project(
        tmp_path,
        {
            'konstruct.toml': 'dialect = "postgres"\n',
            'sql/models/m.sql': 'CREATE TABLE analytics.m AS SELECT order_id, amount FROM raw.orders;\n',
        },
    )
    result = project.heal(DERIVE, runs=1, out=tmp_path / 'heal')
    assert not result.proved and result.patch is None
    (m,) = [r for r in result.unhealed if short(r.relation) == 'analytics.m']
    assert m.status == 'refused' and m.reason is not None and 'DECIMAL(p, s)' in m.reason, m.reason


def test_a_moved_column_is_read_through_a_join_on_the_key(shop: Project, tmp_path: Path) -> None:
    result = shop.heal(MOVE, out=tmp_path / 'heal')
    assert status(result)['analytics.order_emails'] == 'healed'
    assert status(result)['analytics.orders_copy'] == 'healed'
    assert (
        '+FROM raw.orders AS o LEFT JOIN raw.customers AS heal_customers '
        'ON o.customer_id = heal_customers.customer_id'
    ) in result.diff
    assert '+    heal_customers.email AS email,' in result.diff
    assert 'LOWER(heal_customers.email) AS email_lower' in result.diff
    # legacy_dump reads the column through a star with EXCLUDE, which is not rewritten.
    (refused,) = [r for r in result.unhealed if short(r.relation) == 'analytics.legacy_dump']
    assert refused.status == 'refused' and 'EXCLUDE' in (refused.reason or '')
    assert 'legacy_dump' not in result.diff


def test_a_recoded_value_changes_in_comparisons_and_is_mapped_back_where_it_is_output(
    shop: Project, tmp_path: Path
) -> None:
    result = shop.heal(RECODE, out=tmp_path / 'heal')
    assert set(status(result)) >= {
        'analytics.completed_orders',
        'analytics.customer_revenue',
        'analytics.legacy_dump',
        'analytics.orders_copy',
        'analytics.status_mix',
    }
    assert "+WHERE o.status = 'done';" in result.diff
    assert "+WHERE o.status IN ('done', 'shipped')" in result.diff
    assert "CASE WHEN status = 'done' THEN 'completed' ELSE status END AS status," in result.diff
    assert status(result)['analytics.status_mix'] == 'healed'


def test_several_changes_are_proved_together(shop: Project, tmp_path: Path) -> None:
    result = shop.heal(f'{RENAME}; {RECODE}', out=tmp_path / 'heal')
    assert status(result)['analytics.completed_orders'] == 'healed'
    assert "o.status = 'done'" in result.diff and 'o.total AS amount' in result.diff


# What the proof is for


def test_an_unhealable_project_gets_no_patch_and_no_stale_one(shop: Project, tmp_path: Path) -> None:
    root = tmp_path / 'legacy'
    (root / 'sql' / 'models').mkdir(parents=True)
    shutil.copy(FIXTURE / 'sql' / 'raw_schema.sql', root / 'sql')
    (root / 'sql' / 'models' / 'joined.sql').write_text(
        'CREATE TABLE analytics.joined AS SELECT o.amount, o.* EXCLUDE (order_id) FROM raw.orders AS o;\n',
        encoding='utf-8',
    )
    project = Project(root)
    project.build(run_dbt=False, warehouses=False)
    out = tmp_path / 'heal'
    # A patch an earlier heal left is not the patch of this one.
    shop.heal(RENAME, runs=1, out=out)
    assert (out / PATCH).exists()
    result = project.heal(RENAME, runs=1, out=out)
    assert [r.status for r in result.relations] == ['refused'] and result.diff == ''
    assert result.patch is None and not (out / PATCH).exists()
    assert json.loads((out / RECEIPT).read_text(encoding='utf-8'))['patch'] is None


def test_a_heal_leaves_the_last_one_as_it_was_when_it_fails(shop: Project, tmp_path: Path) -> None:
    out = tmp_path / 'heal'
    shop.heal(RENAME, runs=1, out=out)
    receipt = (out / RECEIPT).read_text(encoding='utf-8')
    with pytest.raises(QueryError):
        shop.heal('rename raw.orders.nowhere to x', runs=1, out=out)
    assert (out / RECEIPT).read_text(encoding='utf-8') == receipt


def test_a_directory_that_is_not_a_heals_own_is_refused(shop: Project, tmp_path: Path) -> None:
    other = tmp_path / 'mine'
    other.mkdir()
    (other / 'notes.txt').write_text('keep', encoding='utf-8')
    with pytest.raises(QueryError):
        shop.heal(RENAME, runs=1, out=other)
    assert (other / 'notes.txt').read_text(encoding='utf-8') == 'keep'


def test_twins_are_independent_and_the_proof_is_the_same_each_time(shop: Project, tmp_path: Path) -> None:
    a = shop.heal(RENAME, runs=2, seed=5, out=tmp_path / 'a')
    b = shop.heal(RENAME, runs=2, seed=5, out=tmp_path / 'b')
    assert a.diff == b.diff and a.twin['runs'] == b.twin['runs']
    seeds = [run['seed'] for run in a.twin['runs']]
    assert seeds == [5, 6]
    rows = [run['rows']['raw.orders'] for run in a.twin['runs']]
    assert all(rows)


# jaffle_shop: dbt, Jinja and seeds


def test_jaffle_shop_a_rename_is_read_through_ref_and_a_star(jaffle: Project, tmp_path: Path) -> None:
    result = jaffle.heal('rename raw_payments.amount to amount_cents', out=tmp_path / 'heal')
    assert result.proved and status(result) == {'jaffle_shop.main.stg_payments': 'healed'}
    assert (
        '+    select "id", "order_id", "payment_method", amount_cents AS "amount" from {{ ref(\'raw_payments\') }}'
    ) in result.diff
    assert result.identical == result.checked >= 5


def test_jaffle_shop_a_recode_is_mapped_back_where_the_staging_model_outputs_it(
    jaffle: Project, tmp_path: Path
) -> None:
    result = jaffle.heal("recode raw_orders.status 'returned' -> 'sent_back'", out=tmp_path / 'heal')
    assert result.proved
    assert 'CASE WHEN "status" = \'sent_back\' THEN \'returned\' ELSE "status" END AS "status"' in result.diff
    assert result.files[0]['path'] == 'models/staging/stg_orders.sql'


def test_jaffle_shop_a_replacement(jaffle: Project, tmp_path: Path) -> None:
    result = jaffle.heal('raw_payments.amount = amount_cents / 100', out=tmp_path / 'heal')
    assert status(result)['jaffle_shop.main.stg_payments'] == 'healed'
    assert 'amount_cents / 100 AS "amount"' in result.diff


# The surfaces


def test_the_command_exits_by_what_was_proved(
    shop: Project, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from konstruct.interfaces.cli import main

    base = ['-C', str(shop.root), 'heal']
    assert main([*base, RENAME, '-o', str(tmp_path / 'a'), '--runs', '1']) == 1
    out = capsys.readouterr().out
    assert 'Healed' in out and 'Not healed' in out and 'legacy_dump' in out
    patch = tmp_path / 'p.patch'
    main([*base, RENAME, '-o', str(tmp_path / 'a'), '--runs', '1', '--patch', str(patch)])
    assert patch.read_text(encoding='utf-8') == (tmp_path / 'a' / PATCH).read_text(encoding='utf-8')
    for bad in (['not a change'], [RENAME, '--runs', '0'], ['rename raw.orders.nowhere to x']):
        assert main([*base, *bad, '-o', str(tmp_path / 'b')]) == 2
        assert 'Traceback' not in capsys.readouterr().err


def test_the_command_prints_json(shop: Project, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from konstruct.interfaces.cli import main

    capsys.readouterr()
    main(['-C', str(shop.root), 'heal', RECODE, '--runs', '1', '-o', str(tmp_path / 'h'), '--json'])
    document = json.loads(capsys.readouterr().out)
    assert document['format_version'] == FORMAT_VERSION
    assert document['totals']['healed'] >= 1 and document['diff'] and not document['proved']


# A name is written into SQL, so it is plain


def small_project(tmp_path: Path, files: dict[str, str], listed: str | None = None) -> Project:
    """A project of ``files``; ``listed`` is DDL for the warehouse that lists its source tables."""
    root = tmp_path / 'proj'
    for relative, text in files.items():
        (root / relative).parent.mkdir(parents=True, exist_ok=True)
        (root / relative).write_text(text, encoding='utf-8')
    if listed is not None:
        warehouse(root, listed)
    project = Project(root)
    project.build(run_dbt=False, warehouses=listed is not None)
    return project


ORDERS = (
    'CREATE SCHEMA IF NOT EXISTS raw;\n'
    'CREATE TABLE raw.orders (order_id BIGINT NOT NULL, amount DECIMAL(12,2), status VARCHAR);\n'
    'CREATE TABLE raw.customers (customer_id BIGINT NOT NULL, segment VARCHAR);\n'
)


@pytest.mark.parametrize(
    'name',
    [
        "COLUMNS('^COLU') AS amount FROM raw.orders; DROP TABLE raw.customers; --",
        'a;b',
        'tot al',
        '{{ log(1) }}',
    ],
)
def test_a_new_name_that_is_not_plain_is_refused_before_anything_is_written(
    tmp_path: Path, name: str
) -> None:
    project = small_project(
        tmp_path,
        {
            'sql/raw_schema.sql': ORDERS,
            'sql/models/x.sql': 'CREATE TABLE analytics.x AS SELECT amount FROM raw.orders;\n',
        },
    )
    out = tmp_path / 'heal'
    with pytest.raises(QueryError, match='not a plain name'):
        project.heal(f'rename raw.orders.amount to "{name}"', runs=1, out=out)
    assert not out.exists() or not list(out.iterdir())


def test_a_name_in_quotes_with_capitals_keeps_them_in_the_patch(tmp_path: Path) -> None:
    project = small_project(
        tmp_path,
        {
            'sql/raw_schema.sql': ORDERS,
            'sql/models/x.sql': 'CREATE TABLE analytics.x AS SELECT o.amount FROM raw.orders AS o;\n',
        },
    )
    result = project.heal('rename raw.orders.amount to "Total"', runs=1, out=tmp_path / 'heal')
    assert result.proved and '+CREATE TABLE analytics.x AS SELECT o."Total" AS amount FROM' in result.diff


def test_a_patch_keeps_the_number_of_statements_of_each_file(shop: Project, tmp_path: Path) -> None:
    result = shop.heal(MOVE, runs=1, out=tmp_path / 'heal')
    for entry in result.files:
        before = (shop.root / entry['path']).read_text(encoding='utf-8')
        assert healing._statement_count(before) >= 1
    scratch = tmp_path / 'apply'
    for entry in result.files:
        (scratch / entry['path']).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(shop.root / entry['path'], scratch / entry['path'])
    subprocess.run(['git', 'apply', '--unsafe-paths', str(Path(result.out) / PATCH)], cwd=scratch, check=True)
    for entry in result.files:
        old = (shop.root / entry['path']).read_text(encoding='utf-8')
        new = (scratch / entry['path']).read_text(encoding='utf-8')
        assert healing._statement_count(new) == healing._statement_count(old)


# A star is written out only from columns the project declares


def test_a_star_over_columns_the_project_does_not_declare_is_refused(tmp_path: Path) -> None:
    project = small_project(
        tmp_path,
        {
            'sql/models/a.sql': 'CREATE TABLE analytics.a AS SELECT order_id, amount FROM raw.orders;\n',
            'sql/models/copy.sql': 'CREATE TABLE analytics.orders_copy AS SELECT * FROM raw.orders;\n',
        },
    )
    result = project.heal(RENAME, runs=1, out=tmp_path / 'heal')
    assert status(result) == {'analytics.a': 'healed', 'analytics.orders_copy': 'refused'}
    (copy,) = [r for r in result.relations if short(r.relation) == 'analytics.orders_copy']
    assert copy.reason is not None and 'full list of columns' in copy.reason
    assert 'orders_copy' not in result.diff and not result.proved


def test_a_star_is_written_from_the_columns_the_warehouse_lists_in_their_order(tmp_path: Path) -> None:
    ddl = (
        'CREATE SCHEMA IF NOT EXISTS raw;\n'
        'CREATE TABLE raw.orders (order_id BIGINT NOT NULL, amount DECIMAL(12,2), notes VARCHAR, region VARCHAR);\n'
    )
    project = small_project(
        tmp_path,
        {
            'sql/models/a.sql': 'CREATE TABLE analytics.a AS SELECT order_id, amount FROM raw.orders;\n',
            'sql/models/copy.sql': 'CREATE TABLE analytics.orders_copy AS SELECT * FROM raw.orders;\n',
        },
        listed=ddl,
    )
    result = project.heal(RENAME, runs=2, out=tmp_path / 'heal')
    assert result.proved
    assert 'AS SELECT "order_id", total AS "amount", "notes", "region" FROM raw.orders;' in result.diff
    # On real data of those four columns, the old SQL and the patched SQL give the same table.
    con = duckdb.connect()
    con.execute('CREATE SCHEMA raw; CREATE SCHEMA analytics')
    con.execute(ddl.replace('CREATE SCHEMA IF NOT EXISTS raw;', ''))
    con.execute("INSERT INTO raw.orders VALUES (1, 10.00, 'gift', 'eu'), (2, 5.50, NULL, 'us')")
    old = con.execute('SELECT * FROM raw.orders').fetchall()
    con.execute('ALTER TABLE raw.orders RENAME COLUMN amount TO total')
    patched = next(
        line[1:].split(' AS ', 1)[1]
        for line in result.diff.splitlines()
        if 'orders_copy' in line and line.startswith('+')
    )
    new = con.execute(patched.rstrip(';')).fetchall()
    assert [d[0] for d in con.execute(patched.rstrip(';')).description] == [
        'order_id',
        'amount',
        'notes',
        'region',
    ]
    assert new == old


STAR_MODELS = {
    'sql/models/a.sql': 'CREATE TABLE analytics.a AS SELECT order_id, amount FROM raw.orders;\n',
    'sql/models/copy.sql': 'CREATE TABLE analytics.orders_copy AS SELECT * FROM raw.orders;\n',
}
DDL_V1 = 'CREATE TABLE raw.orders (order_id BIGINT, amount DECIMAL(12,2));\n'


@pytest.mark.parametrize(
    'files',
    [
        pytest.param({'sql/schema.sql': DDL_V1}, id='a single clean CREATE TABLE'),
        pytest.param(
            {
                'migrations/001.sql': DDL_V1,
                'migrations/002.sql': 'ALTER TABLE raw.orders ADD COLUMN notes VARCHAR;\n',
            },
            id='a later ALTER TABLE adds a column',
        ),
        pytest.param(
            {'fixtures/orders.sql': 'CREATE TABLE orders (order_id BIGINT);\n'}, id='an unqualified one'
        ),
        pytest.param({'app/models.py': "ORDERS = 'raw.orders'\n"}, id='no SQL definition at all'),
    ],
)
def test_a_table_definition_in_the_projects_files_is_not_evidence_for_a_star(
    tmp_path: Path, files: dict[str, str]
) -> None:
    project = small_project(tmp_path, {**STAR_MODELS, **files})
    result = project.heal(RENAME, runs=1, out=tmp_path / 'heal')
    assert status(result).get('analytics.orders_copy') == 'refused', status(result)
    (copy,) = [r for r in result.unhealed if short(r.relation) == 'analytics.orders_copy']
    assert 'connect the warehouse or give a dbt catalog' in (copy.reason or '')
    assert 'orders_copy' not in result.diff and not result.proved


def test_a_relation_is_listed_only_when_the_build_recorded_a_listing(jaffle: Project) -> None:
    from types import SimpleNamespace

    named = [
        {'name': 'a', 'type': None, 'source': 'header'},
        {'name': 'b', 'type': 'INT', 'source': 'catalog'},
    ]
    for attrs, expected in [
        ({'listing': named}, ['a', 'b']),
        # Neither a mark on the relation nor the graph's columns are a listing of them.
        ({'in_warehouse': True}, None),
        ({}, None),
        ({'listing': []}, None),
        ({'columns_guessed': False}, None),
    ]:
        node = SimpleNamespace(id='n', relation='raw.orders', attrs=attrs)
        found = healing._written_columns(node, 'duckdb')  # type: ignore[arg-type]
        assert (found[0] if found else None) == expected, attrs
    # The build records what the seed's header says, with no type.
    seed = next(n for n in jaffle.graph.relations() if n.kind == 'seed' and n.name == 'raw_payments')
    assert {e['source'] for e in seed.attrs['listing']} == {'header'}
    assert all(e['type'] is None for e in seed.attrs['listing'])


def test_reading_the_projects_sql_stops_at_the_clock_and_says_what_it_did_not_read(tmp_path: Path) -> None:
    import time

    root = tmp_path / 'p'
    root.mkdir()
    (root / 'a.sql').write_text(DDL_V1, encoding='utf-8')
    (root / 'b.sql').write_text('SELECT amount FROM raw.orders;\n', encoding='utf-8')
    cut = healing._SqlFiles(root, time.monotonic() - 1)
    assert not cut.complete and cut.files == []
    whole = healing._SqlFiles(root, time.monotonic() + 60)
    assert whole.complete and [name for name, _ in whole.files] == ['a.sql', 'b.sql']
    # With the heal's clock out, the search for readers says it did not finish: the files it did
    # not read may read the column.
    clock = healing._HealClock(0.001)
    time.sleep(0.01)
    found = healing._unlisted(None, root, [], set(), clock)  # type: ignore[arg-type]
    assert [(r.status, r.relation) for r in found] == [('unproved', '(the files of the project)')]
    with pytest.raises(QueryError, match=r'the heal ran longer than 0\.001 s while testing'):
        clock.left('testing')


def test_a_sql_file_in_another_encoding_is_still_searched_for_a_reader(tmp_path: Path) -> None:
    import time

    root = tmp_path / 'p'
    root.mkdir()
    (root / 'latin.sql').write_bytes('-- caf\xe9\nSELECT amount FROM raw.orders;\n'.encode('latin-1'))
    found = healing._SqlFiles(root, time.monotonic() + 60)
    assert found.complete and [name for name, _ in found.files] == ['latin.sql']
    assert 'amount' in found.files[0][1]


def test_a_file_over_the_size_the_scan_takes_is_not_a_silent_skip(tmp_path: Path) -> None:
    root = tmp_path / 'p'
    root.mkdir()
    (root / 'big.sql').write_text('SELECT 1;\n' * (healing.MAX_FILE // 9 + 10), encoding='utf-8')
    import time

    assert not healing._SqlFiles(root, time.monotonic() + 60).complete


def test_the_comparison_checks_the_names_and_the_order_of_columns() -> None:
    class Side:
        def __init__(self, columns: dict[str, str]) -> None:
            self._columns = columns
            self.errors: dict[str, str] = {}

        def columns(self, key: str) -> dict[str, str]:
            return self._columns

        def digest(self, key: str, modes: Any) -> tuple[int, int, dict[str, int]]:
            return 3, 7, dict.fromkeys(modes, 1)

    same = {'a': 'INTEGER', 'b': 'INTEGER'}
    for new, expected in (
        ({'b': 'INTEGER', 'a': 'INTEGER'}, 'the order of its columns'),
        ({'a': 'INTEGER'}, 'b (missing)'),
        ({**same, 'c': 'INTEGER'}, 'c (new)'),
    ):
        result = healing._Result()
        healing._compare(Side(same), Side(new), 'r', result)  # type: ignore[arg-type]
        assert expected in result.differing and not result.identical
    result = healing._Result()
    healing._compare(Side(same), Side(dict(same)), 'r', result)  # type: ignore[arg-type]
    assert result.identical


# A division does not truncate where the dialect's does


def test_a_replacement_is_written_to_give_the_quotient_in_the_type_of_the_column_it_replaces(
    tmp_path: Path,
) -> None:
    def heal_in(dialect: str) -> Heal:
        project = small_project(
            tmp_path / dialect,
            {
                'konstruct.toml': f'dialect = "{dialect}"\n',
                'sql/models/m.sql': (
                    'CREATE TABLE analytics.m AS SELECT order_id, amount, amount * 2 AS twice FROM raw.orders;\n'
                ),
            },
            listed=ORDERS,
        )
        return project.heal(DERIVE, runs=1, out=tmp_path / dialect / 'heal')

    wide = 'CAST(amount_cents AS DECIMAL(38, 8)) / 100'
    for dialect in ('postgres', 'trino', 'snowflake', 'duckdb'):
        found = heal_in(dialect)
        # The quotient is written through the type the column had, in every dialect, so that its scale
        # is the one the old column showed and not what the dialect's `/` gives.
        assert found.proved, dialect
        assert f'CAST({wide} AS DECIMAL(12, 2)) AS amount' in found.diff, dialect
        assert f'CAST({wide} AS DECIMAL(12, 2)) * 2 AS twice' in found.diff, dialect
        assert any('AS BIGINT) AS "amount_cents"' in sql for sql in found.twin['after'])


def test_a_moved_column_read_in_an_earlier_join_condition_is_refused(tmp_path: Path) -> None:
    project = small_project(
        tmp_path,
        {
            'sql/raw_schema.sql': (
                'CREATE SCHEMA IF NOT EXISTS raw;\n'
                'CREATE TABLE raw.orders (order_id BIGINT, customer_id BIGINT, email VARCHAR);\n'
                'CREATE TABLE raw.customers (customer_id BIGINT, name VARCHAR);\n'
            ),
            'sql/models/m.sql': (
                'CREATE TABLE analytics.m AS SELECT o.order_id, c.name FROM raw.customers c '
                'JOIN raw.orders o ON o.customer_id = c.customer_id AND o.email IS NOT NULL;\n'
            ),
            'sql/models/k.sql': 'CREATE TABLE analytics.k AS SELECT customer_id FROM raw.customers;\n',
        },
    )
    result = project.heal(
        'move raw.orders.email to raw.customers.email via customer_id', runs=1, out=tmp_path / 'heal'
    )
    (m,) = [r for r in result.unhealed if short(r.relation) == 'analytics.m']
    assert m.status == 'refused' and m.reason is not None and 'join condition' in m.reason, m.reason
    assert 'analytics.m' not in result.diff and not result.proved


@pytest.mark.parametrize(
    'dialect', ['teradata', 'dremio', 'drill', 'dune', 'cockroachdb', 'made_up', 'postgres']
)
def test_a_dialect_whose_division_truncates_or_is_not_known_is_taken_to_truncate(dialect: str) -> None:
    assert healing._truncating(dialect)


@pytest.mark.parametrize('dialect', ['duckdb', 'snowflake', 'mysql', 'bigquery', 'spark'])
def test_a_dialect_whose_division_is_a_fraction_is_not_taken_to_truncate(dialect: str) -> None:
    assert not healing._truncating(dialect)


def division(dialect: str, kind: str | None, expr: str = 'amount_cents / 100') -> tuple[Any, str | None]:
    statement = {'kind': 'replace', 'expr': expr, 'subject': 'raw.orders.amount'}
    return healing._division_cast(dialect, statement, kind)


def test_a_quotient_is_written_through_the_type_the_dialect_spells_it() -> None:
    assert division('mysql', 'BIGINT')[0] == {'wide': 'DECIMAL(38, 6)', 'back': 'SIGNED'}
    assert division('postgres', 'INTEGER')[0] == {'wide': None, 'back': 'INT'}
    assert division('postgres', 'numeric(12,2)')[0] == {'wide': 'DECIMAL(38, 8)', 'back': 'DECIMAL(12, 2)'}
    assert division('postgres', 'double precision')[0] == {'wide': 'DOUBLE PRECISION', 'back': None}
    assert division('snowflake', 'NUMBER(12,4)')[0] == {'wide': 'DECIMAL(38, 10)', 'back': 'DECIMAL(12, 4)'}


def test_a_quotient_that_a_cast_cannot_hold_or_a_dialect_would_round_is_refused_with_why() -> None:
    cast, why = division('postgres', 'NUMERIC(40,2)')
    assert cast is None and why is not None and '38' in why and 'declare' not in why
    cast, why = division('duckdb', 'DECIMAL(18,2)')
    assert cast is None and why is not None and '15 digits' in why
    assert division('duckdb', 'DECIMAL(15,2)')[0] is not None
    assert division('postgres', 'DECIMAL(18,2)')[0] is not None
    cast, why = division('postgres', 'DECIMAL(30,2)')
    assert cast is None and why is not None and '32' in why
    assert division('postgres', 'DECIMAL(29,2)')[0] is not None
    cast, why = division('postgres', None)
    assert cast is None and why is not None and 'connect the warehouse or give a dbt catalog' in why
    assert division('snowflake', None) == (None, None)


def test_a_type_only_a_warehouse_or_a_catalog_reports_is_the_type_the_column_has() -> None:
    from types import SimpleNamespace

    def listed(listing: list[dict[str, Any]] | None, name: str = 'amount') -> str:
        return healing._listed_type(
            SimpleNamespace(attrs={} if listing is None else {'listing': listing}),  # type: ignore[arg-type]
            SimpleNamespace(name=name, attrs={}, data_type='DECIMAL(12,2)'),  # type: ignore[arg-type]
        )

    assert listed(None) == ''
    assert listed([{'name': 'amount', 'type': 'DECIMAL(10,2)', 'source': 'warehouse'}]) == 'DECIMAL(10,2)'
    assert listed([{'name': 'AMOUNT', 'type': 'NUMBER(9,2)', 'source': 'catalog'}]) == 'NUMBER(9,2)'
    assert listed([{'name': 'amount', 'type': None, 'source': 'header'}]) == ''
    assert listed([{'name': 'amount', 'type': 'INT', 'source': 'header'}]) == ''
    assert listed([{'name': 'other', 'type': 'INT', 'source': 'warehouse'}]) == ''


def test_the_changed_column_is_drawn_with_the_type_the_warehouse_gives_it(tmp_path: Path) -> None:
    from konstruct.analysis.twin_plan import plan_schema

    expected = {
        'INTEGER': ('int', None),
        'DOUBLE': ('float', None),
        'DECIMAL(12,4)': ('decimal', 4),
        'DECIMAL(10,0)': ('decimal', 0),
    }
    for at, (kind, (drawn, scale)) in enumerate(expected.items()):
        project = small_project(
            tmp_path / str(at),
            {'sql/models/m.sql': 'CREATE TABLE analytics.m AS SELECT order_id, amount FROM raw.orders;\n'},
            listed=f'CREATE SCHEMA IF NOT EXISTS raw; CREATE TABLE raw.orders (order_id BIGINT, amount {kind});',
        )
        schema = plan_schema(
            project.graph,
            project.root,
            project.ontology(),
            sensitive=(),
            queries=[],
            dialect='duckdb',
            rows=50,
        )
        column = schema.tables[0].column('amount')
        assert column is not None
        assert (column.spec['type'], column.spec.get('scale')) == (drawn, scale), kind


def test_the_files_the_heal_reads_are_read_and_parsed_once_whatever_the_statements(tmp_path: Path) -> None:
    from konstruct.analysis import verify

    statements = ''.join(
        f'CREATE TABLE analytics.t{i} AS SELECT order_id, amount FROM raw.orders;\n' for i in range(30)
    )
    project = small_project(tmp_path, {'sql/models/many.sql': statements})
    reads: list[str] = []
    original = verify.query_for

    def counting(
        text: str, relation: str, graph: Any, resolved: Any = None, cache: Any = None, dialect: str = 'duckdb'
    ) -> Any:
        reads.append(relation)
        return original(text, relation, graph, resolved, cache, dialect)

    ticks: list[int] = []
    from unittest import mock

    with mock.patch.object(verify, 'query_for', counting):
        found = verify.candidates(project.graph, project.root, tick=lambda: ticks.append(1))
    assert len({c.node.relation for c in found}) == 30 and len(reads) == 30
    assert ticks, 'the walk asks the clock before each relation'
    # The parse is kept by text: asked once for 30 relations of one file, it is read once.
    import sqlglot

    calls: list[str] = []
    real = sqlglot.parse

    def spying(sql: str, *args: Any, **kwargs: Any) -> Any:
        calls.append(sql)
        return real(sql, *args, **kwargs)

    with mock.patch.object(sqlglot, 'parse', spying):
        verify.candidates(project.graph, project.root)
    assert len(calls) == 1, len(calls)


def test_the_walk_that_finds_the_projects_queries_stops_when_the_clock_does(tmp_path: Path) -> None:
    project = small_project(
        tmp_path,
        {'sql/models/a.sql': 'CREATE TABLE analytics.a AS SELECT order_id, amount FROM raw.orders;\n'},
    )

    def stop() -> None:
        raise QueryError('the heal ran longer than 1 s while reading the project, and was stopped')

    with pytest.raises(QueryError, match='the heal ran longer'):
        from konstruct.analysis import twin

        twin.queries_of(project.graph, project.root, compiled=False, tick=stop)


def test_a_replacement_whose_old_values_are_not_whole_in_the_new_unit_is_refused(tmp_path: Path) -> None:
    project = small_project(
        tmp_path,
        {
            'sql/raw_schema.sql': ORDERS,
            'sql/models/m.sql': 'CREATE TABLE analytics.m AS SELECT order_id, amount FROM raw.orders;\n',
        },
    )
    result = project.heal('raw.orders.amount = amount_tenths / 10', runs=1, out=tmp_path / 'heal')
    assert 'whole numbers' in str(result.statements[0]['refused'])
    assert not result.proved and not result.diff


# What the lineage missed, and what cannot be built, is not proved


def test_a_relation_that_cannot_be_built_over_the_twin_is_not_proved_unmoved(tmp_path: Path) -> None:
    project = small_project(
        tmp_path,
        {
            'sql/raw_schema.sql': ORDERS,
            'sql/models/plain.sql': 'CREATE TABLE analytics.plain AS SELECT o.amount FROM raw.orders o;\n',
            'sql/models/read_file.sql': (
                'CREATE TABLE analytics.read_file AS SELECT o.amount, '
                "(SELECT content FROM read_text('/etc/hostname')) AS h FROM raw.orders o;\n"
            ),
        },
    )
    result = project.heal(RENAME, runs=1, out=tmp_path / 'heal')
    assert status(result)['analytics.plain'] == 'healed'
    assert status(result)['analytics.read_file'] == 'unproved'
    (blocked,) = [r for r in result.relations if short(r.relation) == 'analytics.read_file']
    assert blocked.reason is not None and 'cannot be built over the twin' in blocked.reason
    assert not result.proved and 'read_file' not in result.diff


def test_a_file_that_reads_the_column_and_the_lineage_missed_is_reported_missed(tmp_path: Path) -> None:
    project = small_project(
        tmp_path,
        {
            'sql/raw_schema.sql': ORDERS,
            'sql/models/plain.sql': 'CREATE TABLE analytics.plain AS SELECT o.amount FROM raw.orders o;\n',
            'sql/models/glob.sql': (
                'CREATE TABLE analytics.globbed AS SELECT o.amount, '
                "(SELECT count(*) FROM glob('/etc/*')) AS h FROM raw.orders o;\n"
            ),
        },
    )
    result = project.heal(RENAME, runs=1, out=tmp_path / 'heal')
    missed = [r for r in result.relations if r.status == 'missed']
    assert [r.path for r in missed] == ['sql/models/glob.sql'] or any(
        r.path == 'sql/models/glob.sql' for r in result.unhealed
    )
    assert not result.proved and 'glob' not in result.diff


def test_an_unproved_reader_makes_the_command_exit_1(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from konstruct.interfaces.cli import main

    project = small_project(
        tmp_path,
        {
            'sql/raw_schema.sql': ORDERS,
            'sql/models/plain.sql': 'CREATE TABLE analytics.plain AS SELECT o.amount FROM raw.orders o;\n',
            'sql/models/read_file.sql': (
                'CREATE TABLE analytics.read_file AS SELECT o.amount, '
                "(SELECT content FROM read_text('/etc/hostname')) AS h FROM raw.orders o;\n"
            ),
        },
    )
    code = main(['-C', str(project.root), 'heal', RENAME, '--runs', '1', '-o', str(tmp_path / 'h')])
    assert code == 1
    assert 'read_file' in capsys.readouterr().out


def test_a_table_function_over_a_path_is_a_refusal_not_a_traceback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from konstruct.interfaces.cli import main

    project = small_project(
        tmp_path,
        {
            'sql/raw_schema.sql': ORDERS,
            'sql/models/a.sql': 'CREATE TABLE analytics.a AS SELECT o.amount FROM raw.orders o;\n',
            'sql/models/b.sql': "CREATE TABLE analytics.b AS SELECT count(*) AS n FROM read_csv('data/x.csv');\n",
        },
    )
    # What reads no column of the changed table does not stop the heal for what does.
    result = project.heal(RENAME, runs=1, out=tmp_path / 'h1')
    assert status(result)['analytics.a'] == 'healed'
    code = main(['-C', str(project.root), 'heal', RENAME, '--runs', '1', '-o', str(tmp_path / 'h2')])
    captured = capsys.readouterr()
    assert code in (0, 1) and 'Traceback' not in captured.err


# What the twin is made to satisfy is stated, and a recode to a value the project names is refused


def test_the_receipt_states_what_each_statement_assumes(shop: Project, tmp_path: Path) -> None:
    result = shop.heal(f'{MOVE}; {RECODE}', runs=1, out=tmp_path / 'heal')
    receipt = json.loads((Path(result.out) / RECEIPT).read_text(encoding='utf-8'))
    texts = [a['text'] for a in receipt['assumptions']]
    assert any('is unique in raw.customers' in t for t in texts)
    assert any("no row of raw.orders holds 'done'" in t for t in texts)
    assert all(a['basis'] and 'statement' in a and a['subject'] for a in receipt['assumptions'])


def test_a_recode_to_a_value_the_project_names_is_refused_alone_and_the_rest_is_healed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from konstruct.interfaces.cli import main

    files = {
        'sql/raw_schema.sql': ORDERS,
        'sql/models/done_orders.sql': (
            "CREATE TABLE analytics.done_orders AS SELECT order_id FROM raw.orders WHERE status = 'done';\n"
        ),
        'sql/models/totals.sql': 'CREATE TABLE analytics.totals AS SELECT sum(amount) AS s FROM raw.orders;\n',
    }
    project = small_project(tmp_path, files)
    result = project.heal(f'{RENAME}; {RECODE}', runs=1, out=tmp_path / 'heal')
    assert result.statements[1]['refused'] and 'already names' in result.statements[1]['refused']
    assert status(result)['analytics.totals'] == 'healed'
    assert status(result)['analytics.done_orders'] == 'refused'
    assert not result.proved
    code = main(['-C', str(project.root), 'heal', RECODE, '--runs', '1', '-o', str(tmp_path / 'h2')])
    assert code == 2


def test_a_statement_that_touches_no_row_of_the_twin_clears_nothing(tmp_path: Path) -> None:
    project = small_project(
        tmp_path,
        {
            'sql/raw_schema.sql': ORDERS,
            'sql/models/totals.sql': (
                "CREATE TABLE analytics.totals AS SELECT sum(amount) AS s FROM raw.orders WHERE status = 'late';\n"
            ),
        },
    )
    result = project.heal("recode raw.orders.status 'late' -> 'overdue'", runs=1, rows=1, out=tmp_path / 'h')
    for relation in result.relations:
        assert relation.status in ('healed', 'unproved')
        if relation.status == 'unproved':
            assert relation.reason is not None and 'touches' in relation.reason
    assert all(count > 0 for count in result.twin['coverage'].values()) or not result.healed


# The digest does not run values together


def test_the_digest_tells_values_that_run_together_and_nulls_from_text() -> None:
    from konstruct.analysis.simulate import _Clock

    side = healing._Side.__new__(healing._Side)
    side.con = duckdb.connect()
    side.clock = _Clock(60)
    side.tables = {'r': 'r'}
    side.con.execute('CREATE TABLE r(a VARCHAR, b VARCHAR)')

    def digest(rows: list[tuple[str | None, str | None]]) -> int:
        side.con.execute('DELETE FROM r')
        side.con.executemany('INSERT INTO r VALUES (?, ?)', rows)
        return side.digest('r', {'a': 'exact', 'b': 'exact'})[1]

    sep = chr(31)
    assert digest([('p' + sep + 'q', 'r')]) != digest([('p', 'q' + sep + 'r')])
    assert digest([(None, 'r')]) != digest([('\u2205', 'r')])
    assert digest([('x', 'y'), ('z', 'w')]) == digest([('z', 'w'), ('x', 'y')])


def test_a_type_that_is_the_same_in_both_shapes_is_compared_exactly() -> None:
    assert healing._mode('DECIMAL(12,2)', 'DECIMAL(12,2)') == 'exact'
    assert healing._mode('BIGINT', 'INTEGER') == 'exact'
    assert healing._mode('DECIMAL(12,2)', 'DOUBLE') == 'number'
    assert healing._mode('DOUBLE', 'DOUBLE') == 'number'
    assert healing._mode('VARCHAR', 'VARCHAR') == 'exact'
    con = duckdb.connect()
    exact = healing._canonical('x', 'exact')
    one = con.execute(f'SELECT {exact} FROM (SELECT CAST(12345678901.23 AS DECIMAL(38,3)) AS x)').fetchone()
    two = con.execute(f'SELECT {exact} FROM (SELECT CAST(12345678901.24 AS DECIMAL(38,3)) AS x)').fetchone()
    assert one != two


def test_a_reason_is_never_empty() -> None:
    assert 'cannot be built' in healing._Result(old_failed='boom').why()
    assert healing._Result(measured=1, shown=1).why().strip().endswith('every twin')
    assert 'no row' in healing._Result(measured=1).why()


# The options


@pytest.mark.parametrize('seed', [-1, 2**64 - 2, 2**64 + 5])
def test_a_seed_outside_what_the_core_takes_is_refused(shop: Project, tmp_path: Path, seed: int) -> None:
    with pytest.raises(QueryError, match='--seed'):
        shop.heal(RENAME, runs=2, seed=seed, out=tmp_path / 'heal')


def test_the_patch_file_replaces_a_stale_one_is_private_and_never_follows_a_link(
    shop: Project, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from konstruct.interfaces.cli import main

    base = ['-C', str(shop.root), 'heal', RENAME, '--runs', '1']
    patch = tmp_path / 'mine.patch'
    patch.write_text('stale', encoding='utf-8')
    main([*base, '-o', str(tmp_path / 'a'), '--patch', str(patch)])
    assert patch.read_text(encoding='utf-8').startswith('--- a/')
    assert patch.stat().st_mode & 0o777 == 0o600
    # Through a link: the link is replaced and its target is left as it was.
    victim = tmp_path / 'victim.txt'
    victim.write_text('keep me', encoding='utf-8')
    link = tmp_path / 'link.patch'
    link.symlink_to(victim)
    main([*base, '-o', str(tmp_path / 'b'), '--patch', str(link)])
    assert victim.read_text(encoding='utf-8') == 'keep me'
    assert not link.is_symlink() and link.read_text(encoding='utf-8').startswith('--- a/')
    # Inside the project, or in a directory that is not there: refused, with no traceback.
    capsys.readouterr()
    for bad in (shop.root / 'x.patch', tmp_path / 'nowhere' / 'x.patch'):
        assert main([*base, '-o', str(tmp_path / 'c'), '--patch', str(bad)]) == 2
        assert 'Traceback' not in capsys.readouterr().err
    assert not (shop.root / 'x.patch').exists()


def test_a_patch_file_from_an_earlier_heal_is_removed_when_nothing_is_proved(
    tmp_path: Path,
) -> None:
    from konstruct.interfaces.cli import main

    project = small_project(
        tmp_path,
        {
            'sql/raw_schema.sql': ORDERS,
            'sql/models/d.sql': 'CREATE TABLE analytics.d AS SELECT o.amount, o.* EXCLUDE (order_id) FROM raw.orders AS o;\n',
        },
    )
    patch = tmp_path / 'out' / 'x.patch'
    patch.parent.mkdir()
    patch.write_text('stale', encoding='utf-8')
    assert (
        main(
            [
                '-C',
                str(project.root),
                'heal',
                RENAME,
                '--runs',
                '1',
                '-o',
                str(tmp_path / 'h'),
                '--patch',
                str(patch),
            ]
        )
        == 1
    )
    assert not patch.exists()


# The listing: what the star and the twin are drawn from


LISTED = (
    'CREATE SCHEMA IF NOT EXISTS raw;\n'
    'CREATE TABLE raw.orders (order_id BIGINT, amount DECIMAL(12,2), status VARCHAR);\n'
)


def node_of(project: Project, relation: str) -> Any:
    return next(n for n in project.graph.relations() if short(n.relation or '') == relation)


def test_the_listing_is_the_warehouses_columns_and_not_the_graphs(tmp_path: Path) -> None:
    project = small_project(
        tmp_path,
        {
            'sql/models/extra.sql': 'CREATE TABLE analytics.extra AS SELECT order_id, legacy FROM raw.orders;\n',
            'sql/models/copy.sql': 'CREATE TABLE analytics.orders_copy AS SELECT * FROM raw.orders;\n',
        },
        listed=LISTED,
    )
    node = node_of(project, 'raw.orders')
    assert [e['name'] for e in node.attrs['listing']] == ['order_id', 'amount', 'status']
    assert {e['source'] for e in node.attrs['listing']} == {'warehouse'}
    assert node.attrs['listing'][1]['type'] == 'DECIMAL(12,2)'
    assert 'legacy' in {c.name for c in project.graph.columns_of(node.id)}
    result = project.heal(RENAME, runs=1, out=tmp_path / 'heal')
    assert 'legacy' not in result.diff
    assert 'SELECT "order_id", total AS "amount", "status" FROM raw.orders' in result.diff


def test_a_struct_field_is_not_a_column_of_the_listing(tmp_path: Path) -> None:
    project = small_project(
        tmp_path,
        {'sql/models/m.sql': 'CREATE TABLE analytics.m AS SELECT order_id FROM raw.orders;\n'},
        listed='CREATE SCHEMA raw; CREATE TABLE raw.orders (order_id BIGINT, amount DECIMAL(12,2), '
        'address STRUCT(city VARCHAR, zip VARCHAR));',
    )
    names = [e['name'] for e in node_of(project, 'raw.orders').attrs['listing']]
    assert names == ['order_id', 'amount', 'address']


def test_two_warehouses_that_list_a_relation_differently_leave_no_listing(tmp_path: Path) -> None:
    project = small_project(tmp_path, {'sql/models/m.sql': 'SELECT 1;\n'}, listed=LISTED)
    root = project.root
    (root / 'sub').mkdir()
    other = duckdb.connect(str(root / 'sub' / 'warehouse.duckdb'))
    other.execute(
        'CREATE SCHEMA raw; CREATE TABLE raw.orders (status VARCHAR, order_id BIGINT, amount DECIMAL(12,2));'
    )
    other.close()
    with (root / 'konstruct.toml').open('a', encoding='utf-8') as file:
        file.write('\n[[warehouse]]\ntype = "duckdb"\npath = "sub/warehouse.duckdb"\n')
    project = Project(root)
    project.build(run_dbt=False, warehouses=True)
    nodes = [n for n in project.graph.relations() if (n.relation or '').endswith('raw.orders')]
    assert nodes and all(not n.attrs.get('listing') for n in nodes)


def test_a_seed_header_is_split_at_the_seeds_delimiter(tmp_path: Path) -> None:
    root = copy_example(tmp_path)
    seed = root / 'seeds' / 'raw_payments.csv'
    seed.write_text(seed.read_text(encoding='utf-8').replace(',', ';'), encoding='utf-8')
    (root / 'seeds' / 'schema.yml').write_text(
        'version: 2\nseeds:\n  - name: raw_payments\n    config:\n      delimiter: ";"\n', encoding='utf-8'
    )
    project = Project(root)
    project.build(run_dbt=False, warehouses=False)
    node = next(n for n in project.graph.relations() if n.kind == 'seed' and n.name == 'raw_payments')
    assert [(e['name'], e['type'], e['source']) for e in node.attrs['listing']] == [
        (name, None, 'header') for name in ('id', 'order_id', 'payment_method', 'amount')
    ]


def test_a_column_is_written_in_the_case_and_quoting_the_warehouse_gave_it(tmp_path: Path) -> None:
    project = small_project(
        tmp_path,
        {'sql/models/copy.sql': 'CREATE TABLE analytics.orders_copy AS SELECT * FROM raw.orders;\n'},
        listed='CREATE SCHEMA raw; CREATE TABLE raw.orders (order_id BIGINT, amount DECIMAL(12,2), '
        '"user" VARCHAR, "CustomerName" VARCHAR);',
    )
    result = project.heal(RENAME, runs=1, out=tmp_path / 'heal')
    assert '"user", "CustomerName"' in result.diff
    assert result.relations[0].status == 'healed'


def test_the_names_a_dialect_quotes_are_written_in_its_own_way() -> None:
    from types import SimpleNamespace

    def written(dialect: str, *entries: dict[str, Any]) -> Any:
        node = SimpleNamespace(attrs={'listing': list(entries)})
        found = healing._written_columns(node, dialect)  # type: ignore[arg-type]
        return found[1] if found else None

    warehouse = [{'name': n, 'type': None, 'source': 'warehouse'} for n in ('user', 'CustomerName')]
    assert written('postgres', *warehouse) == ['"user"', '"CustomerName"']
    assert written('mysql', warehouse[0]) == ['`user`']
    assert written('bigquery', {'name': 'A b', 'type': None, 'source': 'warehouse'}) == ['`A b`']


def test_a_seed_header_is_written_as_dbt_loaded_it() -> None:
    from types import SimpleNamespace

    def header(name: str, quoted: bool | None) -> Any:
        return {'name': name, 'type': None, 'source': 'header', 'quoted': quoted}

    def written(dialect: str, *entries: dict[str, Any]) -> Any:
        found = healing._written_columns(SimpleNamespace(attrs={'listing': list(entries)}), dialect)  # type: ignore[arg-type]
        return found[1] if found else None

    # dbt-snowflake loads a seed unquoted unless its quote_columns says otherwise.
    assert written('snowflake', header('id', None)) == ['id']
    assert written('snowflake', header('id', True)) == ['"id"']
    assert written('postgres', header('id', None)) == ['"id"']
    assert written('postgres', header('id', False)) == ['id']
    # A name that cannot be written unquoted gives no list, so a star is refused.
    assert written('snowflake', header('my col', None)) is None


def test_a_relation_with_no_known_column_is_a_placeholder_and_never_stops_the_heal(tmp_path: Path) -> None:
    project = small_project(
        tmp_path,
        {
            'sql/models/n.sql': 'CREATE TABLE analytics.n AS SELECT count(*) AS n FROM raw.events;\n',
            'sql/models/flag.sql': 'CREATE TABLE analytics.flag AS SELECT order_id FROM raw.orders o '
            'WHERE EXISTS (SELECT 1 FROM raw.audit);\n',
            'sql/models/m.sql': 'CREATE TABLE analytics.m AS SELECT order_id, amount FROM raw.orders;\n',
        },
        listed=LISTED,
    )
    result = project.heal(RENAME, runs=1, out=tmp_path / 'heal')
    assert status(result)['analytics.m'] == 'healed'
    assert set(status(result)) == {'analytics.m'}


def test_a_move_through_a_column_the_table_lacks_refuses_its_statement_alone(tmp_path: Path) -> None:
    project = small_project(
        tmp_path,
        {
            'sql/models/m.sql': 'CREATE TABLE analytics.m AS SELECT order_id, amount FROM raw.orders;\n',
            'sql/models/c.sql': 'CREATE TABLE analytics.c AS SELECT customer_id, email FROM raw.customers;\n',
        },
        listed=LISTED + 'CREATE TABLE raw.customers (customer_id BIGINT, email VARCHAR);\n',
    )
    result = project.heal(
        f'{RENAME}; move raw.orders.status to raw.customers.email via nowhere',
        runs=1,
        out=tmp_path / 'heal',
    )
    assert status(result)['analytics.m'] in {'refused', 'healed'}
    assert result.statements[1]['refused'] and not result.statements[0]['refused']


def test_a_file_is_read_once_for_the_statements_it_builds(tmp_path: Path) -> None:
    from unittest import mock

    statements = ''.join(
        f'CREATE TABLE analytics.t{i} AS SELECT order_id, amount FROM raw.orders;\n' for i in range(40)
    )
    project = small_project(tmp_path, {'sql/models/many.sql': statements}, listed=LISTED)
    calls: list[str] = []
    real = healing._statement_queries

    def counting(text: str, resolved: Any, dialect: str) -> Any:
        calls.append(text)
        return real(text, resolved, dialect)

    with mock.patch.object(healing, '_statement_queries', counting):
        result = project.heal(RENAME, runs=1, out=tmp_path / 'heal')
    assert len(calls) == 1
    assert sum(1 for r in result.relations if r.status == 'healed') == 40


def test_a_file_that_is_not_utf8_is_refused_for_that_and_left_as_it_is(tmp_path: Path) -> None:
    project = small_project(
        tmp_path,
        {'sql/models/m.sql': 'CREATE TABLE analytics.m AS SELECT order_id, amount FROM raw.orders;\n'},
        listed=LISTED,
    )
    # Written after the build read it, as an editor in another encoding might.
    (project.root / 'sql' / 'models' / 'm.sql').write_bytes(
        b'-- caf\xe9\nCREATE TABLE analytics.m AS SELECT order_id, amount FROM raw.orders;\n'
    )
    # The analysis directly: Project.heal would say the graph is out of date, which it is.
    result = healing.heal(project.graph, project.root, project.ontology(), RENAME, tmp_path / 'heal', runs=1)
    reasons = {short(r.relation): r.reason for r in result.relations if r.status == 'refused'}
    assert 'not valid UTF-8' in (reasons.get('analytics.m') or '')


def test_the_quotient_of_whole_numbers_is_always_cast_back_and_a_scale_of_nothing_is_whole() -> None:
    assert division('postgres', 'BIGINT')[0] == {'wide': None, 'back': 'BIGINT'}
    assert division('snowflake', 'NUMBER')[0] == {'wide': 'DECIMAL(38, 6)', 'back': 'DECIMAL(38, 0)'}
    assert division('postgres', 'DECIMAL(10,0)')[0] == {'wide': None, 'back': 'DECIMAL(10, 0)'}
    assert division('bigquery', 'NUMERIC')[0] == {'wide': 'BIGNUMERIC', 'back': 'NUMERIC'}
    cast, why = division('bigquery', 'BIGNUMERIC')
    assert why is None and cast is not None and cast['wide'] == 'BIGNUMERIC'
    assert division('clickhouse', 'Decimal(10,2)')[0] == {
        'wide': 'Nullable(Decimal(38, 8))',
        'back': 'Nullable(Decimal(10, 2))',
    }
    assert division('clickhouse', 'Decimal(18,2)')[0] is not None
    assert healing._truncating('druid')
    assert healing._divisor_digits('a / 100 / 1000') == 7
    cast, why = division('postgres', 'DECIMAL(25,2)', 'a / 1000 / 1000')
    assert cast is None and why is not None


def test_a_statement_the_twin_cannot_satisfy_is_refused_and_the_others_go_on(tmp_path: Path) -> None:
    project = small_project(
        tmp_path,
        {
            'sql/models/m.sql': 'CREATE TABLE analytics.m AS SELECT order_id, amount FROM raw.orders;\n',
            'sql/models/s.sql': 'CREATE TABLE analytics.s AS SELECT order_id, status FROM raw.orders;\n',
        },
        listed='CREATE SCHEMA raw; CREATE TABLE raw.orders (order_id BIGINT, amount DOUBLE, status VARCHAR);',
    )
    result = project.heal(
        f'raw.orders.amount = amount_cents / 100; {RECODE.replace("completed", "open")}',
        runs=1,
        out=tmp_path / 'heal',
    )
    refused = [s for s in result.statements if s.get('refused')]
    assert len(refused) == 1 and 'whole numbers' in str(refused[0]['refused'])
    assert status(result)['analytics.m'] == 'refused'


# Round 5: a relation that stops building, a move that cannot be checked, the evidence the star rests on


SHADOW = (
    'CREATE SCHEMA raw; CREATE TABLE raw.orders (order_id BIGINT, customer_id BIGINT, amount DECIMAL(12,2));'
    'CREATE TABLE raw.payments (payment_id BIGINT, order_id BIGINT, paid DECIMAL(12,2));'
)


def test_a_relation_that_stops_building_over_the_new_shape_is_reported_and_not_proved(tmp_path: Path) -> None:
    project = small_project(
        tmp_path,
        {
            'sql/models/a.sql': 'CREATE TABLE analytics.a AS SELECT order_id FROM raw.orders o '
            'WHERE EXISTS (SELECT 1 FROM raw.payments o WHERE o.paid > amount);\n'
        },
        listed=SHADOW,
    )
    result = project.heal('rename raw.orders.amount to paid', runs=1, out=tmp_path / 'heal')
    assert not result.proved
    found = {short(r.relation): r for r in result.relations}
    assert found['analytics.a'].status in {'missed', 'refused'}
    assert found['analytics.a'].status == 'refused' or 'no longer builds' in (
        found['analytics.a'].reason or ''
    )


def test_a_unreported_break_is_missed_when_the_old_side_builds_and_the_new_does_not() -> None:
    result = healing._Result()
    result.new_failed = 'Binder Error'
    assert 'no longer builds over the new shape' in result.why()
    assert not result.identical and result.old_failed is None and result.measured == 0


MOVE_TYPES = (
    'CREATE SCHEMA raw; CREATE TABLE raw.orders (order_id BIGINT, customer_id BIGINT, email VARCHAR);'
    'CREATE TABLE raw.customers (customer_id BIGINT, segment VARCHAR, email VARCHAR);'
)


def test_a_move_whose_join_columns_have_different_types_is_refused_and_never_a_traceback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from konstruct.interfaces.cli import main

    project = small_project(
        tmp_path,
        {
            'sql/models/m.sql': 'CREATE TABLE analytics.m AS SELECT order_id, email FROM raw.orders;\n',
            'sql/models/c.sql': 'CREATE TABLE analytics.c AS SELECT customer_id, segment FROM raw.customers;\n',
        },
        listed=MOVE_TYPES,
    )
    change = 'move raw.orders.email to raw.customers.email via customer_id = segment'
    result = project.heal(change, runs=1, out=tmp_path / 'heal')
    assert 'different types' in str(result.statements[0]['refused']) and not result.proved
    code = main(['-C', str(project.root), 'heal', change, '--runs', '1', '-o', str(tmp_path / 'h2')])
    assert code in (1, 2) and 'Traceback' not in capsys.readouterr().err


def test_the_placeholder_column_of_an_unlisted_table_cannot_be_changed(tmp_path: Path) -> None:
    project = small_project(
        tmp_path,
        {'sql/models/n.sql': 'CREATE TABLE analytics.n AS SELECT count(*) AS n FROM raw.events;\n'},
    )
    with pytest.raises(QueryError):
        project.heal('rename raw.events._unlisted to x', runs=1, out=tmp_path / 'heal')


def test_a_warehouse_that_already_has_the_new_shape_says_so(tmp_path: Path) -> None:
    project = small_project(
        tmp_path,
        {'sql/models/m.sql': 'CREATE TABLE analytics.m AS SELECT order_id, amount FROM raw.orders;\n'},
        listed='CREATE SCHEMA raw; CREATE TABLE raw.orders (order_id BIGINT, total DECIMAL(12,2));',
    )
    with pytest.raises(QueryError, match='already'):
        project.heal(RENAME, runs=1, out=tmp_path / 'heal')


def test_a_heal_refuses_a_graph_built_from_other_files(tmp_path: Path) -> None:
    project = small_project(
        tmp_path,
        {'sql/models/m.sql': 'CREATE TABLE analytics.m AS SELECT order_id, amount FROM raw.orders;\n'},
        listed=LISTED,
    )
    (project.root / 'sql' / 'models' / 'm.sql').write_text(
        'CREATE TABLE analytics.m AS SELECT order_id, amount, status FROM raw.orders;\n', encoding='utf-8'
    )
    with pytest.raises(QueryError, match='out of date'):
        project.heal(RENAME, runs=1, out=tmp_path / 'heal')


def test_names_that_differ_only_in_case_leave_the_table_without_a_listing() -> None:
    from types import SimpleNamespace

    from konstruct.analysis.twin_plan import listing_of

    def entries(*names: str) -> Any:
        return SimpleNamespace(
            attrs={'listing': [{'name': n, 'type': None, 'source': 'warehouse'} for n in names]}
        )

    assert listing_of(entries('Amount', 'amount', 'id')) == []
    assert len(listing_of(entries('Amount', 'id'))) == 2


def test_two_repositories_that_list_a_relation_differently_leave_no_listing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv('KONSTRUCT_TRUST_CONFIG', '1')
    main, other = tmp_path / 'main', tmp_path / 'other'
    for root, extra in ((main, ''), (other, ', region VARCHAR')):
        (root / 'sql').mkdir(parents=True)
        con = duckdb.connect(str(root / 'w.duckdb'))
        con.execute(
            f'CREATE SCHEMA raw; CREATE TABLE raw.orders (order_id BIGINT, amount DECIMAL(12,2){extra})'
        )
        con.close()
        (root / 'konstruct.toml').write_text(
            ('repositories = ["../other"]\n' if root == main else '')
            + '[[warehouse]]\ntype = "duckdb"\npath = "w.duckdb"\n',
            encoding='utf-8',
        )
    (main / 'sql' / 'copy.sql').write_text('CREATE TABLE analytics.c AS SELECT * FROM raw.orders;\n')
    (other / 'sql' / 'ids.sql').write_text('CREATE TABLE marketing.ids AS SELECT order_id FROM raw.orders;\n')
    project = Project(main)
    project.build(run_dbt=False, warehouses=True)
    nodes = [n for n in project.graph.relations() if (n.relation or '').endswith('raw.orders')]
    assert nodes and all(n.attrs.get('listing') == [] for n in nodes)


def test_a_bare_number_from_snowflake_says_no_type() -> None:
    from types import SimpleNamespace

    relation = SimpleNamespace(attrs={'listing': [{'name': 'amount', 'type': 'NUMBER', 'source': 'catalog'}]})
    column = SimpleNamespace(name='amount', attrs={}, data_type='NUMBER')
    assert healing._listed_type(relation, column) == ''  # type: ignore[arg-type]
    relation.attrs['listing'][0]['type'] = 'NUMBER(12,2)'
    assert healing._listed_type(relation, column) == 'NUMBER(12,2)'  # type: ignore[arg-type]


def test_a_snowflake_seed_is_written_unquoted_as_dbt_loads_it(tmp_path: Path) -> None:
    root = copy_example(tmp_path)
    (root / 'profiles.yml').write_text(
        'jaffle_shop:\n  target: dev\n  outputs:\n    dev:\n      type: snowflake\n      account: x\n'
        '      user: x\n      database: analytics\n      schema: main\n      warehouse: w\n      threads: 1\n',
        encoding='utf-8',
    )
    (root / 'models' / 'payments_copy.sql').write_text(
        "select * from {{ ref('raw_payments') }}\n", encoding='utf-8'
    )
    project = Project(root)
    project.build(run_dbt=False, warehouses=False)
    result = project.heal('rename raw_payments.amount to amount_cents', runs=1, out=tmp_path / 'heal')
    assert 'select id, order_id, payment_method, amount_cents AS amount from' in result.diff


def test_a_seed_header_that_disagrees_with_the_catalog_leaves_no_listing(tmp_path: Path) -> None:
    from konstruct.inputs import dbt

    root = copy_example(tmp_path)
    project = Project(root)
    project.build(run_dbt=False, warehouses=False)
    graph = project.graph
    seed = next(n for n in graph.relations() if n.kind == 'seed' and n.name == 'raw_payments')
    header = [e['name'] for e in seed.attrs['listing']]
    seed.attrs['listing'] = [{'name': n, 'type': 'INTEGER', 'source': 'catalog'} for n in header]
    csv = root / 'seeds' / 'raw_payments.csv'
    lines = csv.read_text(encoding='utf-8').splitlines()
    csv.write_text(
        '\n'.join([lines[0] + ',note', *(line + ',x' for line in lines[1:])]) + '\n', encoding='utf-8'
    )
    found = dbt.find_projects(root)[0]
    dbt.headed_seeds(graph, found)
    assert seed.attrs['listing'] == []


# Round 6: a refused statement is a change nothing was proved for, and its readers are searched.


def test_a_refused_statement_is_not_proved_is_reported_and_its_readers_are_named(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from konstruct.interfaces.cli import main

    project = small_project(
        tmp_path,
        {
            'sql/models/m.sql': 'CREATE TABLE analytics.m AS SELECT order_id, email FROM raw.orders;\n',
            'sql/models/c.sql': 'CREATE TABLE analytics.c AS SELECT customer_id, segment FROM raw.customers;\n',
            'sql/reports/emails.sql': 'SELECT email, count(*) FROM raw.orders GROUP BY email;\n',
        },
        listed=MOVE_TYPES,
    )
    change = 'move raw.orders.email to raw.customers.email via customer_id = segment'
    result = project.heal(change, runs=1, out=tmp_path / 'heal')
    assert not result.proved and result.to_dict()['proved'] is False
    assert any('emails.sql' in r.relation and r.status == 'missed' for r in result.relations), status(result)
    code = main(['-C', str(project.root), 'heal', change, '--runs', '1', '-o', str(tmp_path / 'h2')])
    shown = capsys.readouterr().out
    assert code == 2 and 'different types' in shown and 'refused' in shown.lower()


@pytest.mark.parametrize(
    ('dialect', 'name', 'written'),
    [
        ('postgres', 'user', '"user"'),
        ('postgres', 'session_user', '"session_user"'),
        ('bigquery', 'current_date', '`current_date`'),
        ('postgres', 'total', 'total'),
    ],
)
def test_a_new_name_the_dialect_reads_as_a_value_is_written_quoted(
    tmp_path: Path, dialect: str, name: str, written: str
) -> None:
    project = small_project(
        tmp_path,
        {
            'konstruct.toml': f'dialect = "{dialect}"\n',
            'sql/m.sql': 'CREATE TABLE analytics.m AS SELECT order_id, amount FROM raw.orders;\n',
        },
        listed='CREATE SCHEMA raw; CREATE TABLE raw.orders (order_id BIGINT, amount VARCHAR);',
    )
    result = project.heal(f'rename raw.orders.amount to {name}', runs=2, out=tmp_path / 'heal')
    added = [line for line in result.diff.splitlines() if line.startswith('+CREATE')]
    assert added, result.diff
    assert f'{written} AS amount' in added[0], added[0]


def test_an_ordering_with_the_literal_on_the_left_is_not_recoded_as_an_equality(tmp_path: Path) -> None:
    project = small_project(
        tmp_path,
        {
            'sql/late.sql': "CREATE TABLE analytics.late AS SELECT order_id FROM raw.orders WHERE 'completed' <= status;\n"
        },
        listed='CREATE SCHEMA raw; CREATE TABLE raw.orders (order_id BIGINT, status VARCHAR);',
    )
    result = project.heal("recode raw.orders.status 'completed' -> 'done'", runs=3, out=tmp_path / 'heal')
    assert "'done' <=" not in result.diff, result.diff


LOOKER_VIEW = """view: orders {
  sql_table_name: raw.orders ;;
  dimension: order_id { primary_key: yes sql: ${TABLE}.order_id ;; }
  measure: revenue { type: sum sql: ${TABLE}.amount ;; }
}
"""
DBT_SHELL = {
    'dbt_project.yml': "name: shop\nversion: '1.0'\nconfig-version: 2\nprofile: shop\n",
    'konstruct.toml': 'dialect = "duckdb"\n',
}


def test_a_looker_view_that_reads_the_column_is_named_and_the_heal_is_not_proved(tmp_path: Path) -> None:
    project = small_project(
        tmp_path,
        {
            'sql/models/m.sql': 'CREATE TABLE analytics.m AS SELECT order_id FROM raw.orders;\n',
            'looker/orders.view.lkml': LOOKER_VIEW,
        },
        listed='CREATE SCHEMA raw; CREATE TABLE raw.orders (order_id BIGINT, amount DECIMAL(12,2));',
    )
    result = project.heal('rename raw.orders.amount to total', runs=2, out=tmp_path / 'heal')
    found = {r.relation: r for r in result.relations}
    assert found['looker.view.orders'].status == 'missed' and 'by hand' in (
        found['looker.view.orders'].reason or ''
    )
    assert not result.proved


@pytest.mark.parametrize('dialect', ['snowflake', 'databricks'])
def test_a_field_after_a_colon_is_not_renamed_as_a_column(tmp_path: Path, dialect: str) -> None:
    project = small_project(
        tmp_path,
        {
            'konstruct.toml': f'dialect = "{dialect}"\n',
            'sql/m.sql': 'CREATE TABLE analytics.m AS SELECT order_id, amount, payload:amount AS declared FROM raw.orders;\n',
        },
        listed='CREATE SCHEMA raw; CREATE TABLE raw.orders (order_id BIGINT, amount DECIMAL(12,2), payload VARCHAR);',
    )
    result = project.heal('rename raw.orders.amount to total', runs=1, out=tmp_path / 'heal')
    # Healed or not, the path into the JSON is the path it was.
    assert 'payload:total' not in result.diff and (not result.diff or 'payload:amount' in result.diff), (
        result.diff
    )


BRANCH_SHELL = {
    **DBT_SHELL,
    'models/sources.yml': 'version: 2\nsources:\n  - name: raw\n    schema: raw\n    tables:\n      - name: orders\n'
    '        columns:\n          - name: order_id\n          - name: status\n',
}


@pytest.mark.parametrize(
    'tail',
    [
        "{% if is_incremental() %}where status = 'completed'{% endif %}",
        "{% if target.name == 'prod' %}where status = 'completed'{% endif %}",
    ],
)
def test_an_edit_inside_a_jinja_block_the_proof_does_not_render_is_not_proved(
    tmp_path: Path, tail: str
) -> None:
    project = small_project(
        tmp_path,
        {
            **BRANCH_SHELL,
            'models/m.sql': "select order_id from {{ source('raw', 'orders') }}\n" + tail + '\n',
        },
    )
    result = project.heal("recode raw.orders.status 'completed' -> 'done'", runs=2, out=tmp_path / 'heal')
    # Where the lineage sees the branch it is unproved for it; where it does not (is_incremental() is
    # false in the render) the file is named as one the lineage missed. Either way it is not healed.
    (m,) = [r for r in result.relations if r.relation.endswith(('.m', 'm.sql'))]
    assert m.status in ('unproved', 'missed'), (m.status, m.reason)
    assert m.status != 'unproved' or 'Jinja' in (m.reason or '')
    assert result.diff == '' and not result.proved


def test_a_relation_built_by_two_statements_is_refused_not_half_proved(tmp_path: Path) -> None:
    project = small_project(
        tmp_path,
        {
            'sql/done.sql': (
                "CREATE TABLE analytics.done AS SELECT order_id FROM raw.orders WHERE status = 'completed' AND order_id < 100;\n"
                "INSERT INTO analytics.done SELECT order_id FROM raw.orders WHERE status = 'completed' AND order_id >= 100;\n"
            )
        },
        listed='CREATE SCHEMA raw; CREATE TABLE raw.orders (order_id BIGINT, status VARCHAR);',
    )
    result = project.heal("recode raw.orders.status 'completed' -> 'done'", runs=2, out=tmp_path / 'heal')
    (done,) = [r for r in result.relations if short(r.relation) == 'analytics.done']
    assert done.status == 'refused' and '2 statements' in (done.reason or ''), (done.status, done.reason)
    assert result.diff == '' and not result.proved


def test_a_relation_that_is_empty_on_every_twin_is_not_proved(tmp_path: Path) -> None:
    project = small_project(
        tmp_path,
        {
            'sql/late.sql': "CREATE TABLE analytics.late AS SELECT order_id FROM raw.orders WHERE status = 'completed' AND amount > 9999999999;\n"
        },
        listed='CREATE SCHEMA raw; CREATE TABLE raw.orders (order_id BIGINT, status VARCHAR, amount DECIMAL(12,2));',
    )
    result = project.heal("recode raw.orders.status 'completed' -> 'done'", runs=2, out=tmp_path / 'heal')
    (late,) = [r for r in result.relations if short(r.relation) == 'analytics.late']
    assert late.status == 'unproved' and 'no row' in (late.reason or ''), (late.status, late.reason)
    assert result.diff == '' and not result.proved


def test_a_reader_the_twin_cannot_read_is_unproved_and_never_a_traceback(tmp_path: Path) -> None:
    project = small_project(
        tmp_path,
        {
            'konstruct.toml': 'dialect = "bigquery"\n',
            'sql/m.sql': 'CREATE TABLE analytics.m AS SELECT order_id, amount, `payload` FROM raw.orders;\n',
        },
        listed='CREATE SCHEMA raw; CREATE TABLE raw.orders (order_id BIGINT, amount DECIMAL(12,2), payload VARCHAR);',
    )
    result = project.heal('rename raw.orders.amount to total', runs=1, out=tmp_path / 'heal')
    # Read in the project's dialect, its backticks are read: it is proved or reported, never raised.
    assert [r.status for r in result.relations] == ['healed'] and result.proved
    assert '`payload`' in result.diff


SOURCE_NAMES = {
    **DBT_SHELL,
    'models/sources.yml': 'version: 2\nsources:\n  - name: shop_raw\n    schema: raw\n    tables:\n'
    '      - name: orders\n        columns:\n          - name: order_id\n          - name: amount\n',
    'models/m.sql': "select order_id, amount from {{ source('shop_raw', 'orders') }}\n",
}


def test_a_source_is_found_by_the_name_the_project_gave_it_not_its_schema(tmp_path: Path) -> None:
    project = small_project(tmp_path, SOURCE_NAMES)
    result = project.heal('rename raw.orders.amount to total', runs=2, out=tmp_path / 'heal')
    assert "{{ source('shop_raw', 'orders') }}" in result.diff and 'total' in result.diff, result.diff
    assert not any(r.status == 'missed' for r in result.relations), status(result)


def test_a_ref_is_not_taken_for_a_source_table_of_the_same_name(tmp_path: Path) -> None:
    files = {
        **SOURCE_NAMES,
        'models/sources.yml': 'version: 2\nsources:\n  - name: raw\n    tables:\n      - name: orders\n'
        '        columns:\n          - name: order_id\n          - name: amount\n',
        'models/orders.sql': "select order_id, amount from {{ source('raw', 'orders') }}\n",
        'models/big_orders.sql': "select order_id, amount from {{ ref('orders') }} where amount > 10\n",
    }
    del files['models/m.sql']
    project = small_project(tmp_path, files)
    result = project.heal('rename raw.orders.amount to total', runs=2, out=tmp_path / 'heal')
    assert not any(r.status == 'missed' for r in result.relations), status(result)
    assert "ref('orders') where total" not in result.diff


@pytest.mark.timing
def test_the_patch_writer_takes_time_in_proportion_to_the_lines() -> None:
    import time

    from konstruct import _core

    def run(lines: int) -> float:
        text = 'SELECT amount FROM raw.orders;\n' * lines
        edits = [
            {'path': 'a.sql', 'start': i * 31 + 7, 'end': i * 31 + 13, 'old': 'amount', 'new': 'total'}
            for i in range(lines)
        ]
        started = time.perf_counter()
        _core.redefine_apply(json.dumps({'a.sql': text}), json.dumps(edits))
        return time.perf_counter() - started

    run(1000)
    small, large = min(run(10_000) for _ in range(2)), min(run(40_000) for _ in range(2))
    # Four times the lines: about four times the time, where the square would be sixteen.
    assert large < 9 * max(small, 0.005), (small, large)


def test_a_file_name_with_a_line_end_is_not_written_into_a_patch_header(tmp_path: Path) -> None:
    project = small_project(
        tmp_path,
        {
            'sql/n\n+++ b/evil.sql': 'CREATE TABLE analytics.a AS SELECT order_id, amount FROM raw.orders;\n',
            'sql/ok.sql': 'CREATE TABLE analytics.b AS SELECT order_id, amount FROM raw.orders;\n',
        },
        listed='CREATE SCHEMA raw; CREATE TABLE raw.orders (order_id BIGINT, amount DECIMAL(12,2));',
    )
    result = project.heal('rename raw.orders.amount to total', runs=1, out=tmp_path / 'heal')
    assert 'evil.sql' not in result.diff.replace('sql/n\n+++ b/evil.sql', '')
    assert all(
        '\n' not in line.removeprefix('--- a/')
        for line in result.diff.splitlines()
        if line.startswith('--- a/')
    )
    assert any(r.status == 'refused' and 'control character' in (r.reason or '') for r in result.relations)
    assert not any('\n' in r.relation or '\n' in (r.reason or '') for r in result.relations)


def test_two_renames_to_the_same_new_name_are_refused_with_the_reason(tmp_path: Path) -> None:
    project = small_project(
        tmp_path,
        {'sql/m.sql': 'CREATE TABLE analytics.m AS SELECT order_id, amount, tax FROM raw.orders;\n'},
        listed='CREATE SCHEMA raw; CREATE TABLE raw.orders (order_id BIGINT, amount DECIMAL(12,2), tax DECIMAL(12,2));',
    )
    with pytest.raises(QueryError, match='also the new name'):
        project.heal(
            'rename raw.orders.amount to total; rename raw.orders.tax to total', runs=1, out=tmp_path / 'heal'
        )


def test_a_name_that_changes_case_is_a_column_that_moved() -> None:
    from konstruct.analysis.heal import _compare, _Result

    class Side:
        def __init__(self, names: dict[str, str]) -> None:
            self.names = names
            self.errors: dict[str, str] = {}

        def columns(self, key: str) -> dict[str, str]:
            return self.names

        def digest(self, key: str, modes: object) -> tuple[int, int, dict[str, int]]:
            return 1, 1, {}

    result = _Result()
    _compare(Side({'Total': 'INTEGER'}), Side({'total': 'INTEGER'}), 'a.b', result)  # type: ignore[arg-type]
    assert not result.identical and result.differing


def test_a_failed_heal_leaves_the_patch_file_that_was_there(tmp_path: Path) -> None:
    from konstruct.interfaces.cli import main

    project = small_project(
        tmp_path,
        {'sql/m.sql': 'CREATE TABLE analytics.m AS SELECT order_id, amount FROM raw.orders;\n'},
        listed='CREATE SCHEMA raw; CREATE TABLE raw.orders (order_id BIGINT, amount DECIMAL(12,2));',
    )
    target = tmp_path / 'outside' / 'mine.patch'
    target.parent.mkdir()
    target.write_text('an earlier patch\n', encoding='utf-8')
    code = main(
        [
            '-C',
            str(project.root),
            'heal',
            'rename raw.orders.nothing to x',
            '--patch',
            str(target),
            '-o',
            str(tmp_path / 'h'),
        ]
    )
    assert code == 2 and target.read_text(encoding='utf-8') == 'an earlier patch\n'
    code = main(
        [
            '-C',
            str(project.root),
            'heal',
            'rename raw.orders.amount to total',
            '--runs',
            '1',
            '--patch',
            str(target),
            '-o',
            str(tmp_path / 'h'),
        ]
    )
    assert code == 0 and 'total' in target.read_text(encoding='utf-8')
    assert not [p for p in target.parent.iterdir() if p.name != 'mine.patch']

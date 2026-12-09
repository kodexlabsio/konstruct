"""Category values of low-cardinality text columns, profiled from the warehouse during a build."""

from __future__ import annotations

import json
import re
import uuid
from pathlib import Path
from typing import Any

import duckdb
import pytest

from konstruct import Project
from konstruct.inputs.categories import CategorySettings, profile
from konstruct.inputs.warehouse import ColumnMeta, DuckDBConnector, PostgresConnector, RelationMeta

from .test_warehouse import require

STATUSES = ['Paid'] * 6 + ['Overdue'] * 3 + ['Disputed']


@pytest.fixture
def shop(tmp_path: Path) -> Path:
    con = duckdb.connect(str(tmp_path / 'shop.duckdb'))
    con.execute('create table invoices (id varchar, status varchar, note varchar, amount int)')
    con.executemany(
        'insert into invoices values (?, ?, ?, ?)',
        [(f'inv-{i}', s, f'note {i}', i) for i, s in enumerate(STATUSES)] + [('inv-x', None, None, 1)],
    )
    con.execute("create view overdue as select * from invoices where status = 'Overdue'")
    con.close()
    (tmp_path / 'report.sql').write_text('create table main.report as select status from main.invoices')
    return tmp_path


def categories(project: Project, ref: str) -> dict[str, Any] | None:
    return project.describe(ref).to_dict().get('categories')


ON = '[categories]\ncolumns = ["invoices.status"]\n'
ALL = ('*',)


@pytest.fixture(autouse=True)
def trusted(monkeypatch: pytest.MonkeyPatch) -> None:
    """A trusted configuration: the list of columns is honoured only from one."""
    monkeypatch.setenv('KONSTRUCT_TRUST_CONFIG', '1')


def build_with(root: Path, settings: str = ON) -> Project:
    (root / 'konstruct.toml').write_text(settings)
    project = Project(root)
    project.build()
    return project


def test_nothing_is_profiled_unless_the_project_asks(shop: Path) -> None:
    project = Project(shop)
    project.build()
    assert categories(project, 'invoices.status') is None
    graph = json.loads((shop / 'konstruct-out' / 'graph.json').read_text())
    assert 'categories' not in graph['meta']
    assert not any('categories' in n.get('attrs', {}) for n in graph['nodes'])


def test_nothing_is_profiled_unless_columns_are_listed(shop: Path) -> None:
    project = build_with(shop, '[categories]\nmax_rows = 100\n')
    assert categories(project, 'invoices.status') is None
    connector = DuckDBConnector(shop / 'shop.duckdb')
    assert profile(connector, connector.fetch(), CategorySettings()).found == {}


def test_a_list_from_a_repository_that_is_not_trusted_is_ignored_with_a_warning(
    shop: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv('KONSTRUCT_TRUST_CONFIG')
    project = build_with(shop)
    assert categories(project, 'invoices.status') is None
    assert any('not trusted' in w and 'categories' in w for w in project.graph.warnings)
    assert 'categories' not in project.graph.meta


def test_only_the_listed_columns_are_read_and_patterns_pick_them(shop: Path) -> None:
    con = duckdb.connect(str(shop / 'shop.duckdb'))
    con.execute('create table items (kind varchar, tier varchar, size_type varchar)')
    con.execute("insert into items select 'k' || (g % 2), 't' || (g % 2), 's' || (g % 2) from range(10) t(g)")
    con.close()
    connector = DuckDBConnector(shop / 'shop.duckdb')
    relations = connector.fetch()

    def read(*patterns: str) -> list[str]:
        result = profile(connector, relations, CategorySettings(columns=patterns))
        return sorted(f'{key.rsplit(".", 1)[-1]}.{column}' for key, column in result.found)

    assert read('items.kind') == ['items.kind']
    assert read('items.*_type', 'INVOICES.Status') == ['invoices.status', 'items.size_type']
    assert read('main.items.tier') == ['items.tier']
    assert read('*.tier', 'nothing.here') == ['items.tier']
    assert read() == []


def test_a_build_profiles_low_cardinality_text_columns(shop: Path) -> None:
    project = build_with(shop)
    found = categories(project, 'invoices.status')
    assert found == {
        'values': [
            {'value': 'Paid', 'count': 6},
            {'value': 'Overdue', 'count': 3},
            {'value': 'Disputed', 'count': 1},
        ],
        'rows': 11,
        'nulls': 1,
    }
    # Identifiers and notes repeat nothing, numbers are no categories, and a view is no base table.
    assert categories(project, 'invoices.id') is None
    assert categories(project, 'invoices.note') is None
    assert categories(project, 'invoices.amount') is None
    assert categories(project, 'overdue.status') is None
    text = project.describe('invoices.status').text()
    assert re.search(r'Values \(3\)\n  Paid +6\n  Overdue +3\n  Disputed +1\n  11 rows read, 1 null', text)


def test_the_categories_are_in_graph_json_and_describe_json(shop: Path) -> None:
    build_with(shop)
    graph = json.loads((shop / 'konstruct-out' / 'graph.json').read_text())
    column = next(n for n in graph['nodes'] if n['id'].endswith('invoices#status'))
    assert column['attrs']['categories']['values'][0] == {'value': 'Paid', 'count': 6}


def test_the_limits_and_the_switch_are_settings(shop: Path) -> None:
    project = build_with(shop, '[categories]\ncolumns = ["invoices.status"]\nmax_values = 2\n')
    assert categories(project, 'invoices.status') is None  # three values are more than two
    project = build_with(shop, '[categories]\ncolumns = ["invoices.status"]\nmax_rows = 4\n')
    found = categories(project, 'invoices.status')
    assert found is not None and found['rows'] == 4 and found['sampled'] is True


@pytest.mark.parametrize(
    'setting',
    [
        'seconds = nan',
        'seconds = inf',
        'seconds = -inf',
        'seconds = 0',
        'seconds = -1',
        'seconds = "ten"',
        'seconds = true',
        'max_rows = 0',
        'max_rows = 1.5',
        'max_rows = "many"',
        'max_rows = true',
        'max_values = 0',
        'max_values = -3',
        'max_values = 2.0',
        'columns = "orders.status"',
        'columns = [1]',
        'columns = [""]',
        'enabled = true',
        'seconds = 1e300',
        'seconds = 86401',
        'surprise = 1',
    ],
)
def test_a_bad_setting_is_a_config_error(shop: Path, setting: str) -> None:
    from konstruct.engine.config import ConfigError

    (shop / 'konstruct.toml').write_text(f'[categories]\n{setting}\n')
    with pytest.raises(ConfigError, match='categories'):
        Project(shop).build()


def test_it_reads_through_the_read_only_sandbox_and_stops_at_its_deadline(shop: Path) -> None:
    import time

    connector = DuckDBConnector(shop / 'shop.duckdb')
    relations = connector.fetch()
    on = CategorySettings(columns=ALL)
    result = profile(connector, relations, on)
    invoices = next(r.key for r in relations if r.name == 'invoices')
    assert list(result.found) == [(invoices, 'status')]
    assert result.notes == [] and result.unprofiled == []
    # No time left: nothing is read, and what was left unread is named, in the order of the keys.
    result = profile(connector, relations, on, deadline=time.monotonic() - 1)
    assert result.found == {} and len(result.notes) == 1 and 'time limit' in result.notes[0]
    assert result.unprofiled == [invoices]
    # A column that is tagged or masked is never read.
    guarded = [RelationMeta(r.parts, r.kind, r.comment, r.columns, r.view_sql, r.attrs) for r in relations]
    for relation in guarded:
        for column in relation.columns:
            column.attrs['masking_policy'] = 'mask'
    assert profile(connector, guarded, on).found == {}


def test_a_column_known_to_be_sensitive_or_named_like_it_is_never_read(shop: Path) -> None:
    connector = DuckDBConnector(shop / 'shop.duckdb')
    relations = connector.fetch()
    on = CategorySettings(columns=ALL)
    (key,) = {r.key for r in relations if r.name == 'invoices'}
    assert list(profile(connector, relations, on).found) == [(key, 'status')]
    assert profile(connector, relations, on, frozenset({(key, 'status')})).found == {}
    for column in ('email', 'customer_phone', 'ssn', 'api_key', 'passwd', 'password_hash', 'FullName'):
        con = duckdb.connect(str(shop / 'shop.duckdb'))
        con.execute(f'create or replace table named (id int, "{column}" varchar)')
        con.execute("insert into named select g, 'same' from range(10) t(g)")
        con.close()
        named = [r for r in connector.fetch() if r.name == 'named']
        assert profile(connector, named, on).found == {}, column


def test_arrays_and_foreign_tables_are_never_read(shop: Path) -> None:
    con = duckdb.connect(str(shop / 'shop.duckdb'))
    con.execute('create table tagged (id int, labels varchar[], status varchar)')
    con.execute("insert into tagged select g, ['a'], 'x' from range(10) t(g)")
    con.close()
    connector = DuckDBConnector(shop / 'shop.duckdb')
    on = CategorySettings(columns=ALL)
    tagged = [r for r in connector.fetch() if r.name == 'tagged']
    assert [(k[1]) for k in profile(connector, tagged, on).found] == ['status']
    for relation in tagged:
        relation.attrs['foreign_table'] = True
    assert profile(connector, tagged, on).found == {}


def test_a_sensitive_term_marks_its_column_and_it_is_not_read(shop: Path) -> None:
    (shop / 'definitions.yml').write_text(
        'terms:\n  - name: Invoice state\n    definition: Where an invoice is.\n'
        '    sensitivity: personal\n    columns: [invoices.status]\n'
    )
    project = build_with(shop)
    assert categories(project, 'invoices.status') is None
    graph = json.loads((shop / 'konstruct-out' / 'graph.json').read_text())
    assert not any('categories' in n.get('attrs', {}) for n in graph['nodes'])


def test_a_limit_is_a_note_not_a_warning_so_a_strict_build_passes(
    shop: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    from konstruct.inputs import categories as module

    real = module.profile

    def spent(connector: Any, relations: Any, settings: Any, skip: Any, deadline: float) -> Any:
        return real(connector, relations, settings, skip, time.monotonic() - 1)

    monkeypatch.setattr(module, 'profile', spent)
    project = build_with(shop)
    assert categories(project, 'invoices.status') is None
    meta = project.graph.meta['categories']
    assert len(meta['notes']) == 1 and 'time limit' in meta['notes'][0]
    assert meta['not_profiled'] and meta['not_profiled'][0].endswith('invoices')
    assert not any('categories' in w for w in project.graph.warnings)


def test_a_warehouse_that_cannot_be_read_is_a_note_not_an_abort(tmp_path: Path) -> None:
    connector = DuckDBConnector(tmp_path / 'gone.duckdb')
    relations = [
        RelationMeta(
            ('gone', 'main', 'invoices'), 'table', None, [ColumnMeta('status', 'VARCHAR', None)], None, {}
        )
    ]
    result = profile(connector, relations, CategorySettings(columns=ALL))
    assert result.found == {} and len(result.notes) == 1 and 'could not read' in result.notes[0]
    assert result.unprofiled == [relations[0].key]


def test_two_builds_of_the_same_input_give_the_same_categories(shop: Path) -> None:
    con = duckdb.connect(str(shop / 'shop.duckdb'))
    for name in ('b', 'a', 'c'):
        con.execute(f'create table {name} (kind varchar)')
        con.execute(f"insert into {name} select 'k' || (g % 2) from range(10) t(g)")
    con.close()
    runs = []
    for _ in range(2):
        build_with(shop, '[categories]\ncolumns = ["invoices.status", "*.kind"]\n')
        graph = json.loads((shop / 'konstruct-out' / 'graph.json').read_text())
        runs.append(
            [
                (n['id'], n['attrs']['categories'])
                for n in graph['nodes']
                if 'categories' in n.get('attrs', {})
            ]
            + [graph['meta']['categories']]
        )
    assert runs[0] == runs[1] and len(runs[0]) == 5


@pytest.mark.postgres
def test_postgres_is_profiled_in_a_read_only_transaction() -> None:
    import psycopg

    dsn = require('KONSTRUCT_TEST_PG_DSN')
    schema = f'kp_{uuid.uuid4().hex[:8]}'
    with psycopg.connect(dsn, autocommit=True) as con:
        con.execute(f'create schema {schema}')
        con.execute(f'create table {schema}.invoices (id text, status text)')
        con.execute(
            f"insert into {schema}.invoices select 'i' || g, case when g % 3 = 0 then 'Overdue' else 'Paid' end "
            'from generate_series(1, 30) g'
        )
    try:
        connector = PostgresConnector(dsn, schemas=[schema])
        result = profile(connector, connector.fetch(), CategorySettings(columns=ALL))
        (value,) = result.found.values()
        assert value['values'] == [{'value': 'Paid', 'count': 20}, {'value': 'Overdue', 'count': 10}]
        assert result.notes == []
        with psycopg.connect(dsn, autocommit=True) as con:
            assert con.execute(f'select count(*) from {schema}.invoices').fetchone() == (30,)
    finally:
        with psycopg.connect(dsn, autocommit=True) as con:
            con.execute(f'drop schema {schema} cascade')


@pytest.mark.parametrize('name', ['status', 'tier', 'country', 'description', 'shipping_method', 'currency'])
def test_ordinary_column_names_are_not_taken_for_sensitive(name: str) -> None:
    from konstruct.analysis.sensitivity import looks_sensitive

    assert not looks_sensitive(name)


@pytest.mark.parametrize(
    'name',
    ['email', 'Phone_Number', 'ssn', 'dob', 'birth_date', 'client_ip', 'apiToken', 'secret', 'password',
     'passwd', 'api_key', 'password_hash', 'salt', 'card_number', 'iban', 'account_id', 'full_name',
     'lastname', 'home_address'],
)  # fmt: skip
def test_names_that_say_personal_data_or_a_secret_are_sensitive(name: str) -> None:
    from konstruct.analysis.sensitivity import looks_sensitive

    assert looks_sensitive(name)


@pytest.mark.postgres
def test_a_postgres_foreign_table_is_never_queried() -> None:
    import tempfile

    import psycopg

    dsn = require('KONSTRUCT_TEST_PG_DSN')
    schema = f'kf_{uuid.uuid4().hex[:8]}'
    marker = Path(tempfile.gettempdir()) / f'konstruct-ran-{uuid.uuid4().hex}'
    with psycopg.connect(dsn, autocommit=True) as con:
        try:
            con.execute('create extension if not exists file_fdw')
        except psycopg.Error:
            pytest.skip('file_fdw is not available')
        con.execute(f'create schema {schema}')
        con.execute(f'create server srv_{schema} foreign data wrapper file_fdw')
        try:
            con.execute(
                f'create foreign table {schema}.outside (status text) server srv_{schema} '
                f'options (program \'touch {marker}; printf "a\\na\\na\\n"\')'
            )
        except psycopg.Error:
            pytest.skip('this role may not create a program foreign table')
    try:
        connector = PostgresConnector(dsn, schemas=[schema])
        result = profile(connector, connector.fetch(), CategorySettings(columns=ALL))
        assert result.found == {} and result.notes == []
        assert not marker.exists()
    finally:
        with psycopg.connect(dsn, autocommit=True) as con:
            con.execute(f'drop schema {schema} cascade')
            con.execute(f'drop server srv_{schema} cascade')
        marker.unlink(missing_ok=True)


@pytest.mark.parametrize(
    'name',
    [
        'diagnosis', 'hiv_status', 'gender', 'sex', 'ethnicity', 'race', 'religion', 'salary', 'income',
        'user_mail', 'mail', 'tel', 'mobile', 'passport', 'passport_no', 'national_id', 'tax_id',
        'postcode', 'zip', 'city', 'street', 'device_id', 'session_id', 'cookie', 'pwd', 'pin', 'cvv',
        'otp', 'jwt', 'apikey', 'apiKey', 'FirstName', 'username', 'customer_name', 'name',
        'account_number', 'card_number', 'api_key', 'social_security_number', 'store_manager_name',
        'region_manager_name', 'product_owner_name', 'emergency_contact', 'next_of_kin', 'blood_type',
        'credit_score_band', 'vat_number', 'license_plate', 'licence_plate', 'mrn', 'user_agent', 'lat',
        'lon', 'latitude', 'longitude', 'owner', 'ip', 'city', 'zip_code', 'address',
    ],
)  # fmt: skip
def test_the_special_categories_and_secrets_are_named_by_whole_words(name: str) -> None:
    from konstruct.analysis.sensitivity import looks_sensitive

    assert looks_sensitive(name)


@pytest.mark.parametrize(
    'name',
    ['country_name', 'product_name', 'account_type', 'card_type', 'file_name', 'trace', 'grace', 'essex_region',
     'status', 'tier', 'segment', 'sort_key', 'partition_key', 'idempotency_key', 'team_name',
     'address_type', 'ip_version', 'city_tier', 'zip_type', 'store_name', 'vat_rate'],
)  # fmt: skip
def test_names_about_something_else_are_not_flagged(name: str) -> None:
    from konstruct.analysis.sensitivity import looks_sensitive

    assert not looks_sensitive(name)


def test_a_list_naming_every_column_of_a_table_of_personal_data_reads_only_the_safe_ones(
    tmp_path: Path,
) -> None:
    con = duckdb.connect(str(tmp_path / 'clinic.duckdb'))
    con.execute(
        'create table patients (id int, status varchar, diagnosis varchar, ssn varchar, email varchar, '
        'api_key varchar, password_hash varchar, notes varchar)'
    )
    con.execute(
        "insert into patients select g, case when g % 2 = 0 then 'active' else 'closed' end, "
        "case when g % 2 = 0 then 'diabetes' else 'asthma' end, '123-45-6789', 'a@example.com', "
        "'sk_live_abcdef', '$2b$12$abcdefghijkl', 'note' from range(1, 21) t(g)"
    )
    extras = {
        'social_security_number': 'ssn-078-05-1120', 'store_manager_name': 'Zelda Zorn',
        'region_manager_name': 'Rex Ruddock', 'product_owner_name': 'Olga Orsini',
        'emergency_contact': 'Mum 0700 111', 'next_of_kin': 'Brother Bob', 'blood_type': 'AB negative',
        'credit_score_band': 'band-742', 'vat_number': 'GB123456789', 'license_plate': 'AB12 CDE',
        'mrn': 'mrn-5550123', 'user_agent': 'Mozilla/5.0 secret', 'lat': '51.5007', 'lon': '-0.1246',
        'owner': 'Penelope Pitstop',
    }  # fmt: skip
    con.execute(f'create table extras (id int, status varchar, {", ".join(f"{c} varchar" for c in extras)})')
    con.execute(
        f"insert into extras select g, 'open', {', '.join(repr(v) for v in extras.values())} "
        'from range(1, 21) t(g)'
    )
    con.close()
    (tmp_path / 'report.sql').write_text('create table main.report as select status from main.patients')

    def built(columns: str) -> str:
        (tmp_path / 'konstruct.toml').write_text(f'[categories]\ncolumns = {columns}\n')
        Project(tmp_path).build()
        return (tmp_path / 'konstruct-out' / 'graph.json').read_text()

    safe = built('["patients.status"]')
    assert 'active' in safe and 'diabetes' not in safe
    for secret in ('asthma', '123-45-6789', 'a@example.com', 'sk_live', '$2b$12$'):
        assert secret not in safe
    # Naming the diagnosis column, or every column, still reads none of the personal ones.
    for columns in ('["patients.diagnosis", "patients.status"]', '["patients.*"]', '["*"]'):
        text = built(columns)
        assert 'active' in text, columns
        for secret in ('diabetes', 'asthma', '123-45-6789', 'a@example.com', 'sk_live', '$2b$12$'):
            assert secret not in text, (columns, secret)
    # Nor any of the columns that once slipped past the name check.
    text = built('["*"]')
    assert '"open"' in text
    for value in extras.values():
        assert value not in text, value


@pytest.mark.parametrize('pattern', ['*', '*.*', '**', '*.*.*'])
def test_a_pattern_naming_every_column_is_warned_about(shop: Path, pattern: str) -> None:
    project = build_with(shop, f'[categories]\ncolumns = ["{pattern}"]\n')
    assert any('every column' in w and 'list the columns' in w for w in project.graph.warnings)


@pytest.mark.parametrize('pattern', ['invoices.*', '*.status', 'invoices.status', 'main.*.status'])
def test_a_pattern_naming_some_columns_is_not_warned_about(shop: Path, pattern: str) -> None:
    project = build_with(shop, f'[categories]\ncolumns = ["{pattern}"]\n')
    assert not any('every column' in w for w in project.graph.warnings)

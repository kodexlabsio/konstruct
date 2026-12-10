"""The synthetic twin: its schema from the graph, its keys and laws, its targets and its privacy."""

from __future__ import annotations

import json
import os
import shutil
import threading
import time
from pathlib import Path
from typing import Any

import duckdb
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from konstruct import Project
from konstruct.analysis.query import QueryError
from konstruct.analysis.twin import FORMAT_VERSION, parse_target
from tests.conftest import copy_example

FIXTURE = Path(__file__).parent / 'fixtures' / 'plain_sql_twin'


@pytest.fixture(scope='module')
def jaffle(tmp_path_factory: pytest.TempPathFactory) -> Project:
    project = Project(copy_example(tmp_path_factory.mktemp('twin_jaffle')))
    project.build(run_dbt=False, warehouses=False)
    return project


@pytest.fixture(scope='module')
def plain(tmp_path_factory: pytest.TempPathFactory) -> Project:
    root = tmp_path_factory.mktemp('twin_plain') / 'plain_sql_twin'
    shutil.copytree(FIXTURE, root)
    project = Project(root)
    project.build(run_dbt=False, warehouses=False)
    return project


def rows(path: Path, sql: str) -> list[tuple[object, ...]]:
    con = duckdb.connect(str(path), read_only=True)
    try:
        return con.execute(sql).fetchall()
    finally:
        con.close()


def test_a_target_is_parsed() -> None:
    assert parse_target('orders.amount=125000') == ('auto', 'orders.amount', 125000.0)
    assert parse_target('count(customers)=10') == ('count', 'customers', 10.0)
    assert parse_target('orders') == ('auto', 'orders', None)
    with pytest.raises(QueryError):
        parse_target('=5')
    with pytest.raises(QueryError):
        parse_target('orders=-3')


def test_jaffle_hits_its_targets_and_every_check_holds(jaffle: Project, tmp_path: Path) -> None:
    result = jaffle.twin(
        targets=['orders.amount=125000', 'customers=1800'], out=tmp_path / 't.duckdb', run=True
    )
    for target in result.targets:
        assert target.error is not None and abs(target.error) <= 0.01, target
    assert not result.failed
    assert result.models


def test_non_dbt_project_hits_its_targets(plain: Project, tmp_path: Path) -> None:
    result = plain.twin(
        targets=['order_totals.order_total=90000', 'customer_value=400'], out=tmp_path / 't.duckdb', run=True
    )
    for target in result.targets:
        assert target.error is not None and abs(target.error) <= 0.01, target
    assert not result.failed
    laws = [c for c in result.checks if c.origin == 'law']
    assert len(laws) == 3
    assert all(c.holds and c.note is None for c in laws), [(c.where, c.note) for c in laws]


def test_keys_are_unique_and_foreign_keys_resolve(plain: Project, tmp_path: Path) -> None:
    out = tmp_path / 't.duckdb'
    plain.twin(out=out, rows=500)
    assert rows(out, 'select count(*) - count(distinct customer_id) from raw.customers') == [(0,)]
    assert rows(
        out,
        'select count(*) from raw.orders o left join raw.customers c using (customer_id) '
        'where c.customer_id is null',
    ) == [(0,)]
    assert rows(
        out,
        'select count(*) from raw.order_lines l left join raw.orders o using (order_id) '
        'where o.order_id is null',
    ) == [(0,)]


@settings(max_examples=6, deadline=None)
@given(seed=st.integers(0, 2**31), size=st.integers(20, 300))
def test_the_same_seed_makes_the_same_twin(
    plain: Project, tmp_path_factory: pytest.TempPathFactory, seed: int, size: int
) -> None:
    first = tmp_path_factory.mktemp('a') / 't.duckdb'
    second = tmp_path_factory.mktemp('b') / 't.duckdb'
    plain.twin(out=first, rows=size, seed=seed)
    plain.twin(out=second, rows=size, seed=seed)
    query = 'select * from raw.orders order by order_id'
    assert rows(first, query) == rows(second, query)
    assert rows(first, 'select count(*) from raw.order_lines') == rows(
        second, 'select count(*) from raw.order_lines'
    )


def test_a_sensitive_column_is_never_copied(jaffle: Project, tmp_path: Path) -> None:
    out = tmp_path / 't.duckdb'
    jaffle.twin(out=out, rows=300)
    real = {
        line.split(',')[1]
        for line in (jaffle.root / 'seeds' / 'raw_customers.csv').read_text().splitlines()[1:]
    }
    drawn = {str(r[0]) for r in rows(out, 'select first_name from main.raw_customers')}
    assert drawn
    assert not drawn & real


def test_parquet_output(plain: Project, tmp_path: Path) -> None:
    out = tmp_path / 'parquet'
    plain.twin(out=out, fmt='parquet', rows=100)
    assert sorted(p.name for p in out.rglob('*.parquet'))


def test_a_file_that_is_not_a_twin_is_not_overwritten(plain: Project, tmp_path: Path) -> None:
    out = tmp_path / 'mine.duckdb'
    con = duckdb.connect(str(out))
    con.execute('create table keep as select 1 as x')
    con.close()
    with pytest.raises(Exception, match='twin'):
        plain.twin(out=out, rows=50, overwrite=True)
    assert rows(out, 'select x from keep') == [(1,)]


def test_a_twin_is_replaced_only_when_asked(plain: Project, tmp_path: Path) -> None:
    out = tmp_path / 't.duckdb'
    plain.twin(out=out, rows=50)
    with pytest.raises(Exception, match=r'exists|force'):
        plain.twin(out=out, rows=50)
    plain.twin(out=out, rows=50, overwrite=True)


def real_warehouse(jaffle: Project, folder: Path, extra: str = '') -> Path:
    """A DuckDB file named as the project's catalog, holding the seed tables and ``extra`` SQL."""
    real = folder / 'jaffle_shop.duckdb'
    con = duckdb.connect(str(real))
    for name in ('raw_customers', 'raw_orders', 'raw_payments'):
        csv = jaffle.root / 'seeds' / f'{name}.csv'
        con.execute(f"create table main.{name} as select * from read_csv('{csv}')")
    if extra:
        con.execute(extra)
    con.close()
    return real


class Noise:
    """Stands in for the core's noise: records the seed and the numbers, adds nothing."""

    def __init__(self) -> None:
        self.seeds: list[int] = []
        self.released: list[list[float]] = []

    def __call__(self, values: list[float], scales: list[float], seed: int) -> list[float]:
        self.seeds.append(seed)
        self.released.append(list(values))
        return list(values)


def test_a_twin_like_a_warehouse_reads_aggregates_and_takes_noise(jaffle: Project, tmp_path: Path) -> None:
    real = real_warehouse(jaffle, tmp_path)
    result = jaffle.twin(
        targets=['raw_payments.amount=30000'],
        out=tmp_path / 't.duckdb',
        like_warehouse=real,
        epsilon=2.0,
        clips={'raw_payments.amount': 5000},
    )
    assert result.privacy['read'].startswith('')
    assert '3 tables' in result.privacy['read']
    assert result.targets[0].error is not None and abs(result.targets[0].error) <= 0.02


def test_the_noise_is_not_drawn_from_the_published_seed(
    jaffle: Project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from konstruct import _core

    noise = Noise()
    monkeypatch.setattr(_core, 'twin_noise', noise)
    real = real_warehouse(jaffle, tmp_path)
    for index in range(2):
        jaffle.twin(
            out=tmp_path / f'{index}.duckdb',
            like_warehouse=real,
            epsilon=1.0,
            clips={'raw_payments.amount': 5000},
            seed=7,
        )
    assert len(noise.seeds) == 2
    assert 7 not in noise.seeds
    assert noise.seeds[0] != noise.seeds[1]
    assert rows(tmp_path / '0.duckdb', "select value from konstruct_twin.info where key = 'seed'") == [('7',)]


def test_a_sum_is_clipped_in_the_query_so_one_huge_row_is_not_released(
    jaffle: Project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from konstruct import _core

    noise = Noise()
    monkeypatch.setattr(_core, 'twin_noise', noise)
    real = real_warehouse(
        jaffle, tmp_path, "insert into main.raw_payments values (9999, 1, 'coupon', 50000000)"
    )
    jaffle.twin(
        out=tmp_path / 't.duckdb',
        like_warehouse=real,
        epsilon=1.0,
        clips={'raw_payments.amount': 5000},
    )
    # Unclipped, the sum of squares would hold 50,000,000 squared.
    assert max(noise.released[0]) < 1e11


def test_a_category_held_by_one_row_is_not_in_the_twin(jaffle: Project, tmp_path: Path) -> None:
    real = real_warehouse(
        jaffle, tmp_path, "insert into main.raw_payments values (9998, 1, 'refund_jane_doe_4417', 100)"
    )
    for name, epsilon in (('plain', None), ('private', 1.0)):
        jaffle.twin(
            out=tmp_path / f'{name}.duckdb',
            like_warehouse=real,
            epsilon=epsilon,
            clips={'raw_payments.amount': 5000},
        )
        values = {
            str(r[0])
            for r in rows(tmp_path / f'{name}.duckdb', 'select payment_method from main.raw_payments')
        }
        assert values
        assert not any('jane_doe' in v for v in values), (name, values)


def test_under_epsilon_no_recorded_profile_seeds_the_twin(jaffle: Project) -> None:
    from konstruct.analysis.twin_plan import MIN_GROUP, plan_schema

    column = next(
        c
        for rel in jaffle.graph.relations()
        if rel.name == 'raw_orders'
        for c in jaffle.graph.columns_of(rel.id)
        if c.name == 'status'
    )
    profile = {
        'values': [{'value': 'refund_jane_doe_4417', 'count': 1}, {'value': 'zz_profile_only', 'count': 500}]
    }
    column.attrs['categories'] = profile

    def values(on: bool) -> list[str]:
        schema = plan_schema(jaffle.graph, jaffle.root, jaffle.ontology(), profile=on)
        found = [c for t in schema.tables for c in t.columns if c.node.id == column.id]
        return [str(v['value']) for v in found[0].spec.get('values', [])] if found else []

    assert MIN_GROUP > 1
    assert 'refund_jane_doe_4417' not in values(True)
    assert 'zz_profile_only' in values(True)
    assert 'zz_profile_only' not in values(False)
    assert 'refund_jane_doe_4417' not in values(False)


def test_the_command_prints_json(plain: Project, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from konstruct.interfaces.cli import main

    status = main(
        ['-C', str(plain.root), 'twin', '-o', str(tmp_path / 't.duckdb'), '--rows', '100', '--json']
    )
    assert status == 0
    document = json.loads(capsys.readouterr().out)
    assert document['format_version'] == FORMAT_VERSION
    assert document['rows']


def test_a_relation_without_a_catalog_is_the_one_the_database_has(tmp_path: Path) -> None:
    from konstruct.analysis.verify import DuckDBEngine

    path = tmp_path / 'wh.duckdb'
    con = duckdb.connect(str(path))
    con.execute('create schema raw; create table raw.orders as select 1 as amount')
    con.execute('create schema s; create table s.t as select 999 as amount')
    con.execute('create table main."s.t" as select 5 as amount')
    con.execute('create table main."only.dotted" as select 5 as amount')
    con.close()
    engine = DuckDBEngine(path)
    try:
        assert engine.parts('raw.orders') == ['wh', 'raw', 'orders']
        assert engine.parts('wh.raw.orders') == ['wh', 'raw', 'orders']
        assert engine.parts('other.raw.orders') is None
        assert engine.parts('orders') is None
        # "s.t" is a table of schema s and a table named s.t in main: not told apart, so not read.
        assert engine.parts('s.t') is None
        assert engine.parts('only.dotted') == ['wh', 'main', 'only.dotted']
    finally:
        engine.close()


def test_a_dangling_link_at_the_output_is_not_written_through(plain: Project, tmp_path: Path) -> None:
    aim = tmp_path / 'elsewhere' / 'aim.duckdb'
    link = tmp_path / 't.duckdb'
    link.symlink_to(aim)
    with pytest.raises(QueryError, match='link'):
        plain.twin(out=link, rows=50, overwrite=True)
    assert not aim.exists()
    with pytest.raises(QueryError, match='link'):
        plain.twin(out=link, rows=50)


def test_a_directory_that_is_not_a_twin_is_not_written_into(plain: Project, tmp_path: Path) -> None:
    folder = tmp_path / 'data'
    folder.mkdir()
    (folder / 'precious.parquet').write_text('mine')
    for force in (False, True):
        with pytest.raises(QueryError, match=r'not a twin|not empty'):
            plain.twin(out=folder, fmt='parquet', rows=50, overwrite=force)
    assert (folder / 'precious.parquet').read_text() == 'mine'


def test_a_parquet_twin_is_replaced_only_when_asked(plain: Project, tmp_path: Path) -> None:
    folder = tmp_path / 'parquet'
    plain.twin(out=folder, fmt='parquet', rows=50)
    with pytest.raises(QueryError, match='force'):
        plain.twin(out=folder, fmt='parquet', rows=50)
    plain.twin(out=folder, fmt='parquet', rows=60, overwrite=True)
    assert len(list(folder.glob('*.parquet'))) == 3


def test_a_name_read_from_sql_is_never_a_path(plain: Project) -> None:
    from konstruct.analysis.twin import _built_name, _file_name
    from konstruct.analysis.twin_plan import Schema, SourceTable

    schema = plan_of(plain)
    first = SourceTable(
        schema.tables[0].node, '/var/tmp/x/victim/prod.raw./var/tmp/y/victim/evil.customers', [], 5
    )
    assert _built_name(Schema(tables=[first])) == 'twin'
    name = _file_name(4, first)
    assert '/' not in name and name.startswith('004_') and name.endswith('.parquet')


def plan_of(project: Project) -> Any:
    from konstruct.analysis.twin_plan import plan_schema

    return plan_schema(project.graph, project.root, project.ontology())


def test_built_models_are_written_only_in_a_directory_that_is_theirs(jaffle: Project, tmp_path: Path) -> None:
    out = tmp_path / 't.duckdb'
    held = tmp_path / 't.duckdb.built'
    held.mkdir()
    (held / 'jaffle_shop.duckdb').write_text('mine')
    with pytest.raises(QueryError, match='not empty'):
        jaffle.twin(out=out, rows=50, run=True)
    assert (held / 'jaffle_shop.duckdb').read_text() == 'mine'
    assert not out.exists()


def test_models_are_built_in_the_twins_own_directory(jaffle: Project, tmp_path: Path) -> None:
    result = jaffle.twin(out=tmp_path / 't.duckdb', rows=100, run=True)
    assert result.built == str(tmp_path / 't.duckdb.built' / 'jaffle_shop.duckdb')
    again = jaffle.twin(out=tmp_path / 't.duckdb', rows=100, run=True, overwrite=True)
    assert again.built == result.built


def test_the_pilot_never_has_more_than_its_rows(plain: Project, tmp_path: Path) -> None:
    from konstruct import _core
    from konstruct.analysis import twin as module

    schema = plan_of(plain)
    plan = _core.TwinPlan(module._json(schema.plan(seed=1, start='2024-01-01', days=100)))
    sizes: list[int] = []

    class Spy:
        def row_counts(self, theta: list[float], scale: float = 1.0) -> list[int]:
            return plan.row_counts(theta, scale)

        def params(self) -> Any:
            return plan.params()

        def generate(self, theta: list[float], scale: float = 1.0) -> Any:
            data = plan.generate(theta, scale)
            sizes.append(sum(n for _, n in data.rows()))
            return data

    # A row multiplier at its ceiling would make a pilot of 10,000 times the plan.
    calibration = module._Calibration(Spy(), schema, [], tmp_path, 0.01)
    theta = [1.0] * len(plan.params())
    for index, (_name, kind, _table, _low, high) in enumerate(plan.params()):
        if kind == 'rows':
            theta[index] = high
    calibration.measure(theta, 0.01)
    assert sizes
    assert sizes[0] <= module.PILOT_ROWS * 1.1 + len(schema.tables)


def test_a_statement_that_never_ends_is_interrupted() -> None:
    from konstruct.analysis.twin_plan import deadline as _deadline

    con = duckdb.connect()
    with pytest.raises(duckdb.InterruptException), _deadline(con, 0.5):
        con.execute('select count(*) from range(1000000000000)').fetchall()
    con.close()


@pytest.mark.parametrize(
    'setting',
    [
        {'seed': -1},
        {'seed': 10**23},
        {'days': 0},
        {'days': 999_999},
        {'start': '10000-01-01'},
        {'start': '2024-02-30'},
        {'start': '2024-1-1'},
        {'start': '9999-12-01', 'days': 400},
        {'tolerance': -1.0},
        {'tolerance': 0.0},
        {'rows': 0},
    ],
)
def test_a_setting_with_no_twin_is_refused_with_its_reason(
    plain: Project, tmp_path: Path, setting: dict[str, Any]
) -> None:
    with pytest.raises(QueryError):
        plain.twin(out=tmp_path / 't.duckdb', **{'rows': 50, **setting})
    assert not (tmp_path / 't.duckdb').exists()


def test_a_target_that_cannot_be_solved_is_an_error_not_a_traceback(plain: Project, tmp_path: Path) -> None:
    with pytest.raises(QueryError):
        plain.twin(out=tmp_path / 't.duckdb', rows=50, targets=['distinct(raw.customers.segment)=10'])


def test_a_target_out_of_reach_is_missed_not_a_traceback(plain: Project, tmp_path: Path) -> None:
    result = plain.twin(out=tmp_path / 't.duckdb', rows=50, targets=['raw.customers=1e15'])
    assert not result.targets[0].met


def test_the_command_refuses_a_bad_setting_with_status_2(
    plain: Project, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from konstruct.interfaces.cli import main

    status = main(['-C', str(plain.root), 'twin', '-o', str(tmp_path / 't.duckdb'), '--days', '0'])
    assert status == 2
    assert 'Traceback' not in capsys.readouterr().err


def test_a_check_that_could_not_be_made_is_not_counted_as_held(jaffle: Project, tmp_path: Path) -> None:
    result = jaffle.twin(out=tmp_path / 't.duckdb', rows=100, run=True)
    assert result.unchecked
    assert not any(c.holds or c.broken for c in result.unchecked)
    totals = result.to_dict()['totals']
    assert totals['not_checked'] == len(result.unchecked)
    assert totals['held'] + totals['broken'] + totals['not_checked'] == totals['checks']
    assert f'{totals["not_checked"]} not checked' in result.text()


def test_fewer_children_than_parents_is_reported_not_met(jaffle: Project, tmp_path: Path) -> None:
    result = jaffle.twin(
        out=tmp_path / 't.duckdb', rows=100, row_counts={'raw_customers': 300, 'raw_orders': 50}
    )
    assert any(c.kind == 'cover' and c.broken for c in result.checks)
    assert not result.met


def victim_file(folder: Path) -> Path:
    victim = folder / 'bashrc'
    victim.write_text('precious')
    return victim


def test_a_marker_that_is_a_link_is_refused_not_written_through(plain: Project, tmp_path: Path) -> None:
    victim = victim_file(tmp_path)
    built = tmp_path / 't.duckdb.built'
    built.mkdir()
    (built / '.konstruct-twin').symlink_to(victim)
    with pytest.raises(QueryError):
        plain.twin(out=tmp_path / 't.duckdb', rows=50, run=True, overwrite=True)
    folder = tmp_path / 'parquet'
    folder.mkdir()
    (folder / '.konstruct-twin').symlink_to(victim)
    with pytest.raises(QueryError):
        plain.twin(out=folder, fmt='parquet', rows=50, overwrite=True)
    assert victim.read_text() == 'precious'


def test_a_link_in_a_twins_directory_is_replaced_not_written_through(plain: Project, tmp_path: Path) -> None:
    victim = victim_file(tmp_path)
    folder = tmp_path / 'parquet'
    plain.twin(out=folder, fmt='parquet', rows=50)
    first = sorted(folder.glob('*.parquet'))[0]
    first.unlink()
    first.symlink_to(victim)
    plain.twin(out=folder, fmt='parquet', rows=50, overwrite=True)
    assert victim.read_text() == 'precious'
    assert not first.is_symlink()
    out = tmp_path / 't.duckdb'
    plain.twin(out=out, rows=50, run=True)
    built = next((tmp_path / 't.duckdb.built').glob('*.duckdb'))
    built.unlink()
    built.symlink_to(victim)
    plain.twin(out=out, rows=50, run=True, overwrite=True)
    assert victim.read_text() == 'precious'
    assert not built.is_symlink()


def test_the_built_models_are_replaced_only_with_force(plain: Project, tmp_path: Path) -> None:
    out = tmp_path / 't.duckdb'
    plain.twin(out=out, rows=50, run=True)
    out.unlink()
    with pytest.raises(QueryError, match='force'):
        plain.twin(out=out, rows=50, run=True)
    plain.twin(out=out, rows=50, run=True, overwrite=True)


def pilot_sizes(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    from konstruct.analysis import twin as module

    sizes: list[int] = []
    original = module._Pilot.__init__

    def spy(self: Any, data: Any, schema: Any, scratch: Path) -> None:
        sizes.append(sum(n for _, n in data.rows()))
        original(self, data, schema, scratch)

    monkeypatch.setattr(module._Pilot, '__init__', spy)
    return sizes


def test_a_pilot_has_at_most_its_rows_even_when_the_plan_starts_at_scale_one(
    plain: Project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from konstruct.analysis import twin as module

    # Without the refinement on the whole twin, every draw is a pilot.
    monkeypatch.setattr(module, 'REFINE_ROWS', 0)
    sizes = pilot_sizes(monkeypatch)
    plain.twin(out=tmp_path / 't.duckdb', rows=100, targets=['raw.customers=2000000'])
    assert sizes
    assert max(sizes) <= module.PILOT_ROWS * 1.1 + 10, max(sizes)


def test_a_calibration_at_scale_one_is_capped_too(plain: Project, tmp_path: Path) -> None:
    from konstruct import _core
    from konstruct.analysis import twin as module

    schema = plan_of(plain)
    plan = _core.TwinPlan(module._json(schema.plan(seed=1, start='2024-01-01', days=100)))
    seen: list[int] = []

    class Spy:
        def row_counts(self, theta: list[float], scale: float = 1.0) -> list[int]:
            return plan.row_counts(theta, scale)

        def params(self) -> Any:
            return plan.params()

        def generate(self, theta: list[float], scale: float = 1.0) -> Any:
            data = plan.generate(theta, scale)
            seen.append(sum(n for _, n in data.rows()))
            return data

    theta = [high if kind == 'rows' else 1.0 for _n, kind, _t, _low, high in plan.params()]
    calibration = module._Calibration(Spy(), schema, [], tmp_path, 1.0)
    calibration.measure(theta, 1.0)
    assert seen[0] <= module.PILOT_ROWS * 1.1 + len(schema.tables)


def test_literals_come_from_source_files_not_compiled_manifests(
    jaffle: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    from konstruct.analysis import twin as module
    from konstruct.analysis import verify

    model = next(n for n in jaffle.graph.relations() if n.kind == 'model' and n.name == 'orders')
    compiled = verify.Candidate(model, "select * from t where status = 'zz_from_the_warehouse'", None, None)
    monkeypatch.setattr(verify, 'candidates', lambda graph, root, **_: [compiled])
    assert 'zz_from_the_warehouse' in module.queries_of(jaffle.graph, jaffle.root)[model.relation or ''].sql
    for found in module.queries_of(jaffle.graph, jaffle.root, compiled=False).values():
        assert 'zz_from_the_warehouse' not in found.sql


def test_a_declared_value_no_row_holds_is_dropped_under_epsilon(
    jaffle: Project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from konstruct import _core

    # Noise of two scales on every number: a value held by no row must not survive, a large one does.
    monkeypatch.setattr(
        _core,
        'twin_noise',
        lambda values, scales, seed: [v + 2 * s for v, s in zip(values, scales, strict=True)],
    )
    real = real_warehouse(jaffle, tmp_path)
    con = duckdb.connect(str(real))
    con.execute("delete from main.raw_payments where payment_method = 'gift_card'")
    con.execute("insert into main.raw_payments select 100000 + range, 1, 'credit_card', 1 from range(5000)")
    con.close()
    jaffle.twin(
        out=tmp_path / 't.duckdb', like_warehouse=real, epsilon=20.0, clips={'raw_payments.amount': 5000}
    )
    values = {str(r[0]) for r in rows(tmp_path / 't.duckdb', 'select payment_method from main.raw_payments')}
    assert 'credit_card' in values
    assert 'gift_card' not in values


def test_a_range_with_one_end_is_not_a_bound(plain: Project) -> None:
    from konstruct.analysis.twin_warehouse import _clip

    table = plan_of(plain).tables[0]
    column = next(c for c in table.columns if c.spec.get('kind') == 'measure' or True)
    for spec, expected in (
        ({'hard_min': 0.0}, None),
        ({'hard_max': 500.0}, None),
        ({'hard_min': -20.0, 'hard_max': 500.0}, 500.0),
    ):
        column.spec.pop('hard_min', None)
        column.spec.pop('hard_max', None)
        column.spec.update(spec)
        assert _clip(column, table, {}) == expected
    assert _clip(column, table, {f'{table.name}.{column.name}': 7.0}) == 7.0


@pytest.mark.parametrize(
    'clip',
    ['raw_payments.amount=nan', 'raw_payments.amount=0', 'raw_payments.amount=-5', 'raw_payments.amount=inf'],
)
def test_a_clip_that_is_not_a_bound_is_refused(
    jaffle: Project, tmp_path: Path, clip: str, capsys: pytest.CaptureFixture[str]
) -> None:
    from konstruct.interfaces.cli import main

    status = main(
        [
            '-C',
            str(jaffle.root),
            'twin',
            '-o',
            str(tmp_path / 't.duckdb'),
            '--like-warehouse',
            str(tmp_path),
            '--epsilon',
            '1',
            '--clip',
            clip,
        ]
    )
    assert status == 2
    assert 'Traceback' not in capsys.readouterr().err
    with pytest.raises(QueryError):
        jaffle.twin(out=tmp_path / 'u.duckdb', rows=50, clips={'x.y': float(clip.split('=')[1])})


def test_a_deadline_cancels_a_postgres_connection_too() -> None:
    from konstruct.analysis.twin_plan import deadline

    class Connection:  # psycopg's has cancel(), not interrupt()
        stopped = False

        def cancel(self) -> None:
            self.stopped = True

    con = Connection()
    with deadline(con, 0.05):
        time.sleep(0.4)
    assert con.stopped


def test_a_twin_like_a_postgres_warehouse(tmp_path: Path) -> None:
    dsn = os.environ.get('KONSTRUCT_TEST_PG_DSN')
    if not dsn:
        pytest.skip('KONSTRUCT_TEST_PG_DSN is not set')
    import psycopg
    import psycopg.conninfo

    with psycopg.connect(dsn, autocommit=True) as con:
        con.execute('DROP TABLE IF EXISTS public.twk_orders')
        con.execute('CREATE TABLE public.twk_orders (id int, amount numeric, status text)')
        con.execute(
            "INSERT INTO public.twk_orders SELECT g, g * 10, CASE WHEN g % 3 = 0 THEN 'open' ELSE 'paid' END "
            'FROM generate_series(1, 300) g'
        )
    try:
        catalog = psycopg.conninfo.conninfo_to_dict(dsn)['dbname']
        root = tmp_path / 'pg'
        (root / 'sql').mkdir(parents=True)
        (root / 'sql' / 'q.sql').write_text(
            f'CREATE TABLE {catalog}.analytics.paid AS SELECT o.id, o.amount FROM {catalog}.public.twk_orders AS o '
            "WHERE o.status = 'paid';\n"
        )
        project = Project(root)
        project.build(run_dbt=False, warehouses=False)
        result = project.twin(out=tmp_path / 't.duckdb', like_warehouse=dsn)
        assert '1 tables' in result.privacy['read']
        assert result.rows['public.twk_orders'] == 300
        private = project.twin(
            out=tmp_path / 'p.duckdb',
            like_warehouse=dsn,
            epsilon=5.0,
            clips={'public.twk_orders.amount': 5000},
        )
        assert '1 tables' in private.privacy['read']
    finally:
        with psycopg.connect(dsn, autocommit=True) as con:
            con.execute('DROP TABLE IF EXISTS public.twk_orders')


def test_a_statement_stopped_by_its_deadline_is_an_error_that_names_it() -> None:
    from konstruct.analysis.twin_plan import within

    con = duckdb.connect()
    with (
        pytest.raises(QueryError, match=r'measuring target x.* ran longer than 0.3 s'),
        within(con, 'measuring target x', 0.3),
    ):
        con.execute('select count(*) from range(1000000000000)').fetchall()
    con.close()


def test_each_statement_of_the_laws_has_its_own_deadline_and_all_a_budget() -> None:
    from konstruct.analysis.twin import _Bounded

    slow = 'select count(*) from range(1000000000000)'
    con = duckdb.connect()
    bounded = _Bounded(con, 0.3, 100.0)
    for _ in range(2):  # the second is stopped as well as the first
        with pytest.raises(duckdb.InterruptException):
            bounded.execute(slow).fetchall()
    assert bounded.execute('select 1').fetchone() == (1,)
    with pytest.raises(QueryError, match='time'):
        _Bounded(con, 0.3, 0.0).execute('select 1')
    con.close()


def test_the_deadline_of_a_statement_covers_the_fetch_of_a_streamed_result() -> None:
    """DuckDB streams: the first chunk is cheap, and the work is in what is fetched after."""
    from konstruct.analysis.twin import _Bounded

    con = duckdb.connect()
    # Stops the test, and not only the code, if the deadline does not cover the fetch.
    guard = threading.Timer(20.0, con.interrupt)
    guard.start()
    slow = 'select x from range(100000000000) t(x) where x < 5000 or x % 1000000007 = 5'
    bounded = _Bounded(con, 1.0, 100.0)
    started = time.monotonic()
    try:
        cursor = bounded.execute(slow)
        with pytest.raises(duckdb.InterruptException):
            cursor.fetchall()
        assert time.monotonic() - started < 10
    finally:
        guard.cancel()
        con.close()


def test_a_directory_of_built_models_that_cannot_be_moved_in_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from konstruct.analysis import twin as module

    real = Path.rename

    def race(self: Path, target: Any) -> Any:
        if self.name.startswith('konstruct-twin-built-'):
            raise NotADirectoryError(20, 'Not a directory', str(target))
        return real(self, target)

    monkeypatch.setattr(Path, 'rename', race)
    with pytest.raises(QueryError, match='built'):
        module._built_directory(tmp_path / 't.duckdb', False)
    assert not [p for p in tmp_path.iterdir() if p.name.startswith('konstruct-twin-built-')]


def test_the_built_models_are_made_in_the_scratch_directory_and_moved_in(
    plain: Project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = duckdb.connect
    opened: list[str] = []

    def spy(*args: Any, **kwargs: Any) -> Any:
        if args:
            opened.append(str(args[0]))
        return real(*args, **kwargs)

    monkeypatch.setattr(duckdb, 'connect', spy)
    out = tmp_path / 't.duckdb'
    result = plain.twin(out=out, rows=50, run=True)
    folder = str(tmp_path / 't.duckdb.built')
    assert result.built and result.built.startswith(folder)
    assert not [path for path in opened if path.startswith(folder)], opened
    assert (tmp_path / 't.duckdb.built').stat().st_mode & 0o777 == 0o700


def test_a_directory_of_built_models_that_is_not_ours_is_refused(
    plain: Project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from konstruct.analysis import twin as module

    (tmp_path / 't.duckdb.built').mkdir()
    monkeypatch.setattr(module, '_ours', lambda folder: False)
    with pytest.raises(QueryError, match='another user'):
        plain.twin(out=tmp_path / 't.duckdb', rows=50, run=True, overwrite=True)


def test_a_marker_with_a_second_name_is_refused(plain: Project, tmp_path: Path) -> None:
    victim = victim_file(tmp_path)
    for name, kwargs in (('parquet', {'fmt': 'parquet'}), ('t.duckdb.built', {'run': True})):
        folder = tmp_path / name
        folder.mkdir()
        os.link(victim, folder / '.konstruct-twin')
        out = folder if name == 'parquet' else tmp_path / 't.duckdb'
        with pytest.raises(QueryError):
            plain.twin(out=out, rows=50, overwrite=True, **kwargs)
    assert victim.read_text() == 'precious'

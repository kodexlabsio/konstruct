"""``konstruct twin``: a synthetic copy of the raw data a project reads, calibrated so that the
project's own numbers come out where they are asked to.

The schema is planned from the graph (:mod:`konstruct.analysis.twin_plan`) and handed to the Rust
core, which draws every table, checks the keys, foreign keys, ranges and date orders it made,
and solves for the generator parameters that make a target come out right. A target is a column of
any model, table or source the project knows, summed (or counted, or averaged); its value is
measured by running the project's own SQL, composed down to the source tables, over a pilot twin in
a locked DuckDB, so the formulas are the code's, whatever the input that read them: dbt, plain SQL,
Airflow, Dagster, Spark, Looker or Power BI.

The twin is written to a new DuckDB file or to Parquet files, never to a warehouse. SQL runs only in
a DuckDB with no access to files or the network, which can read nothing but the twin."""

from __future__ import annotations

import datetime
import json
import os
import re
import shutil
import stat
import tempfile
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sqlglot import exp

from konstruct import _core
from konstruct.analysis.query import QueryError, resolve_one
from konstruct.analysis.twin_plan import MIN_GROUP, STATEMENT_SECONDS, Schema, SourceTable, plan_schema
from konstruct.analysis.twin_plan import deadline as _deadline
from konstruct.analysis.twin_plan import within as _within
from konstruct.core.graph import RELATION_KINDS, Graph, Node

FORMAT_VERSION = 1
"""The version of the ``--json`` document."""

PILOT_ROWS = 40_000
"""Rows, in all, of the pilot twin a calibration measures on."""
REFINE_ROWS = 2_000_000
"""The most rows a twin may have for the calibration to be repeated on the whole of it."""
MAX_ROWS = 100_000_000
"""The most rows, in all, a twin may have."""
MAX_CELLS = 1_000_000_000
"""The most values (rows times columns, in all) a twin may have."""
LAWS_SECONDS = 900.0
"""How long the data laws may take over the built models."""
PILOT_MEMORY = '2GB'
"""The memory the DuckDB of a pilot, of the models built over the twin and of the tests may use."""
MAX_SEED = 2**63 - 1
AGGREGATES = ('sum', 'avg', 'count', 'distinct')

_TARGET = re.compile(
    r'^\s*(?:(sum|avg|count|distinct)\s*\(\s*([^()=]+?)\s*\)|([^()=]+?))\s*(?:=\s*(\S+))?\s*$', re.IGNORECASE
)
_NUMERIC = re.compile(
    r'^(?:U?(?:TINY|SMALL|BIG|HUGE)?INT(?:EGER)?|DECIMAL|DOUBLE|FLOAT|REAL|NUMERIC)\b', re.IGNORECASE
)


@dataclass
class Target:
    """One number the twin is asked to reproduce."""

    text: str
    """The target as given: ``orders.amount=125000``."""
    ref: str
    aggregate: str
    """``sum``, ``avg``, ``count`` or ``distinct``; ``auto`` until the column's type is known."""
    value: float
    node: Node | None = None
    column: str | None = None
    """The column, or None for the rows of the relation."""
    source: str = 'given'
    """``given`` or ``warehouse``."""

    @property
    def label(self) -> str:
        what = self.ref
        if self.column is None:
            return f'count({what})'
        return what if self.aggregate in ('auto', 'sum') else f'{self.aggregate}({what})'


def parse_target(text: str) -> tuple[str, str, float | None]:
    """The aggregate, the reference and the value of ``agg(ref)=value`` or ``ref=value``; the
    value is None for a bare ``ref``, which ``--like-warehouse`` reads from the warehouse."""
    matched = _TARGET.match(text)
    if matched is None:
        raise QueryError(
            f'a target is written relation.column=value, such as orders.amount=125000; got {text!r}'
        )
    aggregate = (matched.group(1) or 'auto').lower()
    ref = (matched.group(2) or matched.group(3)).strip()
    if matched.group(4) is None:
        return aggregate, ref, None
    try:
        value = float(matched.group(4).replace('_', ''))
    except ValueError:
        raise QueryError(f'the value of target {text!r} is not a number') from None
    if not value > 0 or value == float('inf'):
        raise QueryError(f'the value of target {text!r} is not a number above 0')
    return aggregate, ref, value


@dataclass
class TargetResult:
    label: str
    aggregate: str
    requested: float
    achieved: float | None
    tolerance: float
    source: str = 'given'
    """``given`` or ``warehouse``."""

    @property
    def error(self) -> float | None:
        if self.achieved is None:
            return None
        return self.achieved / self.requested - 1.0

    @property
    def met(self) -> bool:
        return self.error is not None and abs(self.error) <= self.tolerance

    def to_dict(self) -> dict[str, Any]:
        return {
            'target': self.label,
            'aggregate': self.aggregate,
            'requested': self.requested,
            'achieved': self.achieved,
            'error': None if self.error is None else round(self.error, 6),
            'met': self.met,
            'source': self.source,
        }


@dataclass
class CheckResult:
    """One thing the twin was checked for."""

    kind: str
    where: str
    detail: str
    violations: int
    origin: str
    """``generator`` (the Rust core, on the drawn columns), ``test`` (a dbt test, run on the models
    built over the twin) or ``law`` (a data law, checked on them)."""
    note: str | None = None
    checked: bool = True
    """False when the check could not be made (a test of a kind Konstruct does not run, a law over
    a relation it cannot read, SQL that failed): it neither held nor broke."""

    @property
    def holds(self) -> bool:
        return self.checked and self.violations == 0

    @property
    def broken(self) -> bool:
        return self.checked and self.violations > 0

    def to_dict(self) -> dict[str, Any]:
        return {
            'kind': self.kind,
            'where': self.where,
            'detail': self.detail,
            'violations': self.violations,
            'holds': self.holds,
            'checked': self.checked,
            'origin': self.origin,
            **({'note': self.note} if self.note else {}),
        }


@dataclass
class Basis:
    """What a twin was drawn from: the schema and the plan document (whose seed is the twin's) and
    the parameters the calibration found. The same plan with the same parameters and another seed
    is another independent twin of the same data."""

    schema: Schema
    plan: str
    theta: list[float]
    found: dict[str, Any]


@dataclass
class Twin:
    """The result of making a twin."""

    FORMAT_VERSION = FORMAT_VERSION

    path: str
    format: str
    seed: int
    rows: dict[str, int] = field(default_factory=dict)
    targets: list[TargetResult] = field(default_factory=list)
    checks: list[CheckResult] = field(default_factory=list)
    models: dict[str, int] = field(default_factory=dict)
    """Rows of each model built over the twin (``--run``)."""
    built: str | None = None
    calibration: dict[str, Any] = field(default_factory=dict)
    privacy: dict[str, Any] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    seconds: dict[str, float] = field(default_factory=dict)
    columns: dict[str, list[tuple[str, str, str | None]]] = field(default_factory=dict)
    """Each table's columns: name, type and why it is drawn so."""
    basis: Basis | None = field(default=None, repr=False, compare=False)
    """What the twin was drawn from, for :mod:`konstruct.analysis.simulate`; not in the document."""

    @property
    def total_rows(self) -> int:
        return sum(self.rows.values())

    @property
    def failed(self) -> list[CheckResult]:
        """The checks that were made and broke."""
        return [c for c in self.checks if c.broken]

    @property
    def unchecked(self) -> list[CheckResult]:
        """The checks that could not be made."""
        return [c for c in self.checks if not c.checked]

    @property
    def met(self) -> bool:
        return all(t.met for t in self.targets) and not self.failed

    def to_dict(self) -> dict[str, Any]:
        return {
            'twin': self.path,
            'format': self.format,
            'seed': self.seed,
            'rows': dict(self.rows),
            'total_rows': self.total_rows,
            'targets': [t.to_dict() for t in self.targets],
            'checks': [c.to_dict() for c in self.checks],
            'totals': {
                'checks': len(self.checks),
                'held': sum(1 for c in self.checks if c.holds),
                'broken': len(self.failed),
                'not_checked': len(self.unchecked),
                'targets': len(self.targets),
                'targets_met': sum(1 for t in self.targets if t.met),
            },
            'models': dict(self.models),
            'built': self.built,
            'calibration': self.calibration,
            'privacy': self.privacy,
            'notes': list(self.notes),
            'seconds': {k: round(v, 3) for k, v in self.seconds.items()},
            'columns': {
                t: [{'name': n, 'type': ty, **({'note': why} if why else {})} for n, ty, why in cols]
                for t, cols in self.columns.items()
            },
        }

    def text(self, style: Any = None) -> str:
        from konstruct.interfaces.render import show, twin_lines

        return show(twin_lines, self, style)

    def __str__(self) -> str:
        return self.text()


# Finding the project's SQL


def queries_of(
    graph: Graph,
    root: Path,
    *,
    compiled: bool = True,
    tick: Callable[[], object] | None = None,
    dialect: str = 'duckdb',
) -> dict[str, Any]:
    """The SQL of every relation the project builds that Konstruct can read, by relation key: a dbt
    model rendered by Konstruct's sandbox (or, with ``compiled``, from a compiled manifest, which
    dbt wrote after running the project's macros and may hold what they read from a warehouse), and
    a table a SQL file or an Airflow SQL task creates."""
    from konstruct.analysis.diff import Context
    from konstruct.analysis.seeds import _UNRENDERED
    from konstruct.analysis.verify import Candidate, candidates
    from konstruct.core.sql import PLACEHOLDER

    found: dict[str, Candidate] = {}
    for candidate in candidates(graph, root, tick=tick, dialect=dialect):
        if candidate.node.relation and (compiled or candidate.node.kind != 'model'):
            found[candidate.node.relation] = candidate
    context: Context | None = None
    for node in sorted(graph.relations(), key=lambda n: n.id):
        if tick is not None:
            tick()
        if node.kind not in ('model', 'snapshot') or not node.relation or node.relation in found:
            continue
        if not node.path or not node.path.endswith('.sql'):
            continue
        try:
            text = (root / node.path).read_text(encoding='utf-8')
            context = context or Context(graph, root)
            sql, catalog, schema = context.model_sql(node, text)
        except Exception:
            continue
        if PLACEHOLDER in sql or _UNRENDERED.search(sql):
            continue
        found[node.relation] = Candidate(node, sql, catalog, schema)
    return found


def _dialect(graph: Graph) -> str:
    dialect = graph.meta.get('dialect')
    return dialect if isinstance(dialect, str) and dialect else 'duckdb'


class _Composed:
    """A relation's query composed down to the source tables, ready to run over a twin."""

    def __init__(self, graph: Graph, found: dict[str, Any], key: str) -> None:
        from konstruct.analysis.why import _Composer

        self.key = key
        self.composer = _Composer(graph, found, _dialect(graph), 'duckdb')
        self.tree = self.composer.query(found[key])
        index = {f'__kp_src{i}': source for source, i in self.composer.sources.items()}
        self.index = index
        self.sources = sorted(index.values())
        self.names = {c.name.lower() for c in self.tree.find_all(exp.Column)}
        self.filtered: set[str] = set()
        for scope in self.tree.find_all(exp.Where, exp.Case, exp.If, exp.Having):
            self.filtered |= {c.name.lower() for c in scope.find_all(exp.Column)}

    def sql(self, names: Mapping[str, str]) -> str:
        """The query with each source table named as ``names`` (a quoted SQL name) gives it."""
        tree = self.tree.copy()
        for table in list(tree.find_all(exp.Table)):
            source = self.index.get(table.name) if not table.db else None
            if source is None:
                continue
            if source not in names:
                raise QueryError(f'{self.key} reads {source}, which the twin does not make')
            alias = table.alias or table.name
            table.replace(exp.alias_(exp.to_table(names[source]), alias, table=True))
        return str(tree.sql(dialect='duckdb'))


# The sandbox the twin's SQL runs in


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _literal(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


class _Bounded:
    """A connection whose every statement has its own deadline, and whose statements together have a
    budget: the data laws catch an error for each model, so one deadline for all of them would end
    with the first statement it stopped."""

    def __init__(self, con: Any, seconds: float, budget: float) -> None:
        self._con = con
        self._seconds = seconds
        self._end = time.monotonic() + budget

    def execute(self, *args: Any, **kwargs: Any) -> Any:
        left = self._end - time.monotonic()
        if left <= 0:
            raise QueryError('the data laws used their time and the rest are not checked')
        seconds = min(self._seconds, left)
        started = time.monotonic()
        with _deadline(self._con, seconds):
            cursor = self._con.execute(*args, **kwargs)
        return _Streamed(self._con, cursor, seconds, started)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._con, name)


class _Streamed:
    """A result whose fetch has the rest of its statement's deadline: DuckDB streams, so a query
    whose first rows are cheap does its work in the fetch, after ``execute`` has returned."""

    def __init__(self, con: Any, cursor: Any, seconds: float, started: float) -> None:
        self._con = con
        self._cursor = cursor
        self._seconds = seconds
        self._started = started

    def _fetch(self, name: str, *args: Any) -> Any:
        left = max(self._seconds - (time.monotonic() - self._started), 0.001)
        with _deadline(self._con, left):
            return getattr(self._cursor, name)(*args)

    def fetchall(self) -> Any:
        return self._fetch('fetchall')

    def fetchone(self) -> Any:
        return self._fetch('fetchone')

    def fetchmany(self, size: int = 1) -> Any:
        return self._fetch('fetchmany', size)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._cursor, name)


def _limit(con: Any) -> None:
    """Cap the memory of ``con``; set before the configuration is locked."""
    con.execute(f"SET memory_limit = '{PILOT_MEMORY}'")


def _load(con: Any, data: Any, tables: Sequence[SourceTable], directory: Path) -> dict[str, str]:
    """Write the drawn tables as CSV and load them into ``con``, a connection of ours that reads
    only those files; returns the SQL name of each source table, by relation key."""
    paths = data.write_csv(str(directory))
    names: dict[str, str] = {}
    for index, table in enumerate(tables):
        schema, _, name = table.name.partition('.')
        con.execute(f'CREATE SCHEMA IF NOT EXISTS {_quote(schema)}')
        columns = ', '.join(f'{_quote(n)} {t}' for n, t in data.columns(index))
        qualified = f'{_quote(schema)}.{_quote(name)}'
        con.execute(f'CREATE TABLE {qualified} ({columns})')
        con.execute(f'COPY {qualified} FROM {_literal(paths[index])} (FORMAT csv, HEADER true)')
        names[table.key] = qualified
    return names


class _Pilot:
    """A twin loaded into an in-memory DuckDB that is then locked, for measuring a target."""

    def __init__(self, data: Any, schema: Schema, scratch: Path) -> None:
        import duckdb

        from konstruct.analysis.verify import _sandbox

        self.con = duckdb.connect()
        _limit(self.con)
        directory = Path(tempfile.mkdtemp(dir=scratch))
        try:
            self.names = _load(self.con, data, schema.tables, directory)
        finally:
            shutil.rmtree(directory, ignore_errors=True)
        _sandbox(self.con)

    def scalar(self, sql: str, what: str = 'a target') -> float | None:
        with _within(self.con, what):
            row = self.con.execute(sql).fetchone()
        value = row[0] if row else None
        return None if value is None else float(value)

    def close(self) -> None:
        self.con.close()


@dataclass
class _Measure:
    """How one target is measured: the SQL over the twin's source names, once its type is known."""

    target: Target
    source: _Composed | None
    table: SourceTable | None
    kind: str = 'sum'

    def inner(self, names: Mapping[str, str]) -> str:
        if self.source is not None:
            return f'({self.source.sql(names)}) AS t'
        assert self.table is not None
        return f'{names[self.table.key]} AS t'

    def type_sql(self, names: Mapping[str, str]) -> str:
        return f'SELECT typeof(t.{_quote(self.target.column or "")}) FROM {self.inner(names)} LIMIT 1'

    def sql(self, names: Mapping[str, str]) -> str:
        column = self.target.column
        inner = self.inner(names)
        if column is None:
            return f'SELECT count(*) FROM {inner}'
        field_ = f't.{_quote(column)}'
        match self.kind:
            case 'sum':
                return f'SELECT sum({field_}) FROM {inner}'
            case 'avg':
                return f'SELECT avg({field_}) FROM {inner}'
            case 'count':
                return f'SELECT count({field_}) FROM {inner}'
            case _:
                return f'SELECT count(DISTINCT {field_}) FROM {inner}'

    @property
    def extensive(self) -> bool:
        return self.kind != 'avg'


# Resolving the targets


def resolve_targets(
    graph: Graph,
    texts: Sequence[str],
    found: dict[str, Any],
    schema: Schema,
    reader: Callable[[str, str | None, str], float] | None = None,
) -> tuple[list[Target], list[_Measure]]:
    targets: list[Target] = []
    measures: list[_Measure] = []
    for text in texts:
        aggregate, ref, value = parse_target(text)
        node = resolve_one(graph, ref)
        relation = graph.parent_of(node) if node.kind == 'column' else node
        if relation is None or relation.kind not in RELATION_KINDS or not relation.relation:
            raise QueryError(f'target {text!r} names {ref}, which is not a table, model or column')
        column = node.name if node.kind == 'column' else None
        if column is None and aggregate not in ('auto', 'count'):
            raise QueryError(f'target {text!r}: {aggregate} needs a column, as in {aggregate}({ref}.column)')
        source = 'given'
        if value is None:
            if reader is None:
                raise QueryError(
                    f'target {text!r} has no value; write {text}=VALUE, or give --like-warehouse to read it'
                )
            value = reader(relation.relation, column, aggregate)
            source = 'warehouse'
        target = Target(text, ref, aggregate, value, relation, column, source)
        source_table = schema.table(relation.relation)
        if source_table is not None:
            measure = _Measure(target, None, source_table)
        elif relation.relation in found:
            try:
                measure = _Measure(target, _Composed(graph, found, relation.relation), None)
            except QueryError:
                raise
            except Exception as error:
                raise QueryError(
                    f'target {text!r}: {ref} cannot be composed down to source tables: {error}'
                ) from error
        else:
            raise QueryError(
                f'target {text!r}: Konstruct cannot read the SQL that builds {ref}, so it cannot measure it'
            )
        if measure.source is not None:
            missing = [s for s in measure.source.sources if schema.table(s) is None]
            if missing:
                raise QueryError(f'target {text!r}: {ref} reads {missing[0]}, which the twin does not make')
        targets.append(target)
        measures.append(measure)
    return targets, measures


def _settle_kinds(measures: Sequence[_Measure], pilot: _Pilot) -> None:
    """Fix each ``auto`` aggregate: a number is summed, anything else counted by distinct values."""
    for m in measures:
        wanted = m.target.aggregate
        if m.target.column is None:
            m.kind = 'count'
            continue
        if wanted != 'auto':
            m.kind = wanted
            continue
        with _within(pilot.con, f'finding the type of target {m.target.label}'):
            row = pilot.con.execute(m.type_sql(pilot.names)).fetchone()
        m.kind = 'sum' if row and _NUMERIC.match(str(row[0])) else 'distinct'
        m.target.aggregate = m.kind


# The calibration


class _Calibration:
    def __init__(
        self,
        plan: Any,
        schema: Schema,
        measures: Sequence[_Measure],
        scratch: Path,
        scale: float,
        cap: int = PILOT_ROWS,
    ) -> None:
        self.plan = plan
        self.schema = schema
        self.measures = measures
        self.scratch = scratch
        self.scale = scale
        self.cap = cap
        self.params = plan.params()
        self.evaluations = 0

    def measure(self, theta: Sequence[float], scale: float) -> list[float]:
        # A row parameter may be many times its start, so whatever the scale asked, it is lowered
        # until the draw has at most ``cap`` rows (PILOT_ROWS for a pilot, and for a measurement of
        # the whole twin, the rows that twin may have) and MAX_CELLS values.
        counts = self.plan.row_counts(list(theta), 1.0)
        drawn = sum(counts)
        cells = sum(n * len(t.columns) for n, t in zip(counts, self.schema.tables, strict=True))
        scale = min(scale, 1.0, self.cap / max(1, drawn), MAX_CELLS / max(1, cells))
        data = self.plan.generate(list(theta), scale)
        pilot = _Pilot(data, self.schema, self.scratch)
        self.evaluations += 1
        try:
            _settle_kinds(self.measures, pilot)
            values = []
            for m in self.measures:
                value = pilot.scalar(m.sql(pilot.names), f'measuring target {m.target.label}') or 0.0
                values.append(value / scale if m.extensive else value)
            return values
        finally:
            pilot.close()

    def stiffness(self, index: int, measures: Sequence[_Measure]) -> float:
        """What it costs to move a parameter: the row count of a table is cheap to move only for
        a target that counts that table's entity (``customers`` and ``raw_customers``), because the
        rows of the other tables then change what the data is; a shift costs one, a weight four."""
        _name, kind, position, _low, _high = self.params[index]
        if kind == 'shift':
            return 1.0
        if kind == 'weight':
            return 4.0
        from konstruct.analysis.twin_plan import _singular, _table_word

        word = _table_word(self.schema.tables[position].key)
        for m in measures:
            if m.target.node is None:
                continue
            wanted = _table_word(m.target.node.relation or '')
            counts = m.target.column is None or m.kind in ('count', 'distinct')
            if counts and (
                word in (wanted, _singular(wanted)) or _singular(word) in (wanted, _singular(wanted))
            ):
                return 1.0
        return 20.0

    def active(self, measures: Sequence[_Measure]) -> list[int]:
        """The parameters a target can feel: the rows of each table it reads, the means of the
        measures whose names its SQL mentions, and the weights of the categories it filters on."""
        tables: set[str] = set()
        names: set[str] = set()
        filtered: set[str] = set()
        for m in measures:
            if m.source is not None:
                tables |= set(m.source.sources)
                names |= m.source.names
                filtered |= m.source.filtered
            elif m.table is not None:
                tables.add(m.table.key)
                if m.target.column:
                    names.add(m.target.column.lower())
        wanted = []
        for index, (name, kind, position, _low, _high) in enumerate(self.params):
            table = self.schema.tables[position]
            if table.key not in tables:
                continue
            if kind == 'rows':
                wanted.append(index)
                continue
            column = name[name.index('[') + 1 : -1][len(table.name) + 1 :].split('=')[0].lower()
            if (kind == 'shift' and column in names) or (kind == 'weight' and column in filtered):
                wanted.append(index)
        return wanted


def calibrate(
    plan: Any,
    schema: Schema,
    measures: Sequence[_Measure],
    scratch: Path,
    *,
    tolerance: float,
    scale: float,
    theta: list[float] | None = None,
    max_iterations: int = 12,
    cap: int = PILOT_ROWS,
) -> tuple[list[float], dict[str, Any]]:
    """Solve for the parameters that make every target come out; returns them and what it took.
    No draw has more than ``cap`` rows."""
    started = time.perf_counter()
    cal = _Calibration(plan, schema, measures, scratch, scale, cap)
    full = list(theta or [1.0] * len(cal.params))
    active = cal.active(measures)
    if not active:
        raise QueryError(
            'no parameter of the twin can move these targets: the SQL reads no source column the plan draws'
        )
    calls = 0

    def oracle(values: list[float]) -> list[float]:
        nonlocal calls
        calls += 1
        trial = list(full)
        for index, value in zip(active, values, strict=True):
            trial[index] = value
        return cal.measure(trial, scale)

    start = [full[i] for i in active]
    stiffness = [cal.stiffness(i, measures) for i in active]
    low = [cal.params[i][3] for i in active]
    high = [cal.params[i][4] for i in active]
    goals = [m.target.value for m in measures]
    try:
        solved, _values, _errors, iterations, evaluations, converged = _core.twin_solve(
            oracle, start, (low, high), goals, tolerance, max_iterations, stiffness
        )
    except ValueError as error:
        raise QueryError(f'the targets cannot be solved: {error}') from error
    for index, value in zip(active, solved, strict=True):
        full[index] = value
    return full, {
        'iterations': iterations,
        'evaluations': evaluations,
        'converged': converged,
        'pilot_scale': scale,
        'parameters': [cal.params[i][0] for i in active],
        'seconds': round(time.perf_counter() - started, 3),
    }


# Writing the twin


MARK = 'konstruct_twin'
"""The schema a twin's DuckDB file carries, so that only a twin is ever overwritten."""
MARKER = '.konstruct-twin'
"""The file a twin's directory (Parquet files, or the models built over a twin) carries, for the same."""


def _refuse_link(path: Path) -> None:
    """A twin is never written through a link, whether it leads to a file or leads nowhere."""
    if path.is_symlink() or path.parent.is_symlink():
        raise QueryError(f'{path} is, or is in, a symbolic link; give a path of your own')


def _guard(path: Path, overwrite: bool) -> None:
    """Refuse to write over anything but an earlier twin, and then only when asked."""
    _refuse_link(path)
    if not path.exists():
        return
    if path.is_dir():
        raise QueryError(f'{path} is a directory; give a file for a DuckDB twin, or --format parquet')
    if not overwrite:
        raise QueryError(f'{path} exists; give --force to replace it if it is a twin')
    import duckdb

    try:
        con = duckdb.connect(str(path), read_only=True)
    except duckdb.Error:
        raise QueryError(f'{path} is not a twin Konstruct made, and is not replaced') from None
    try:
        marked = con.execute(
            'SELECT count(*) FROM information_schema.schemata WHERE schema_name = ?', [MARK]
        ).fetchone()
    finally:
        con.close()
    if not marked or not marked[0]:
        raise QueryError(f'{path} is not a twin Konstruct made, and is not replaced')
    path.unlink()
    path.with_name(path.name + '.wal').unlink(missing_ok=True)


def _ours(folder: Path) -> bool:
    """Whether the current user owns ``folder``: in a directory someone else made, that person can
    put a link or swap a file between a check and a write."""
    getuid = getattr(os, 'getuid', None)
    return getuid is None or folder.stat().st_uid == getuid()


def _marked(folder: Path) -> bool:
    """Whether ``folder`` carries the mark: a file of its own, not a link or a second name for a
    file, which a repository could ship to have Konstruct write over whatever it names."""
    try:
        found = os.lstat(folder / MARKER)
    except OSError:
        return False
    # One name only: a second hard link to the file would be written through.
    return stat.S_ISREG(found.st_mode) and found.st_nlink == 1


def _guard_directory(folder: Path, overwrite: bool) -> None:
    """The same for a directory: empty or absent, or one an earlier twin marked and ``--force``."""
    _refuse_link(folder)
    if not folder.exists():
        return
    if not folder.is_dir():
        raise QueryError(f'{folder} is a file; give a directory for --format parquet')
    if not _ours(folder):
        raise QueryError(f'{folder} belongs to another user, and is not written into')
    if not any(folder.iterdir()):
        return
    if not _marked(folder):
        raise QueryError(f'{folder} is not empty and is not a twin Konstruct made, and is not written into')
    if not overwrite:
        raise QueryError(f'{folder} holds a twin; give --force to replace it')


def _mark(folder: Path, files: Mapping[str, str], basis: tuple[str, Sequence[float]] | None = None) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    from konstruct import __version__

    document: dict[str, Any] = {'konstruct': __version__, 'files': files}
    if basis is not None:
        document['plan'], document['theta'] = basis[0], list(basis[1])
    text = json.dumps(document, indent=2) + '\n'
    # The old mark is removed (a link itself, not what it names) and the new one created, never
    # opened over: O_EXCL and O_NOFOLLOW make a name put there meanwhile an error.
    marker = folder / MARKER
    if os.path.lexists(marker):
        marker.unlink()
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0)
    try:
        descriptor = os.open(marker, flags, 0o600)
    except OSError as error:
        raise QueryError(
            f'{folder / MARKER} cannot be written as a file of its own: {error.strerror}'
        ) from error
    with os.fdopen(descriptor, 'w') as handle:
        handle.write(text)


def _file_name(index: int, table: SourceTable) -> str:
    """The file of a table of a Parquet twin: its position and its name with only letters, digits and
    underscores, because a name read from a project's SQL is never a path."""
    return f'{index:03}_{re.sub(r"[^A-Za-z0-9_]+", "_", table.name).strip("_") or "table"}.parquet'


def _write_duckdb(
    data: Any,
    schema: Schema,
    path: Path,
    seed: int,
    scratch: Path,
    basis: tuple[str, Sequence[float]] | None = None,
) -> None:
    import duckdb

    path.parent.mkdir(parents=True, exist_ok=True)
    # Built beside the destination and moved over it, so that a link left at the destination is
    # replaced and never written through.
    built = scratch / 'twin.duckdb'
    con = duckdb.connect(str(built))
    directory = Path(tempfile.mkdtemp(dir=scratch))
    try:
        _load(con, data, schema.tables, directory)
        con.execute(f'CREATE SCHEMA {MARK}')
        con.execute(f'CREATE TABLE {MARK}.info (key VARCHAR, value VARCHAR)')
        from konstruct import __version__

        con.execute(
            f'INSERT INTO {MARK}.info VALUES (?, ?), (?, ?)', ['seed', str(seed), 'konstruct', __version__]
        )
        if basis is not None:
            con.execute(
                f'INSERT INTO {MARK}.info VALUES (?, ?), (?, ?)',
                ['plan', basis[0], 'theta', json.dumps(list(basis[1]))],
            )
    finally:
        shutil.rmtree(directory, ignore_errors=True)
        con.close()
    path.with_name(path.name + '.wal').unlink(missing_ok=True)
    built.replace(path)


def _write_parquet(
    data: Any,
    schema: Schema,
    folder: Path,
    scratch: Path,
    basis: tuple[str, Sequence[float]] | None = None,
) -> None:
    import duckdb

    folder.mkdir(parents=True, exist_ok=True)
    files = {table.name: _file_name(index, table) for index, table in enumerate(schema.tables)}
    con = duckdb.connect()
    directory = Path(tempfile.mkdtemp(dir=scratch))
    try:
        names = _load(con, data, schema.tables, directory)
        for table in schema.tables:
            written = directory / files[table.name]
            con.execute(f'COPY {names[table.key]} TO {_literal(str(written))} (FORMAT parquet)')
        # An earlier file, or a link in its place, is removed (a link itself, not what it names),
        # and each new one is moved in, so nothing is written through a name the folder holds.
        for old in folder.glob('*.parquet'):
            if not old.is_dir() or old.is_symlink():
                old.unlink()
        for name in files.values():
            (directory / name).replace(folder / name)
        _mark(folder, files, basis)
    finally:
        shutil.rmtree(directory, ignore_errors=True)
        con.close()


def _built_directory(out: Path, overwrite: bool) -> Path:
    """Where the models built over the twin at ``out`` go: a directory beside it that is its own,
    made here (in a directory of ours, renamed into place) or marked by an earlier twin, owned by
    the current user and replaced only with ``overwrite``, and never one that holds anything else."""
    folder = out.parent / f'{out.name}.built'
    _guard_directory(folder, overwrite)
    if folder.exists():
        _mark(folder, {})
        return folder
    fresh = Path(tempfile.mkdtemp(prefix='konstruct-twin-built-', dir=out.parent))
    try:
        _mark(fresh, {})
        fresh.rename(folder)
    except OSError as error:
        # Something took the name between the check and the move.
        shutil.rmtree(fresh, ignore_errors=True)
        raise QueryError(
            f'{folder} cannot be made as a directory of built models: {error.strerror}'
        ) from error
    except BaseException:
        shutil.rmtree(fresh, ignore_errors=True)
        raise
    return folder


def _built_name(schema: Schema) -> str:
    """The file of the built models. DuckDB names a database after its file, and the data laws find
    a relation by that name, so it is the project's catalog when that is a plain name, and else
    ``twin``: a catalog read from SQL is never a path."""
    first = schema.tables[0].key if schema.tables else ''
    catalog = first.split('.')[0] if first.count('.') >= 2 else 'twin'
    return catalog if re.fullmatch(r'[A-Za-z0-9_-]{1,64}', catalog) else 'twin'


# Building the models over the twin


def _relation_parts(key: str) -> tuple[str, str]:
    parts = key.split('.')
    return (parts[-2], parts[-1]) if len(parts) > 1 else ('main', parts[0])


def build_models(
    twin_path: Path,
    built_path: Path,
    schema: Schema,
    found: dict[str, Any],
    graph: Graph,
    scratch: Path,
) -> tuple[dict[str, int], list[str]]:
    """Copy the twin's tables and build every model the project's SQL gives over them, as tables,
    into a new DuckDB file, all in a locked DuckDB that can write to that one file and read the
    twin. The file is built in ``scratch``, a directory made for this run, and moved to
    ``built_path`` when it is complete, so nothing is written in a directory someone else could
    have put a link in. Returns each model's rows and what could not be built."""
    import duckdb

    from konstruct.analysis.verify import _lock, _sandbox

    if not _marked(built_path.parent):
        raise QueryError(f'{built_path.parent} is not a directory of built models Konstruct made')
    building = scratch / built_path.name
    con = duckdb.connect()
    _limit(con)
    # The checkpoint file is the one DuckDB opens when it closes a file it wrote.
    _sandbox(con, [twin_path, building, Path(f'{building}.wal.checkpoint')])
    con.execute(f'ATTACH {_literal(str(twin_path))} AS twin (READ_ONLY)')
    con.execute(f'ATTACH {_literal(str(building))} AS built')
    _lock(con)
    notes: list[str] = []
    rows: dict[str, int] = {}
    try:
        names = {
            t.key: f'twin.{_quote(t.name.split(".")[0])}.{_quote(t.name.split(".")[1])}'
            for t in schema.tables
        }
        for table in schema.tables:
            s, n = table.name.split('.')
            con.execute(f'CREATE SCHEMA IF NOT EXISTS built.{_quote(s)}')
            con.execute(f'CREATE TABLE built.{_quote(s)}.{_quote(n)} AS SELECT * FROM {names[table.key]}')
        for key in sorted(found):
            label = graph.label(found[key].node)
            try:
                composed = _Composed(graph, found, key)
                s, n = _relation_parts(key)
                con.execute(f'CREATE SCHEMA IF NOT EXISTS built.{_quote(s)}')
                with _within(con, f'building {label}'):
                    con.execute(f'CREATE TABLE built.{_quote(s)}.{_quote(n)} AS {composed.sql(names)}')
                count = con.execute(f'SELECT count(*) FROM built.{_quote(s)}.{_quote(n)}').fetchone()
                rows[label] = int(count[0]) if count else 0
            except Exception as error:
                notes.append(f'{label} was not built: {str(error).strip().splitlines()[0][:160]}')
    finally:
        con.close()
    # Whatever stands at the destination, a link or a file, is replaced, not written through.
    for old in (built_path, built_path.with_name(built_path.name + '.wal')):
        if os.path.lexists(old):
            old.unlink()
    building.replace(built_path)
    return rows, notes


# dbt's tests, run over the built models


def _test_sql(
    test: Any, relation: str, column: str | None, database: str, parents: Mapping[str, str]
) -> str | None:
    """The SQL that counts the rows breaking ``test``, or None for a test this does not run."""
    s, n = _relation_parts(relation)
    table = f'{_quote(database)}.{_quote(s)}.{_quote(n)}'
    col = _quote(column) if column else None
    kwargs = test.kwargs
    match test.short:
        case 'not_null' if col:
            return f'SELECT count(*) FROM {table} WHERE {col} IS NULL'
        case 'unique' if col:
            return f'SELECT count(*) FROM (SELECT {col} FROM {table} WHERE {col} IS NOT NULL GROUP BY {col} HAVING count(*) > 1)'
        case 'accepted_values' if col:
            values = kwargs.get('values')
            if not isinstance(values, list) or not values:
                return None
            listed = ', '.join(_literal(str(v)) for v in values)
            return f'SELECT count(*) FROM {table} WHERE {col} IS NOT NULL AND CAST({col} AS VARCHAR) NOT IN ({listed})'
        case 'relationships' if col:
            target = parents.get(re.sub(r'\s+', '', str(kwargs.get('to', ''))))
            field_ = kwargs.get('field')
            if target is None or not isinstance(field_, str):
                return None
            ts, tn = _relation_parts(target)
            return (
                f'SELECT count(*) FROM {table} WHERE {col} IS NOT NULL AND {col} NOT IN '
                f'(SELECT {_quote(field_)} FROM {_quote(database)}.{_quote(ts)}.{_quote(tn)} WHERE {_quote(field_)} IS NOT NULL)'
            )
        case 'accepted_range' if col:
            low, high = kwargs.get('min_value'), kwargs.get('max_value')
            conditions = []
            if isinstance(low, (int, float)) and not isinstance(low, bool):
                conditions.append(f'{col} < {low}')
            if isinstance(high, (int, float)) and not isinstance(high, bool):
                conditions.append(f'{col} > {high}')
            return f'SELECT count(*) FROM {table} WHERE {" OR ".join(conditions)}' if conditions else None
    return None


def run_tests(graph: Graph, root: Path, built_path: Path) -> list[CheckResult]:
    """Run the dbt generic tests the project declares, over the built models and the twin."""
    from konstruct.analysis.twin_plan import _declarations
    from konstruct.analysis.verify import DuckDBEngine

    owners: dict[tuple[str, str], Node] = {}
    for rel in graph.relations():
        if rel.kind in ('model', 'seed', 'snapshot', 'source'):
            owners[(rel.kind, str(rel.attrs.get('dbt_name') or rel.name))] = rel
    by_name = {name: rel.relation or '' for (_, name), rel in owners.items()}
    parents = {f"ref('{name}')": rel for name, rel in by_name.items()} | {
        f'ref("{name}")': rel for name, rel in by_name.items()
    }
    engine = DuckDBEngine(built_path, memory_limit=PILOT_MEMORY)
    results: list[CheckResult] = []
    try:
        for test in _declarations(root):
            owner = owners.get((test.resource, test.owner)) or owners.get(
                ('source', test.owner.split('.')[-1])
            )
            if owner is None or not owner.relation:
                continue
            where = f'{test.owner}.{test.column}' if test.column else test.owner
            sql = _test_sql(test, owner.relation, test.column, engine.database, parents)
            if sql is None:
                results.append(
                    CheckResult(
                        test.short,
                        where,
                        test.label,
                        0,
                        'test',
                        'not run: Konstruct runs the generic dbt tests unique, not_null, accepted_values, relationships and accepted_range',
                        checked=False,
                    )
                )
                continue
            try:
                with _deadline(engine.con):
                    _, rows = engine.run(sql)
                results.append(CheckResult(test.short, where, test.label, int(rows[0][0] or 0), 'test'))
            except Exception as error:
                results.append(
                    CheckResult(
                        test.short,
                        where,
                        test.label,
                        0,
                        'test',
                        f'did not run: {str(error).strip().splitlines()[0][:120]}',
                        checked=False,
                    )
                )
    finally:
        engine.close()
    return results


def run_laws(graph: Graph, root: Path, built_path: Path) -> list[CheckResult]:
    """Check the data laws the lineage proposes against the built models."""
    from konstruct.analysis import laws
    from konstruct.analysis.verify import DuckDBEngine

    try:
        # The laws rerun the models' SQL: each statement has a deadline, all of them a budget, and
        # the connection a memory limit.
        engine = DuckDBEngine(built_path, memory_limit=PILOT_MEMORY)
        engine.con = _Bounded(engine.con, STATEMENT_SECONDS, LAWS_SECONDS)  # type: ignore[assignment]
        checked = laws.confirm(graph, root, engine)
    except Exception as error:
        return [
            CheckResult(
                'law',
                'laws',
                'the data laws',
                0,
                'law',
                f'not checked: {str(error).strip().splitlines()[0][:140]}',
                checked=False,
            )
        ]
    found = []
    for law in checked.laws:
        broken = 1 if law.status == 'broken' else 0
        note = None if law.status in ('holds', 'broken') else f'{law.status}: {law.note or "not checked"}'
        found.append(
            CheckResult(
                law.kind,
                law.label if not law.column else f'{law.label}.{law.column}',
                law.statement,
                broken,
                'law',
                note,
                checked=law.status in ('holds', 'broken'),
            )
        )
    return found


# The twin


def _validate(rows: int, seed: int, start: str, days: int, tolerance: float, fmt: str) -> None:
    """Refuse a setting that has no twin, with the reason, before anything is planned or written."""
    if fmt not in ('duckdb', 'parquet'):
        raise QueryError(f'--format is duckdb or parquet, not {fmt}')
    if not 1 <= rows <= MAX_ROWS:
        raise QueryError(f'--rows is between 1 and {MAX_ROWS:,}')
    if not 0 <= seed <= MAX_SEED:
        raise QueryError(f'--seed is a whole number between 0 and {MAX_SEED}')
    try:
        if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', start):
            raise ValueError(start)
        first = datetime.date.fromisoformat(start)
    except ValueError:
        raise QueryError(f'--start is a date written YYYY-MM-DD, not {start!r}') from None
    if not 1 <= days <= 365 * 200:
        raise QueryError('--days is between 1 and 73000')
    if (datetime.date(9999, 12, 31) - first).days < days:
        raise QueryError('--start and --days must keep every date within the years 1 to 9999')
    if not 0 < tolerance < 1:
        raise QueryError('--tolerance is a share between 0 and 1, such as 0.005')


def make_twin(
    graph: Graph,
    root: Path,
    ontology: Any,
    out: Path,
    *,
    sensitive: Iterable[str] = (),
    targets: Sequence[str] = (),
    rows: int = 1000,
    row_overrides: Mapping[str, int] | None = None,
    fanout: float = 2.0,
    seed: int = 1,
    start: str = '2024-01-01',
    days: int = 366,
    fmt: str = 'duckdb',
    tolerance: float = 0.005,
    run: bool = False,
    overwrite: bool = False,
    progress: Callable[[str], None] | None = None,
    warehouse: Any = None,
    epsilon: float | None = None,
    clips: Mapping[str, float] | None = None,
) -> Twin:
    """Plan, draw, calibrate, check and write the twin of the project; see the module's text.

    With a ``warehouse`` (an engine of :mod:`konstruct.analysis.verify`), the row counts, shares,
    means and null rates are those of aggregates read from it (:mod:`konstruct.analysis.twin_warehouse`),
    with Laplace noise of budget ``epsilon`` when one is given, and a target written without a value
    takes its value from the warehouse.
    """
    started = time.perf_counter()
    _validate(rows, seed, start, days, tolerance, fmt)
    for name, bound in (clips or {}).items():
        if not 0 < bound < float('inf'):
            raise QueryError(f'--clip {name}={bound:g} is not a finite number above 0')
    say = progress or (lambda _text: None)
    seconds: dict[str, float] = {}
    out = Path(out)
    if run and fmt == 'duckdb':
        _guard_directory(out.parent / f'{out.name}.built', overwrite)
    if fmt == 'duckdb':
        _guard(out, overwrite)
    else:
        _guard_directory(out, overwrite)

    step = time.perf_counter()
    say('planning the schema')
    found = queries_of(graph, root)
    schema = plan_schema(
        graph,
        root,
        ontology,
        sensitive=sensitive,
        # Under --epsilon the values the SQL mentions come from source files only: a compiled
        # manifest may carry values a macro read from the warehouse.
        queries=[
            c.sql for c in (found if epsilon is None else queries_of(graph, root, compiled=False)).values()
        ],
        dialect=_dialect(graph),
        rows=rows,
        fanout=fanout,
        row_overrides=row_overrides,
        profile=epsilon is None,
    )
    if not schema.tables:
        raise QueryError('; '.join(schema.notes) or 'the project reads no source table')
    notes = list(schema.notes)
    privacy: dict[str, Any] = {}
    reader = None
    if warehouse is not None:
        from konstruct.analysis import twin_warehouse as tw

        if epsilon is not None and not 0 < epsilon < float('inf'):
            raise QueryError('--epsilon is a number above 0')
        say('reading aggregates from the warehouse')
        report, more = tw.read_aggregates(
            schema,
            warehouse,
            epsilon=epsilon,
            clips=clips or {},
            fixed_rows=frozenset(row_overrides or {}),
        )
        notes += more + [f'not read: {item}' for item in report.skipped]
        privacy = {
            'read': f'{report.queries} aggregate queries on {len(report.tables)} tables; no row was selected',
            'epsilon': (
                f'{epsilon:g} spent by this run, shared equally by {report.numbers} numbers'
                if epsilon is not None
                else 'none: the aggregates are exact, and one over a single row is that row'
            ),
            'noise': 'Laplace, from the operating system, never recorded; sums clipped in the query'
            if epsilon is not None
            else None,
            'categories': (
                'values the code declares, with noisy counts'
                if epsilon is not None
                else f'values held by at least {MIN_GROUP} rows'
            ),
            'sensitive columns': 'not read; drawn as placeholders',
        }

        def reader(relation: str, column: str | None, aggregate: str) -> float:
            value = tw.real_value(warehouse, relation, column, aggregate)
            if epsilon is not None:
                raise QueryError(
                    'a target read from the warehouse is exact: give its value to calibrate under --epsilon'
                )
            return value
    elif epsilon is not None:
        raise QueryError('--epsilon adds noise to what --like-warehouse reads; add --like-warehouse')
    seconds['plan'] = time.perf_counter() - step

    step = time.perf_counter()
    resolved, measures = resolve_targets(graph, list(targets), found, schema, reader) if targets else ([], [])
    total = sum(t.rows for t in schema.tables)
    if total > MAX_ROWS:
        raise QueryError(f'the plan has {total:,} rows, more than the {MAX_ROWS:,} a twin may have')
    plan_json = _json(schema.plan(seed=seed, start=start, days=days))
    plan = _core.TwinPlan(plan_json)
    theta = [1.0] * len(plan.params())
    calibration: dict[str, Any] = {}
    out.parent.mkdir(parents=True, exist_ok=True)
    scratch = Path(tempfile.mkdtemp(prefix='konstruct-twin-', dir=out.parent))
    try:
        if measures:
            say('calibrating to the targets')
            scale = min(1.0, PILOT_ROWS / total)
            theta, calibration = calibrate(
                plan, schema, measures, scratch, tolerance=tolerance / 2, scale=scale
            )
        seconds['calibrate'] = time.perf_counter() - step

        step = time.perf_counter()
        say('drawing the twin')
        counts = dict(zip((t.name for t in schema.tables), plan.row_counts(theta), strict=True))
        if sum(counts.values()) > MAX_ROWS:
            raise QueryError(
                f'the calibrated twin would have {sum(counts.values()):,} rows, more than a twin may'
            )
        cells = sum(
            count * len(table.columns) for count, table in zip(counts.values(), schema.tables, strict=True)
        )
        if cells > MAX_CELLS:
            raise QueryError(f'the calibrated twin would have {cells:,} values, more than a twin may')
        data = plan.generate(theta)
        seconds['generate'] = time.perf_counter() - step
        step = time.perf_counter()
        checks = [
            CheckResult(kind, f'{table}.{column}' if column else table, detail, int(bad), 'generator')
            for kind, table, column, detail, bad in data.check()
        ]
        seconds['check'] = time.perf_counter() - step

        step = time.perf_counter()
        say('writing the twin')
        if fmt == 'duckdb':
            _write_duckdb(data, schema, out, seed, scratch, (plan_json, theta))
            twin_path = out
        else:
            _write_parquet(data, schema, out, scratch, (plan_json, theta))
            twin_path = out
        seconds['write'] = time.perf_counter() - step
        result = Twin(
            str(out), fmt, seed, dict(data.rows()), checks=checks, calibration=calibration, privacy=privacy
        )
        result.notes = notes
        result.columns = {
            t.name: [(c.name, data.columns(i)[j][1], c.note) for j, c in enumerate(t.columns)]
            for i, t in enumerate(schema.tables)
        }

        step = time.perf_counter()
        if measures:
            say('measuring the targets on the twin')
            achieved = _measure_twin(data, schema, measures, scratch, twin_path if fmt == 'duckdb' else None)
            if _short(resolved, achieved, tolerance) and sum(counts.values()) <= REFINE_ROWS:
                say('refining on the whole twin')
                theta, again = calibrate(
                    plan,
                    schema,
                    measures,
                    scratch,
                    tolerance=tolerance / 2,
                    scale=1.0,
                    theta=theta,
                    max_iterations=3,
                    cap=REFINE_ROWS,
                )
                calibration['refined'] = {
                    'evaluations': again['evaluations'],
                    'iterations': again['iterations'],
                }
                data = plan.generate(theta)
                result.rows = dict(data.rows())
                result.checks = [
                    CheckResult(k, f'{t}.{c}' if c else t, d, int(b), 'generator')
                    for k, t, c, d, b in data.check()
                ]
                if fmt == 'duckdb':
                    _write_duckdb(data, schema, out, seed, scratch, (plan_json, theta))
                else:
                    _write_parquet(data, schema, out, scratch, (plan_json, theta))
                achieved = _measure_twin(
                    data, schema, measures, scratch, twin_path if fmt == 'duckdb' else None
                )
            result.targets = [
                TargetResult(t.label, t.aggregate, t.value, a, tolerance, t.source)
                for t, a in zip(resolved, achieved, strict=True)
            ]
        seconds['measure'] = time.perf_counter() - step
        result.basis = Basis(schema, plan_json, list(theta), found)

        if run:
            if fmt != 'duckdb':
                raise QueryError('--run builds the models into a DuckDB file; use --format duckdb')
            step = time.perf_counter()
            say('building the models over the twin')
            built = _built_directory(out, overwrite) / f'{_built_name(schema)}.duckdb'
            model_rows, problems = build_models(twin_path, built, schema, found, graph, scratch)
            result.models, result.built = model_rows, str(built)
            result.notes += problems
            result.checks += run_tests(graph, root, built)
            result.checks += run_laws(graph, root, built)
            seconds['run'] = time.perf_counter() - step
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    seconds['total'] = time.perf_counter() - started
    result.seconds = seconds
    return result


def _json(value: Any) -> str:
    import json

    return json.dumps(value)


def _short(resolved: Sequence[Target], achieved: Sequence[float | None], tolerance: float) -> bool:
    return any(
        a is None or abs(a / t.value - 1.0) > tolerance for t, a in zip(resolved, achieved, strict=True)
    )


def _measure_twin(
    data: Any, schema: Schema, measures: Sequence[_Measure], scratch: Path, path: Path | None
) -> list[float | None]:
    """The value of each target on the twin as written: read back from the DuckDB file in a locked
    connection that only reads it, or from the drawn tables when the twin is Parquet."""
    if path is None:
        pilot = _Pilot(data, schema, scratch)
        try:
            return [pilot.scalar(m.sql(pilot.names), f'measuring target {m.target.label}') for m in measures]
        finally:
            pilot.close()
    from konstruct.analysis.verify import DuckDBEngine

    engine = DuckDBEngine(path, memory_limit=PILOT_MEMORY)
    try:
        names = {
            t.key: f'{_quote(engine.database)}.{_quote(t.name.split(".")[0])}.{_quote(t.name.split(".")[1])}'
            for t in schema.tables
        }
        found: list[float | None] = []
        for m in measures:
            with _within(engine.con, f'measuring target {m.target.label}'):
                _, rows = engine.run(m.sql(names))
            found.append(None if not rows or rows[0][0] is None else float(rows[0][0]))
        return found
    finally:
        engine.close()

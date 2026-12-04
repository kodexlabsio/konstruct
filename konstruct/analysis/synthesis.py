"""`konstruct verify --effect --base REF --synthesise`: the smallest data that shows what a change does.

A pull request that changes a dbt model changes some of its numbers and leaves others alone. The
data effect (:mod:`konstruct.analysis.effect`) shows which on a warehouse or on the project's seeds,
but a public repository ships neither. This module needs no data: it makes its own.

For each model the change alters, the model's SQL at the base and at the head is rendered by
Konstruct's sandbox and composed down to source tables, every model it reads inlined
(:class:`~konstruct.analysis.why._Composer`). Then, column by column:

* **Proof.** The column cannot change when the two composed queries, cut down to the column and
  the model's key, are the same query: the same SQL once each is put in sqlglot's canonical form,
  or the same SQL but for the column's own expression, which the formula identity test
  (:mod:`konstruct.analysis.identity`) finds the same. Nothing more is claimed: a column not
  shown the same this way is searched.
* **Search.** Small source tables (up to three rows each) are made in an in-memory DuckDB, with
  values drawn from the constants of the SQL (the status in a filter, the threshold of a CASE and
  the values on either side of it), from NULL, zero, negative numbers and empty strings, and with
  join keys drawn from so few values that rows collide, fan out and find no match. Both composed
  queries run on each database and their outputs are compared by the model's key (a key of the
  derived ontology, or the outermost GROUP BY), column by column. The search is random with a fixed
  seed, within a budget of databases and seconds per model.
* **Smallest example.** A database that shows a difference is cut down by delta debugging: rows
  are dropped, then values made simpler, as long as the difference stays. The example is run again
  on a fresh connection before it is reported.

Each column then gets one of three verdicts: it cannot change (proved), it changes (with the
smallest data found and what each side returns on it), or no difference was found within the
budget, which is not a proof.

Only queries Konstruct composed are run, each one query that only reads
(:func:`~konstruct.analysis.verify.read_only_query`), on tables Konstruct made, in a DuckDB with
no file, URL or extension access, a memory limit and no disk to spill to, one thread, and outputs
of at most :data:`OUTPUT_ROWS` rows; one clock for the model stops any of its queries, on any
connection, that runs past its time. No project code is imported and no warehouse is opened. Types come from the dbt seed files where the source is a seed, else are
inferred from how the SQL uses each column and from its name, and are repaired until both queries
bind; they make the data searched, and no proof relies on them. The queries run with DuckDB's
semantics, translated from the project's dialect by sqlglot, and every verdict says so.
"""

from __future__ import annotations

import contextlib
import csv
import datetime as dt
import io
import random
import re
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

from konstruct.analysis.effect import _plain, _same, _value
from konstruct.analysis.query import QueryError
from konstruct.analysis.verify import Candidate, _run, _sandbox, quote
from konstruct.core.graph import Graph, Node

__all__ = [
    'DATABASES',
    'SECONDS',
    'TOTAL',
    'ColumnSynthesis',
    'Example',
    'ModelSynthesis',
    'synthesise',
    'synthesise_queries',
]

DATABASES = 2000
"""The most candidate databases searched for one model."""
SECONDS = 5.0
"""The most seconds the search of one model takes; cutting its examples down takes at most as long
again, and a query still running :data:`GRACE` seconds past that is stopped."""
GRACE = 5.0
"""The seconds a model's last query may run past its budget before it is interrupted."""
TOTAL = 300.0
"""The most seconds the synthesis of all the models of one review takes: a model not started by
then is named as not reached."""
MAX_ROWS = 3
"""The most rows of one source table in a candidate database."""
SEED = 20260412
"""The seed of the random search, so a run gives the same examples every time."""
MINIMISE = 400
"""The most runs spent cutting down one column's example."""
MEMORY_LIMIT = '256MB'
"""The most memory the DuckDB of one model may use; a query that needs more fails, never writing
to disk."""
OUTPUT_ROWS = 10_000
"""The most rows a query's output may have: one with more fails, never read whole into memory."""

ROWS = '(rows)'
"""What the verdict on a model's rows is named by: whether the same keys have rows at both sides."""

_SCHEMA = 'kp_src'
_SEMANTICS = 'under DuckDB semantics'
"""What every verdict holds under: the queries are translated to DuckDB's SQL and run there."""
"""The schema the synthesised source tables are made in: no CTE of a model can name it."""

INTEGER, DOUBLE, TEXT, DATE, TIMESTAMP, BOOLEAN = (
    'INTEGER',
    'DOUBLE',
    'VARCHAR',
    'DATE',
    'TIMESTAMP',
    'BOOLEAN',
)
_TYPES = (INTEGER, TEXT, DOUBLE, DATE, TIMESTAMP, BOOLEAN)

_POOLS: dict[str, list[Any]] = {
    INTEGER: [1, 2, 0, -1, 3, 10],
    DOUBLE: [1.0, 2.0, 0.0, -1.0, 2.5, 10.0],
    TEXT: ['a', 'b', ''],
    DATE: [dt.date(2024, 1, 1), dt.date(2024, 1, 2), dt.date(2023, 12, 31)],
    TIMESTAMP: [dt.datetime(2024, 1, 1), dt.datetime(2024, 1, 2, 12), dt.datetime(2023, 12, 31, 23, 59)],
    BOOLEAN: [True, False],
}
"""The values every column of a type draws from, simplest first, besides the SQL's own constants
and NULL."""

_KEY_POOL = [1, 2]
"""The values of an identifier: two, so rows of different tables find each other, two rows share
one and a row finds no match."""


# Results


@dataclass
class Example:
    """The smallest data found on which a column differs between the base and the head."""

    tables: dict[str, list[dict[str, Any]]]
    """The rows of each source table, by its name; the tables not listed are empty."""
    key: dict[str, Any]
    """The key of the output rows that differ (empty when the model has no key)."""
    before: Any
    """What the base gives there: for the rows, how many; for a column, its value, or its values
    when the key has more than one row."""
    after: Any
    """What the head gives there."""
    minimised: bool = True
    """Whether the example was cut down as far as it goes; False when the time ran out first."""

    @property
    def rows(self) -> int:
        """How many rows the example holds."""
        return sum(len(r) for r in self.tables.values())

    def to_dict(self) -> dict[str, Any]:
        return {
            'tables': self.tables,
            'rows': self.rows,
            'key': self.key,
            'before': self.before,
            'after': self.after,
            'minimised': self.minimised,
        }

    def text(self, column: str) -> str:
        shown = '; '.join(
            f'{name}: ' + ', '.join(_row_text(row) for row in rows) for name, rows in self.tables.items()
        )
        count = self.rows
        data = f'with {count} row{"s" if count != 1 else ""} ({shown})' if count else 'with every table empty'
        at = ' for ' + ', '.join(f'{k} {_shown(v)}' for k, v in self.key.items()) if self.key else ''
        cut = '' if self.minimised else ' (the time ran out before it was cut down)'
        if column == ROWS:
            after = 'none' if self.after == 0 else str(self.after)
            rows = f'{self.before} row{"s" if self.before != 1 else ""}'
            return f'{data} the base gives {rows}{at} and the head gives {after}{cut}'
        return (
            f'{data} the base gives {_values(self.before)} and the head gives {_values(self.after)}{at}{cut}'
        )


@dataclass
class ColumnSynthesis:
    """What the change can do to one column of the model."""

    column: str
    status: str
    """``unchanged`` (proved), ``changes`` (an example shows it) or ``unknown`` (no difference found
    within the budget, which is not a proof)."""
    proof: str | None = None
    """How it was proved unchanged."""
    example: Example | None = None
    """The smallest data that shows it changes."""

    def to_dict(self) -> dict[str, Any]:
        return {
            'column': self.column,
            'status': self.status,
            'proof': self.proof,
            'example': self.example.to_dict() if self.example is not None else None,
        }

    def text(self) -> str:
        name = 'the rows' if self.column == ROWS else self.column
        if self.status == 'unchanged':
            return f'{name} cannot change {_SEMANTICS} ({self.proof})'
        if self.status == 'changes' and self.example is not None:
            verb = 'change' if self.column == ROWS else 'changes'
            return f'{name} {verb} {_SEMANTICS}: {self.example.text(self.column)}'
        return f'{name}: no difference found within the budget (not proved)'


@dataclass
class ModelSynthesis:
    """The verdict on each column of one model the change alters."""

    model: str
    """The model's name."""
    path: str = ''
    """Its file."""
    key: list[str] = field(default_factory=list)
    """The columns its rows are matched by, when it has a key."""
    columns: list[ColumnSynthesis] = field(default_factory=list)
    tables: dict[str, dict[str, str]] = field(default_factory=dict)
    """The source tables made, each column with its type."""
    databases: int = 0
    """How many candidate databases were searched."""
    seconds: float = 0.0
    """How long the model took."""
    skipped: str | None = None
    """Why the model was not synthesised, when it was not."""
    notes: list[str] = field(default_factory=list)

    def counts(self) -> dict[str, int]:
        """How many columns (the rows aside) have each verdict."""
        found = Counter(c.status for c in self.columns if c.column != ROWS)
        return {s: found.get(s, 0) for s in ('unchanged', 'changes', 'unknown')}

    def to_dict(self) -> dict[str, Any]:
        return {
            'model': self.model,
            'path': self.path,
            'key': self.key,
            'counts': self.counts(),
            'columns': [c.to_dict() for c in self.columns],
            'tables': self.tables,
            'databases': self.databases,
            'seconds': round(self.seconds, 3),
            'skipped': self.skipped,
            'notes': self.notes,
        }

    def summary(self) -> str:
        if self.skipped:
            return f'{self.model}: not synthesised, {self.skipped}'
        counts = self.counts()
        rows = next((c.status for c in self.columns if c.column == ROWS), None)

        def named(count: int, status: str) -> str:
            columns = f'{count} column{"s" if count != 1 else ""}'
            if rows != status:
                return columns
            return f'the rows and {columns}' if count else 'the rows'

        parts = []
        if counts['changes'] or rows == 'changes':
            change = 'changes' if counts['changes'] == 1 and rows != 'changes' else 'change'
            parts.append(f'{named(counts["changes"], "changes")} {change} {_SEMANTICS}')
        if counts['unchanged'] or rows == 'unchanged':
            parts.append(f'{named(counts["unchanged"], "unchanged")} cannot change {_SEMANTICS} (proved)')
        if counts['unknown'] or rows == 'unknown':
            parts.append(
                f'{named(counts["unknown"], "unknown")} showed no difference in {self.databases:,} '
                'databases (not proved)'
            )
        return f'{self.model}: ' + ('; '.join(parts) or 'no column')

    def lines(self) -> list[str]:
        """One line for each column that changes, then one for those proved and one for the rest."""
        lines = [c.text() for c in self.columns if c.status == 'changes']
        proved = [
            'the rows' if c.column == ROWS else c.column for c in self.columns if c.status == 'unchanged'
        ]
        if proved:
            lines.append(f'cannot change {_SEMANTICS} (proved): {", ".join(proved)}')
        unknown = [
            'the rows' if c.column == ROWS else c.column for c in self.columns if c.status == 'unknown'
        ]
        if unknown:
            lines.append(
                f'no difference found in {self.databases:,} databases (not proved): {", ".join(unknown)}'
            )
        return lines + self.notes


def _shown(value: Any) -> str:
    if value is None:
        return 'NULL'
    if isinstance(value, str):
        return "'" + value + "'"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _values(values: Any) -> str:
    if isinstance(values, list):
        return '(' + ', '.join(_shown(v) for v in values) + ')' if values else 'nothing'
    return _shown(values)


def _row_text(row: Mapping[str, Any]) -> str:
    return '(' + ', '.join(f'{k} {_shown(v)}' for k, v in row.items()) + ')'


# Columns and types of the source tables


@dataclass
class _Column:
    name: str
    type: str = ''
    hints: Counter[str] = field(default_factory=Counter)
    literals: list[Any] = field(default_factory=list)
    key: bool = False
    unique: bool = False
    """Whether a ``unique`` test of the project holds the column (read through renames)."""
    not_null: bool = False
    """Whether a ``not_null`` test does."""


def _star(select: exp.Select) -> list[str | None]:
    """The tables a SELECT takes every column of: ``*`` as None, ``t.*`` as ``t``."""
    found: list[str | None] = []
    for item in select.expressions:
        if isinstance(item, exp.Star):
            found.append(None)
        elif isinstance(item, exp.Column) and isinstance(item.this, exp.Star):
            found.append(item.table or None)
    return found


def _outputs(select: exp.Select) -> set[str]:
    return {e.alias_or_name.lower() for e in select.expressions if e.alias_or_name and e.alias_or_name != '*'}


def _source_columns(trees: Sequence[exp.Expr], sources: Sequence[str]) -> dict[str, dict[str, _Column]]:
    """The columns each source table (by its name in ``_SCHEMA``) must have for ``trees`` to bind:
    every column a step reads from it, followed through ``SELECT *`` and CTEs."""
    from sqlglot.optimizer.scope import Scope, traverse_scope

    found: dict[str, dict[str, _Column]] = {s: {} for s in sources}

    def demand(source: Any, name: str, depth: int = 0) -> None:
        if depth > 64:
            return
        if isinstance(source, exp.Table):
            if source.db == _SCHEMA and source.name in found:
                found[source.name].setdefault(name, _Column(name))
            return
        if not isinstance(source, Scope):
            return
        expression = source.expression
        if isinstance(expression, exp.SetOperation):
            for branch in source.set_operation_scopes:
                demand(branch, name, depth + 1)
            return
        if not isinstance(expression, exp.Select) or name in _outputs(expression):
            return
        for star in _star(expression):
            targets = (
                [source.sources[star]]
                if star is not None and star in source.sources
                else list(source.selected_sources.values())
            )
            for target in targets:
                demand(target[1] if isinstance(target, tuple) else target, name, depth + 1)

    for tree in trees:
        for scope in traverse_scope(tree):
            expression = scope.expression
            own = _outputs(expression) if isinstance(expression, exp.Select) else set()
            for column in scope.columns:
                name = column.name.lower()
                if not name or isinstance(column.this, exp.Star):
                    continue
                if column.table:
                    if column.table in scope.sources:
                        demand(scope.sources[column.table], name)
                    continue
                selected = list(scope.selected_sources.values())
                if not selected:
                    continue
                # A name of the step's own outputs in its GROUP BY or ORDER BY is that output.
                if name in own and not isinstance(column.parent_select, exp.Select):
                    continue
                if name in own and _in_clause(column, ('group', 'order', 'having', 'qualify')):
                    continue
                for _, source in selected:
                    demand(source, name)
    return found


def _in_clause(node: exp.Expr, clauses: tuple[str, ...]) -> bool:
    current: exp.Expr | None = node
    while current is not None and not isinstance(current.parent, exp.Select):
        current = current.parent
    return current is not None and current.arg_key in clauses


_NUMERIC_FUNCTIONS = (exp.Sum, exp.Avg, exp.Round, exp.Abs, exp.Ceil, exp.Floor, exp.Stddev, exp.Variance)
_TEXT_FUNCTIONS = (
    exp.Lower,
    exp.Upper,
    exp.Trim,
    exp.Concat,
    exp.DPipe,
    exp.Like,
    exp.ILike,
    exp.Substring,
    exp.RegexpLike,
    exp.Length,
    exp.Split,
)
_DATE_FUNCTIONS = (
    exp.DateTrunc,
    exp.TimestampTrunc,
    exp.Extract,
    exp.DateDiff,
    exp.DateAdd,
    exp.DateSub,
    exp.TsOrDsToDate,
)
_DATE_TEXT = re.compile(r'\d{4}-\d{2}-\d{2}')
_TIME_TEXT = re.compile(r'\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}')


def _literal(node: exp.Expr) -> Any:
    """A constant's value, or ``...`` when ``node`` is not one."""
    if isinstance(node, exp.Neg) and isinstance(node.this, exp.Literal) and node.this.is_number:
        found = _literal(node.this)
        return -found if isinstance(found, (int, float)) else ...
    if isinstance(node, exp.Literal):
        if node.is_string:
            return node.this
        try:
            return int(node.this)
        except ValueError:
            try:
                return float(node.this)
            except ValueError:
                return ...
    if isinstance(node, exp.Boolean):
        return bool(node.this)
    if isinstance(node, exp.Cast) and isinstance(node.this, exp.Literal):
        return _literal(node.this)
    return ...


def _usage(
    trees: Sequence[exp.Expr],
) -> tuple[dict[str, Counter[str]], dict[str, list[Any]], dict[str, set[str]], set[tuple[str, str]]]:
    """How the SQL uses each column name: type hints, the constants it is compared with, the names
    it is renamed to (``x AS y``) and the names compared for equality with another column (a join
    key)."""
    hints: dict[str, Counter[str]] = {}
    literals: dict[str, list[Any]] = {}
    renamed: dict[str, set[str]] = {}
    keys: set[tuple[str, str]] = set()

    def hint(name: str, kind: str, weight: int = 1) -> None:
        hints.setdefault(name, Counter())[kind] += weight

    def compared(name: str, value: Any) -> None:
        if value is ... or value is None:
            return
        found = literals.setdefault(name, [])
        if value not in found:
            found.append(value)

    for tree in trees:
        for alias in tree.find_all(exp.Alias):
            if isinstance(alias.this, exp.Column) and alias.alias:
                renamed.setdefault(alias.alias.lower(), set()).add(alias.this.name.lower())
        for column in tree.find_all(exp.Column):
            if isinstance(column.this, exp.Star):
                continue
            name = column.name.lower()
            parent = column.parent
            while isinstance(parent, (exp.Paren, exp.Alias)):
                parent = parent.parent
            # A column a safe cast or a parse reads (through TRIM and the like) is text that may
            # not parse: it gets text of the target type in several forms, and some that is not.
            outer = parent
            while isinstance(outer, (exp.Trim, exp.Lower, exp.Upper, exp.Paren, exp.DPipe)):
                outer = outer.parent
            parsed = _parsed(outer)
            if parsed is not None:
                hint(name, TEXT, 4)
                for value in parsed:
                    compared(name, value)
                continue
            if isinstance(parent, exp.Cast):
                # A cast changes values only from a wider type: a fraction cut to an integer, a
                # time of day dropped from a date. The column is made of that wider type, so the
                # values a cast changes are among those searched.
                to = parent.to.this
                if to in exp.DataType.INTEGER_TYPES or to in exp.DataType.REAL_TYPES:
                    hint(name, DOUBLE, 3)
                elif to in exp.DataType.TEXT_TYPES:
                    hint(name, TEXT, 1)
                elif to in exp.DataType.TEMPORAL_TYPES:
                    hint(name, TIMESTAMP, 3)
                elif to == exp.DataType.Type.BOOLEAN:
                    hint(name, BOOLEAN, 3)
            elif isinstance(parent, (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.NullSafeEQ)):
                other = parent.expression if parent.this is column else parent.this
                value = _literal(other)
                if isinstance(other, exp.Column) and isinstance(parent, exp.EQ):
                    keys.add((name, other.name.lower()))
                if isinstance(value, bool):
                    hint(name, BOOLEAN, 3)
                elif isinstance(value, (int, float)):
                    hint(name, INTEGER if isinstance(value, int) else DOUBLE, 3)
                    compared(name, value)
                    if not isinstance(parent, (exp.EQ, exp.NEQ)):
                        for near in (value - 1, value + 1):
                            compared(name, near)
                elif isinstance(value, str):
                    if _TIME_TEXT.match(value):
                        hint(name, TIMESTAMP, 3)
                    elif _DATE_TEXT.fullmatch(value):
                        hint(name, DATE, 3)
                    else:
                        hint(name, TEXT, 3)
                    compared(name, value)
            elif isinstance(parent, exp.In):
                for item in parent.expressions:
                    value = _literal(item)
                    if isinstance(value, str):
                        hint(name, TEXT, 3)
                    elif isinstance(value, (int, float)) and not isinstance(value, bool):
                        hint(name, INTEGER if isinstance(value, int) else DOUBLE, 3)
                    compared(name, value)
            elif isinstance(parent, exp.Between):
                for side in (parent.args.get('low'), parent.args.get('high')):
                    bound = _literal(side) if side is not None else ...
                    if isinstance(bound, (int, float)) and not isinstance(bound, bool):
                        hint(name, INTEGER if isinstance(bound, int) else DOUBLE, 3)
                        for near in (bound - 1, bound, bound + 1):
                            compared(name, near)
                    elif isinstance(bound, str):
                        hint(name, DATE if _DATE_TEXT.fullmatch(bound) else TEXT, 2)
                        compared(name, bound)
            elif isinstance(
                parent, (exp.Add, exp.Sub, exp.Mul, exp.Div, exp.Mod, exp.IntDiv, *_NUMERIC_FUNCTIONS)
            ):
                hint(name, DOUBLE, 2)
            elif isinstance(parent, _TEXT_FUNCTIONS):
                hint(name, TEXT, 2)
            elif isinstance(parent, _DATE_FUNCTIONS):
                hint(name, TIMESTAMP, 2)
            elif isinstance(parent, (exp.And, exp.Or, exp.Not, exp.Where, exp.If)) or (
                isinstance(parent, exp.If) and parent.this is column
            ):
                hint(name, BOOLEAN, 2)
    return hints, literals, renamed, keys


_TEXT_OF: dict[str, list[str]] = {
    INTEGER: ['1', '0', '-1', '1.5', 'a', ''],
    DOUBLE: ['1.5', '1', '-1', 'a', ''],
    DATE: ['2024-01-02', '2024-1-2', '01/02/2024', ''],
    TIMESTAMP: ['2024-01-02 15:01:00', '2024-01-02T15:01', '2024-01-02', '2024-01-02T15:01:00Z', ''],
    BOOLEAN: ['true', 'false', '1', 'yes'],
    TEXT: [],
}
"""Text a safe cast to each type reads: forms that parse and forms that do not."""
_PARSES = ('STRPTIME', 'PARSE_TIMESTAMP', 'PARSE_DATE', 'PARSE_DATETIME', 'TO_TIMESTAMP', 'TO_DATE')


def _parsed(node: exp.Expr | None) -> list[str] | None:
    """The text worth trying for a column ``node`` reads as text and may fail to parse (a TRY_CAST,
    or a parse with a format), or None where ``node`` is no such step."""
    if node is None:
        return None
    if isinstance(node, exp.TryCast):
        kind = _kind(node.to.this)
        return _TEXT_OF.get(kind, []) if kind != TEXT else None
    name = node.sql_name().upper() if isinstance(node, exp.Func) else ''
    if isinstance(node, exp.Anonymous):
        name = str(node.this).upper()
    if isinstance(node, (exp.StrToTime, exp.StrToDate)) or name in _PARSES:
        moment = dt.datetime(2024, 1, 2, 15, 1, 0)
        samples = []
        for literal in node.find_all(exp.Literal):
            if literal.is_string and '%' in literal.this:
                with contextlib.suppress(ValueError):
                    samples.append(moment.strftime(literal.this.strip()))
        return samples + _TEXT_OF[TIMESTAMP]
    return None


def _kind(to: Any) -> str:
    if to in exp.DataType.INTEGER_TYPES:
        return INTEGER
    if to in exp.DataType.REAL_TYPES:
        return DOUBLE
    if to == exp.DataType.Type.DATE:
        return DATE
    if to in exp.DataType.TEMPORAL_TYPES:
        return TIMESTAMP
    if to == exp.DataType.Type.BOOLEAN:
        return BOOLEAN
    return TEXT


_ID = re.compile(r'(^|_)(id|key|sk|pk|fk)$|_id_|^id_')
_WHEN = re.compile(r'(_at|_ts|timestamp|_time|datetime)$|^(created|updated|deleted)')
_DAY = re.compile(r'(_date|_day|^date|_dt)$|^date_|^day$')
_FLAG = re.compile(r'^(is|has|was|should|can)_|_(flag|bool)$')
_NUMBER = re.compile(
    r'(amount|price|cost|total|count|qty|quantity|revenue|value|number|num|balance|score|rate|sum|avg|'
    r'size|weight|age|days|hours|minutes|seconds|percent|pct|_n|units|fee|tax|discount|duration)'
)


def _by_name(name: str) -> str:
    if _ID.search(name):
        return INTEGER
    if _FLAG.search(name):
        return BOOLEAN
    if _DAY.search(name):
        return DATE
    if _WHEN.search(name):
        return TIMESTAMP
    if _NUMBER.search(name):
        return DOUBLE
    return TEXT


def _seed_types(text: str) -> dict[str, str]:
    """The type of each column of a seed's CSV text, from its first rows."""
    reader = csv.reader(io.StringIO(text[:65536]))
    try:
        header = [h.strip().lower() for h in next(reader)]
    except StopIteration:
        return {}
    rows = [r for _, r in zip(range(50), reader, strict=False)]
    types: dict[str, str] = {}
    for index, name in enumerate(header):
        values = [r[index].strip() for r in rows if index < len(r) and r[index].strip()]
        types[name] = _kind_of(values)
    return types


def _kind_of(values: list[str]) -> str:
    def every(pattern: str) -> bool:
        return bool(values) and all(re.fullmatch(pattern, v) for v in values)

    if every(r'-?\d+'):
        return INTEGER
    if every(r'-?\d*\.?\d+(e-?\d+)?'):
        return DOUBLE
    if every(r'\d{4}-\d{2}-\d{2}'):
        return DATE
    if every(r'\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(:\d{2}(\.\d+)?)?'):
        return TIMESTAMP
    if every(r'(?i)true|false'):
        return BOOLEAN
    return TEXT


# The search


Database = dict[str, list[tuple[Any, ...]]]
Output = tuple[list[str], list[tuple[Any, ...]]]


class _OutOfTime(Exception):
    """The model's queries ran past its budget and were stopped."""


class _Clock:
    """The time one model may take, on every connection its queries run on: the search stops at
    :attr:`search`, cutting the examples down at :attr:`examples`, and a query still running
    :data:`GRACE` seconds after that is interrupted, as is any the model starts after it."""

    def __init__(self, seconds: float) -> None:
        started = time.monotonic()
        self.seconds = seconds
        self.search = started + seconds
        self.examples = started + 2 * seconds
        self.stopped = False
        self._connections: set[Any] = set()
        self._lock = threading.Lock()
        self._timer = threading.Timer(2 * seconds + GRACE, self._stop)
        self._timer.daemon = True
        self._timer.start()

    @property
    def limit(self) -> float:
        return 2 * self.seconds + GRACE

    def _stop(self) -> None:
        self.stopped = True
        # A query started between the check before it and the first interrupt is caught by the
        # next: interrupt every open connection until each is closed.
        for _ in range(600):
            with self._lock:
                open_now = list(self._connections)
            if not open_now:
                return
            for con in open_now:
                with contextlib.suppress(Exception):
                    con.interrupt()
            time.sleep(0.1)

    def opened(self, con: Any) -> None:
        with self._lock:
            self._connections.add(con)

    def closed(self, con: Any) -> None:
        with self._lock:
            self._connections.discard(con)

    def check(self) -> None:
        if self.stopped:
            raise _OutOfTime

    def cancel(self) -> None:
        self._timer.cancel()


class _Lab:
    """An in-memory DuckDB holding the synthesised source tables, where both queries run."""

    def __init__(
        self, tables: Mapping[str, Mapping[str, _Column]], queries: Sequence[str], clock: _Clock
    ) -> None:
        import duckdb

        clock.check()
        self.tables = tables
        self.queries = list(queries)
        self.clock = clock
        self.failure = ''
        """Why the last run failed, when it did."""
        self.con = duckdb.connect()
        clock.opened(self.con)
        try:
            self.con.execute(f"SET memory_limit = '{MEMORY_LIMIT}'")
            # In memory with no temporary directory, a query past the memory limit fails rather
            # than spilling to files in the working directory.
            self.con.execute("SET temp_directory = ''")
            self.con.execute('SET threads = 1')
            self.con.execute(f'CREATE SCHEMA {_SCHEMA}')
            for name, columns in tables.items():
                listed = (
                    ', '.join(f'{quote(c.name)} {c.type}' for c in columns.values()) or '"__kp_none" INTEGER'
                )
                self.con.execute(f'CREATE TABLE {_SCHEMA}.{quote(name)} ({listed})')
            _sandbox(self.con)
        except BaseException:
            self.close()
            raise
        self.loaded: Database = {}

    def load(self, database: Database) -> None:
        for name in self.tables:
            rows = database.get(name, [])
            if self.loaded.get(name) == rows:
                continue
            self.con.execute(f'DELETE FROM {_SCHEMA}.{quote(name)}')
            if rows:
                width = len(rows[0])
                marks = ', '.join(['(' + ', '.join(['?'] * width) + ')'] * len(rows))
                self.con.execute(
                    f'INSERT INTO {_SCHEMA}.{quote(name)} VALUES {marks}', [v for r in rows for v in r]
                )
            self.loaded[name] = list(rows)

    def run(self, database: Database) -> list[Output] | None:
        """Both queries' outputs on ``database``, or None where either fails on it (its reason in
        :attr:`failure`). Raises :class:`_OutOfTime` once the model's time is up."""
        import duckdb

        try:
            self.clock.check()
            self.load(database)
            outputs = []
            for query in self.queries:
                self.clock.check()
                try:
                    names, rows = _run(self.con, query, limit=OUTPUT_ROWS)
                except duckdb.InterruptException:
                    raise
                except duckdb.Error as error:
                    self.failure = str(error)
                    return None
                if len(rows) > OUTPUT_ROWS:
                    self.failure = f'a query returns more than {OUTPUT_ROWS:,} rows'
                    return None
                outputs.append((names, rows))
            return outputs
        except duckdb.InterruptException as error:
            raise _OutOfTime from error

    def close(self) -> None:
        self.clock.closed(self.con)
        self.con.close()


def _groups(output: Output, key: Sequence[str]) -> dict[tuple[Any, ...], list[tuple[Any, ...]]]:
    """The rows of ``output`` by their value of ``key`` (with no key, all in one group)."""
    names, rows = output
    index = [names.index(k) for k in key]
    found: dict[tuple[Any, ...], list[tuple[Any, ...]]] = {}
    for row in rows:
        found.setdefault(tuple(_value(row[i]) for i in index), []).append(row)
    return found


def _differences(
    outputs: Sequence[Output], key: Sequence[str], columns: Sequence[str]
) -> dict[str, tuple[Any, ...]]:
    """Where each of ``columns`` differs between the two outputs, as ``(key, before, after)``:
    :data:`ROWS` where a key has more rows at one side than at the other (``before`` and ``after``
    are the counts), and a column where a key has as many rows at both sides but the column's
    values there, counted with repeats, differ (``before`` and ``after`` are the value, or the
    values when the key has more than one row). With no key, every row has the same key."""
    (names_a, _), (names_b, _) = outputs
    key = [k for k in key if k in names_a and k in names_b]
    groups_a, groups_b = _groups(outputs[0], key), _groups(outputs[1], key)
    order = sorted(groups_a.keys() | groups_b.keys(), key=repr)
    index_a = [names_a.index(k) for k in key]

    def shown(at: tuple[Any, ...]) -> tuple[Any, ...]:
        if at in groups_a:
            return tuple(groups_a[at][0][i] for i in index_a)
        return tuple(groups_b[at][0][names_b.index(k)] for k in key)

    found: dict[str, tuple[Any, ...]] = {}
    if ROWS in columns:
        for at in order:
            count_a, count_b = len(groups_a.get(at, [])), len(groups_b.get(at, []))
            if count_a != count_b:
                found[ROWS] = (shown(at), count_a, count_b)
                break
    for column in columns:
        if column == ROWS or column not in names_a or column not in names_b:
            continue
        a, b = names_a.index(column), names_b.index(column)
        for at in order:
            rows_a, rows_b = groups_a.get(at, []), groups_b.get(at, [])
            if not rows_a or len(rows_a) != len(rows_b):
                continue
            if len(rows_a) == 1:
                if not _same(rows_a[0][a], rows_b[0][b]):
                    found[column] = (shown(at), rows_a[0][a], rows_b[0][b])
                    break
                continue
            values_a = Counter(_rounded(r[a]) for r in rows_a)
            values_b = Counter(_rounded(r[b]) for r in rows_b)
            if values_a != values_b:
                found[column] = (
                    shown(at),
                    [_back(v) for v in sorted(values_a.elements(), key=repr)],
                    [_back(v) for v in sorted(values_b.elements(), key=repr)],
                )
                break
    return found


def _rounded(value: Any) -> Any:
    """``value`` as a key equal for the same number however it is held (an integer, a double, a
    decimal), to the ninth decimal place, so arithmetic in doubles that rounds in the last place
    is no difference."""
    if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
        number = float(value)
        if number == number and abs(number) != float('inf'):
            return ('double', round(number, 9))
    return _value(value)


def _back(value: Any) -> Any:
    if isinstance(value, tuple) and len(value) == 2 and value[0] == 'double':
        return value[1]
    if isinstance(value, tuple) and len(value) == 2 and value[0] == 'number':
        number = value[1]
        return int(number) if getattr(number, 'denominator', 2) == 1 else float(number)
    return value


class _Search:
    def __init__(
        self,
        lab: _Lab,
        tables: Mapping[str, Mapping[str, _Column]],
        key: Sequence[str],
        rng: random.Random,
    ) -> None:
        self.lab = lab
        self.tables = tables
        self.key = list(key)
        self.rng = rng
        self.pools: dict[tuple[str, str], list[Any]] = {}
        for table, columns in tables.items():
            for column in columns.values():
                pool = (
                    list(_KEY_POOL)
                    if column.key and column.type in (INTEGER, DOUBLE)
                    else list(_POOLS[column.type])
                )
                if column.type == DOUBLE:
                    pool = [float(v) for v in pool]
                for value in column.literals:
                    cast = _cast(value, column.type)
                    if cast is not None and cast not in pool:
                        pool.insert(0 if not column.key else len(pool), cast)
                self.pools[(table, column.name)] = pool

    def value(self, table: str, column: str) -> Any:
        if not self.tables[table][column].not_null and self.rng.random() < 0.12:
            return None
        pool = self.pools[(table, column)]
        # The first values (the SQL's constants and the simplest) are drawn more often.
        return pool[min(int(self.rng.expovariate(0.7)), len(pool) - 1)]

    def database(self) -> Database:
        found: Database = {}
        for table, columns in self.tables.items():
            count = self.rng.choices((0, 1, 2, 3), weights=(1, 5, 4, 2))[0]
            rows = [tuple(self.value(table, c) for c in columns) for _ in range(min(count, MAX_ROWS))]
            found[table] = self._fix(table, rows)
        return found

    def _fix(self, table: str, rows: list[tuple[Any, ...]]) -> list[tuple[Any, ...]]:
        """``rows`` with a repeated value of a unique column replaced by one not yet used, so the
        data keeps the project's tests."""
        columns = list(self.tables[table].values())
        fixed = [list(r) for r in rows]
        for index, column in enumerate(columns):
            if not column.unique:
                continue
            pool = self.pools[(table, column.name)]
            spare = [v for v in pool if v is not None] + [_spare(column.type, n) for n in range(len(rows))]
            seen: set[Any] = set()
            for row in fixed:
                if row[index] is not None and row[index] in seen:
                    row[index] = next(v for v in spare if v not in seen)
                if row[index] is not None:
                    seen.add(row[index])
        return [tuple(r) for r in fixed]

    def valid(self, database: Database) -> bool:
        """Whether ``database`` keeps the project's unique and not_null tests."""
        for table, rows in database.items():
            for index, column in enumerate(self.tables[table].values()):
                values = [r[index] for r in rows]
                if column.not_null and None in values:
                    return False
                present = [v for v in values if v is not None]
                if column.unique and len(set(present)) != len(present):
                    return False
        return True

    def starters(self) -> list[Database]:
        """Databases worth trying first: one row in every table, with the first value of every
        pool (so join keys meet), then the same with one table's row twice (a fan-out), then one
        table empty (no match)."""
        first = {t: [tuple(self.pools[(t, c)][0] for c in cs)] for t, cs in self.tables.items()}
        found = [first]
        for table in self.tables:
            found.append({**first, table: self._fix(table, first[table] * 2)})
            found.append({**first, table: []})
        return found

    def check(self, database: Database, column: str) -> tuple[Any, ...] | None:
        if not self.valid(database):
            return None
        outputs = self.lab.run(database)
        if outputs is None:
            return None
        return _differences(outputs, self.key, [column]).get(column)

    def minimise(
        self, database: Database, column: str, deadline: float
    ) -> tuple[Database, tuple[Any, ...], bool]:
        """The smallest database found from ``database`` that still shows ``column`` differ: tables
        emptied, rows dropped one at a time, then each value made simpler, until none helps; and
        whether it got that far before ``deadline`` or its runs ran out."""
        current = {t: list(r) for t, r in database.items()}
        found = self.check(current, column)
        assert found is not None
        runs = 0

        def attempt(trial: Database) -> tuple[Any, ...] | None:
            nonlocal runs
            if runs >= MINIMISE or time.monotonic() >= deadline:
                raise _Spent
            runs += 1
            return self.check(trial, column)

        changed = True
        try:
            while changed:
                changed = False
                # A whole table first, then row by row: two rows may each be needed only without
                # the other (a fan-out shown by both against none).
                for table in list(current):
                    if len(current[table]) > 1:
                        trial = {**current, table: []}
                        result = attempt(trial)
                        if result is not None:
                            current, found, changed = trial, result, True
                for table in list(current):
                    index = 0
                    while index < len(current[table]):
                        trial = {**current, table: current[table][:index] + current[table][index + 1 :]}
                        result = attempt(trial)
                        if result is not None:
                            current, found, changed = trial, result, True
                        else:
                            index += 1
                for table, columns in self.tables.items():
                    names = list(columns)
                    for row_index in range(len(current[table])):
                        for col_index, name in enumerate(names):
                            value = current[table][row_index][col_index]
                            for simpler in self._simpler(table, name, value):
                                row = list(current[table][row_index])
                                row[col_index] = simpler
                                rows = list(current[table])
                                rows[row_index] = tuple(row)
                                trial = {**current, table: rows}
                                result = attempt(trial)
                                if result is not None:
                                    current, found, changed = trial, result, True
                                    break
        except _Spent:
            return current, found, False
        return current, found, True

    def _simpler(self, table: str, column: str, value: Any) -> list[Any]:
        """The values simpler than ``value`` for the column, simplest first: the start of its pool
        before the rest, any value before NULL."""
        pool = self.pools[(table, column)]
        simplest = [v for v in (_POOLS[self.tables[table][column].type][:2]) if v in pool] + pool[:2]
        order = list(dict.fromkeys(simplest + pool))
        if value is None:
            return order[:3]
        if value in order:
            return order[: order.index(value)][:3]
        return order[:3]


def _spare(kind: str, number: int) -> Any:
    """A value of ``kind`` past those of its pool, for a unique column that needs another."""
    if kind == INTEGER:
        return 100 + number
    if kind == DOUBLE:
        return 100.0 + number
    if kind == DATE:
        return dt.date(2025, 1, 1) + dt.timedelta(days=number)
    if kind == TIMESTAMP:
        return dt.datetime(2025, 1, 1) + dt.timedelta(days=number)
    if kind == BOOLEAN:
        return None
    return f'z{number}'


def _cast(value: Any, kind: str) -> Any:
    """``value``, a constant of the SQL, as a value of a column of ``kind``, or None."""
    try:
        if kind == INTEGER and isinstance(value, (int, float)) and not isinstance(value, bool):
            return int(value) if float(value).is_integer() else None
        if kind == DOUBLE and isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
        if kind == TEXT and isinstance(value, str):
            return value
        if kind == DATE and isinstance(value, str) and _DATE_TEXT.match(value):
            return dt.date.fromisoformat(value[:10])
        if kind == TIMESTAMP and isinstance(value, str) and _DATE_TEXT.match(value):
            return dt.datetime.fromisoformat(value.replace('T', ' ')[:19])
        if kind == BOOLEAN and isinstance(value, bool):
            return value
    except ValueError:
        return None
    return None


class _Spent(Exception):
    """Cutting an example down has used its time or its runs."""


# Proof


def _cut(tree: exp.Expr, names: Sequence[str]) -> exp.Expr:
    return exp.select(*[exp.column(n, table='kp_m', quoted=True) for n in names]).from_(
        exp.Subquery(this=tree.copy(), alias=exp.TableAlias(this=exp.to_identifier('kp_m')))
    )


def _canonical(tree: exp.Expr, schema: Mapping[str, Any]) -> exp.Expr | None:
    """``tree`` in sqlglot's canonical form, the columns it does not need dropped, or None where it
    cannot be put in one."""
    from sqlglot.optimizer import RULES, optimize

    try:
        return optimize(tree.copy(), schema=dict(schema), dialect='duckdb', rules=RULES)
    except (SqlglotError, KeyError, ValueError, AttributeError, TypeError, RecursionError):
        return None


def _prove(
    trees: Sequence[exp.Expr],
    column: str,
    key: Sequence[str],
    schema: Mapping[str, Any],
    divisions: tuple[type[exp.Expr], ...] = (exp.IntDiv,),
) -> str | None:
    """How ``column`` is proved the same at both sides, or None."""
    names = list(dict.fromkeys([*key, column] if column != ROWS else key))
    forms = [_canonical(_cut(t, names) if names else t, schema) for t in trees]
    if forms[0] is None or forms[1] is None:
        return None
    # DuckDB's `//`, which a dialect's integer division is written as
    # (:func:`~konstruct.analysis.verify.integer_division`), divides integers to an integer and
    # other numbers to a fraction: which, the types the query runs on decide, and a proof does
    # not know them. In such a dialect a `/` kept for what may be an interval may divide
    # integers too. Such a column is searched, never proved.
    if any(f is not None and next(f.find_all(*divisions), None) is not None for f in forms):
        return None
    texts = [f.sql(dialect='duckdb') for f in forms if f is not None]
    if texts[0] == texts[1]:
        return 'the same query once composed and put in canonical form'
    if column == ROWS:
        return None
    # The same query but for the column's own expression: whether the two expressions are the
    # same formula is the identity test's to say.
    pairs = []
    for form in forms:
        assert form is not None
        select = form if isinstance(form, exp.Select) else None
        if select is None:
            return None
        found = next((e for e in select.expressions if e.alias_or_name.lower() == column), None)
        if found is None:
            return None
        pairs.append((select, found))
    shells = []
    for select, _ in pairs:
        shell = select.copy()
        for item in shell.expressions:
            if item.alias_or_name.lower() == column:
                item.replace(exp.alias_(exp.Null(), column, quoted=True))
        shells.append(shell.sql(dialect='duckdb'))
    if shells[0] != shells[1]:
        return None
    from konstruct.analysis.identity import equivalent

    try:
        verdict = equivalent(pairs[0][1].unalias(), pairs[1][1].unalias(), dialect='duckdb')
    except (ValueError, SqlglotError):
        return None
    if verdict.equal:
        return (
            'the same formula by the identity test, up to floating-point rounding '
            f'(error at most {verdict.error_bound:.0e})'
        )
    return None


# One model


def synthesise_queries(
    base: str,
    head: str,
    tables: Mapping[str, Mapping[str, str]] | None = None,
    *,
    key: Sequence[str] = (),
    model: str = 'model',
    types: Mapping[str, Mapping[str, str]] | None = None,
    tests: Mapping[str, Mapping[str, set[str]]] | None = None,
    databases: int = DATABASES,
    seconds: float = SECONDS,
    seed: int = SEED,
    dialect: str = 'duckdb',
) -> ModelSynthesis:
    """The verdict on each column of two DuckDB queries that read only tables of the schema
    ``kp_src``: ``base`` and ``head``, the model as composed at each side. ``tables`` gives the
    columns of each source table with their types where they are known, ``types`` the type of a
    column known otherwise (from a seed file); the rest are found from the SQL. ``key`` names the
    output columns rows are matched by. ``tests`` gives the ``unique`` and ``not_null`` tests that
    hold a source column, which every database searched keeps. The types make the data searched;
    a proof relies on none of them. ``dialect`` is the one the project's SQL was written in, before
    it was translated to DuckDB's: where it divides integers to an integer, no column that divides
    is proved."""
    started = time.monotonic()
    clock = _Clock(seconds)
    result = ModelSynthesis(model)
    try:
        try:
            typed = sqlglot.Dialect.get_or_raise(dialect).TYPED_DIVISION
        except ValueError:  # a dialect sqlglot does not know may divide either way
            typed = True
        divisions: tuple[type[exp.Expr], ...] = (exp.IntDiv, exp.Div) if typed else (exp.IntDiv,)
        _synthesise_queries(result, base, head, tables, key, types, tests, databases, seed, clock, divisions)
    except _OutOfTime:
        stopped = f'its queries ran past {clock.limit:g} seconds and were stopped'
        if result.columns:
            result.notes.append(stopped)
        else:
            result.skipped = stopped
    finally:
        clock.cancel()
        result.seconds = time.monotonic() - started
    return result


def _synthesise_queries(
    result: ModelSynthesis,
    base: str,
    head: str,
    tables: Mapping[str, Mapping[str, str]] | None,
    key: Sequence[str],
    types: Mapping[str, Mapping[str, str]] | None,
    tests: Mapping[str, Mapping[str, set[str]]] | None,
    databases: int,
    seed: int,
    clock: _Clock,
    divisions: tuple[type[exp.Expr], ...],
) -> None:
    trees = [sqlglot.parse_one(sql, dialect='duckdb') for sql in (base, head)]
    sources = sorted(
        {t.name for tree in trees for t in tree.find_all(exp.Table) if t.db == _SCHEMA} | set(tables or {})
    )
    columns = _source_columns(trees, sources)
    for table, given in (tables or {}).items():
        for name, kind in given.items():
            columns.setdefault(table, {}).setdefault(name.lower(), _Column(name.lower())).type = kind.upper()
    hints, literals, renamed, pairs = _usage(trees)
    keys = {name for pair in pairs for name in pair}

    # A name's uses count for the names it was renamed from, as far back as the source.
    def back(name: str, seen: frozenset[str] = frozenset()) -> set[str]:
        names = {name}
        for alias, origins in renamed.items():
            if name in origins and alias not in seen:
                names |= back(alias, seen | {name})
        return names

    for table, found in columns.items():
        for column in found.values():
            aliases = back(column.name)
            for name in aliases:
                column.hints.update(hints.get(name, Counter()))
                column.literals += [v for v in literals.get(name, []) if v not in column.literals]
                column.key = column.key or name in keys
            column.key = column.key or bool(_ID.search(column.name))
            held = (tests or {}).get(table, {}).get(column.name, set())
            column.unique, column.not_null = 'unique' in held, 'not_null' in held
            known = (types or {}).get(table, {}).get(column.name)
            if not column.type:
                column.type = known or (
                    column.hints.most_common(1)[0][0] if column.hints else _by_name(column.name)
                )
    _join_types(columns, pairs, back, types or {})
    queries = [t.sql(dialect='duckdb') for t in trees]
    result.notes += _repair(columns, queries, clock)
    result.tables = {t: {c.name: c.type for c in cs.values()} for t, cs in columns.items()}
    try:
        lab = _Lab(columns, queries, clock)
    except _OutOfTime:
        raise
    except Exception as error:  # a table that cannot be made is a model not synthesised
        result.skipped = f'the source tables could not be made: {_reason(error)}'
        return
    try:
        empty = lab.run({})
        if empty is None:
            result.skipped = (
                f'the queries do not run on the source tables Konstruct made: {_first(lab.failure)}'
            )
            return
        names = [n for n in empty[1][0] if n in empty[0][0]]
        new_names = [n for n in empty[1][0] if n not in empty[0][0]]
        key = [k for k in key if k in names]
        result.key = key
        # A proof knows no column's type: a type found from the SQL is a guess, and one read from
        # a seed file may not be the warehouse's (a later row, a type dbt_project.yml sets, a
        # source that only shares the seed's name). A type would let the canonical form drop a
        # cast that changes values.
        schema = {_SCHEMA: {t: dict.fromkeys(cs, 'UNKNOWN') for t, cs in columns.items()}}
        open_columns: list[str] = []
        for name in [ROWS, *names]:
            proof = _prove(trees, name, key, schema, divisions)
            if proof is not None:
                result.columns.append(ColumnSynthesis(name, 'unchanged', proof=proof))
            else:
                open_columns.append(name)
        if new_names:
            result.notes.append(f'only the head has {", ".join(new_names)}, so they are not compared')
        examples = _search(lab, columns, key, open_columns, databases, seed, clock, result)
        for name in open_columns:
            if name in examples:
                database, difference, complete = examples[name]
                example = _example(columns, database, key, difference, complete)
                result.columns.append(ColumnSynthesis(name, 'changes', example=example))
            else:
                result.columns.append(ColumnSynthesis(name, 'unknown'))
        order = {n: i for i, n in enumerate([ROWS, *names])}
        result.columns.sort(key=lambda c: order.get(c.column, len(order)))
        # A column proved the same that the search shows to differ would be a fault in the proof.
        proved = [c.column for c in result.columns if c.status == 'unchanged']
        if proved:
            for database, _, _ in examples.values():
                outputs = lab.run(database)
                if outputs is not None:
                    contradicted = _differences(outputs, key, proved)
                    for verdict in result.columns:
                        if verdict.column in contradicted:
                            verdict.status, verdict.proof = 'unknown', None
                            result.notes.append(
                                f'{verdict.column} was found the same but differs on an example'
                            )
    finally:
        lab.close()


def _first(error: str) -> str:
    return error.strip().splitlines()[0][:160] if error.strip() else 'no reason given'


def _search(
    lab: _Lab,
    columns: Mapping[str, Mapping[str, _Column]],
    key: Sequence[str],
    names: Sequence[str],
    databases: int,
    seed: int,
    clock: _Clock,
    result: ModelSynthesis,
) -> dict[str, tuple[Database, tuple[Any, ...], bool]]:
    """The smallest database found for each of ``names`` that differs, with whether it was cut
    down as far as it goes."""
    found: dict[str, tuple[Database, tuple[Any, ...], bool]] = {}
    if not names:
        return found
    rng = random.Random(seed)
    search = _Search(lab, columns, key, rng)
    first: dict[str, Database] = {}
    tried = 0
    try:
        # The starting databases are always tried, however short the time: they show most changes.
        starters = search.starters()
        while (
            tried < databases
            and len(first) < len(names)
            and (tried < len(starters) or time.monotonic() < clock.search)
        ):
            database = starters[tried] if tried < len(starters) else search.database()
            tried += 1
            outputs = lab.run(database)
            if outputs is None:
                continue
            for column in _differences(outputs, key, [n for n in names if n not in first]):
                first[column] = database
        result.databases = tried
        # Each column's example is cut down on its own: what is smallest for one is not for another.
        for column, database in first.items():
            smallest, difference, complete = search.minimise(database, column, clock.examples)
            # Run again on a fresh connection: an example is reported only when it holds there too.
            again = _Lab(columns, lab.queries, clock)
            try:
                outputs = again.run(smallest)
            finally:
                again.close()
            if outputs is None or column not in _differences(outputs, key, [column]):
                result.notes.append(f'the example for {column} did not hold when run again')
                continue
            found[column] = (smallest, difference, complete)
    except _OutOfTime:
        result.databases = result.databases or tried
        unchecked = [c for c in first if c not in found]
        result.notes.append(
            f'the queries ran past {clock.limit:g} seconds and were stopped'
            + (
                f'; a difference in {", ".join(unchecked)} was found but not checked again'
                if unchecked
                else ''
            )
        )
    return found


def _example(
    columns: Mapping[str, Mapping[str, _Column]],
    database: Database,
    key: Sequence[str],
    difference: tuple[Any, ...],
    minimised: bool = True,
) -> Example:
    at, before, after = difference
    tables = {
        table: [{name: _plain(v) for name, v in zip(columns[table], row, strict=True)} for row in rows]
        for table, rows in database.items()
        if rows
    }
    shown_key = {k: _plain(v) for k, v in zip(key, at, strict=True)}
    return Example(tables, shown_key, _plain(before), _plain(after), minimised)


def _join_types(
    columns: Mapping[str, Mapping[str, _Column]],
    pairs: Iterable[tuple[str, str]],
    back: Callable[[str], set[str]],
    known: Mapping[str, Mapping[str, str]],
) -> None:
    """Give the source columns a join compares for equality one type, so their values can meet:
    a type known from a seed file first, else one the SQL hints at, else the first."""
    names = {(t, c.name): back(c.name) for t, cs in columns.items() for c in cs.values()}
    group = {k: k for k in names}

    def find(k: tuple[str, str]) -> tuple[str, str]:
        while group[k] != k:
            group[k] = group[group[k]]
            k = group[k]
        return k

    for a, b in pairs:
        left = [k for k, n in names.items() if a in n]
        right = [k for k, n in names.items() if b in n]
        for x in left:
            for y in right:
                if x[0] != y[0]:
                    group[find(x)] = find(y)
    classes: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for k in names:
        classes.setdefault(find(k), []).append(k)
    for members in classes.values():
        if len(members) < 2:
            continue
        found = [columns[t][c] for t, c in members]
        chosen = next(
            (known[t][c] for t, c in members if c in known.get(t, {})),
            next((col.type for col in found if col.hints), found[0].type),
        )
        for t, c in members:
            if c not in known.get(t, {}):
                columns[t][c].type = chosen
            columns[t][c].key = True


def _blamed(error: str) -> str:
    """The part of the SQL a DuckDB error points at with its carets, with a few characters either
    side, or the whole error where it points at none."""
    lines = error.splitlines()
    for index, line in enumerate(lines[:-1]):
        marks = [i for i, c in enumerate(lines[index + 1]) if c == '^']
        if line.startswith('LINE ') and marks:
            return line[max(marks[0] - 8, 0) : marks[-1] + 8]
    return error


def _repair(columns: Mapping[str, dict[str, _Column]], queries: Sequence[str], clock: _Clock) -> list[str]:
    """Change the types guessed for the source columns until both queries bind on empty tables:
    a column the error names first, then any, each to the other types in turn."""
    import duckdb

    def error() -> str | None:
        try:
            lab = _Lab(columns, queries, clock)
        except duckdb.InterruptException as failed:
            raise _OutOfTime from failed
        except duckdb.Error as failed:
            return str(failed)
        try:
            return None if lab.run({}) is not None else lab.failure
        finally:
            lab.close()

    current = error()
    attempts = 0
    # Another type helps a query that does not bind, not one that needs too much memory or
    # returns too many rows.
    while current is not None and attempts < 120 and not _UNTYPED.search(current):
        blamed = _blamed(current)
        mentioned = [
            c
            for cs in columns.values()
            for c in cs.values()
            if re.search(rf'\b{re.escape(c.name)}\b', blamed, re.IGNORECASE)
        ]
        others = [c for cs in columns.values() for c in cs.values() if c not in mentioned]
        progressed = False
        for column in mentioned + others:
            original = column.type
            for kind in _TYPES:
                if kind == original:
                    continue
                column.type = kind
                attempts += 1
                found = error()
                if found != current:
                    current, progressed = found, True
                    break
                column.type = original
            if progressed or attempts >= 120:
                break
        if not progressed:
            break
    return (
        []
        if current is None
        else [f'the queries do not bind on the tables made: {current.splitlines()[0][:160]}']
    )


_UNTYPED = re.compile(r'Out of Memory|more than [\d,]+ rows')


def _reason(error: BaseException) -> str:
    first = str(error).strip().splitlines()[0][:160] if str(error).strip() else ''
    return f'{type(error).__name__}: {first}' if first else type(error).__name__


# A project's change


def synthesise(
    graph: Graph,
    root: Path,
    models: Iterable[Node],
    texts: Callable[[Node, str], str | None],
    *,
    keys: Mapping[str, Sequence[str]] | None = None,
    commits: tuple[str, str | None] | None = None,
    rendered: Iterable[Node] = (),
    databases: int = DATABASES,
    seconds: float = SECONDS,
    seed: int = SEED,
    total: float = TOTAL,
) -> list[ModelSynthesis]:
    """The verdict on each column of each of ``models``, dbt models, between the base and the
    head: ``texts(node, side)`` gives a model's or seed's file as it is at ``side`` (``base`` or
    ``head``), None where it does not exist there. ``keys`` gives the key columns of a model by its
    name. With ``commits``, the base and the head commit (None for the working tree), each side's
    models are rendered with that commit's own macros and settings, as ``konstruct diff`` renders
    them; without, both with the working tree's. Each of ``rendered``, models whose own file may
    be the same at both sides (one that calls a macro the change alters), is synthesised too where
    its SQL renders differently at the two. A model not started within ``total`` seconds is named
    as not reached."""
    from konstruct.analysis.diff import Context, _Sides

    context = Context(graph, Path(root))
    with contextlib.ExitStack() as stack:
        if commits is not None:
            sides = _Sides(context, commits[0], commits[1], stack)
            contexts = {'base': sides.base, 'head': sides.head}
        else:
            contexts = {'base': context, 'head': context}
        listed = {m.id: m for m in models}
        for node in rendered:
            if node.id not in listed and _renders_apart(contexts, node, texts):
                listed[node.id] = node
        return _synthesise(graph, contexts, listed.values(), texts, keys, databases, seconds, seed, total)


def _renders_apart(contexts: Mapping[str, Any], node: Node, texts: Callable[[Node, str], str | None]) -> bool:
    """Whether ``node``'s SQL renders differently at the base and at the head (or renders at
    only one of them)."""
    rendered: list[str] = []
    for side in ('base', 'head'):
        text = texts(node, side)
        if text is None:
            return True
        try:
            rendered.append(str(contexts[side].model_sql(node, text)[0]))
        except Exception:  # a model that does not render is left to the synthesis to name
            return True
    return rendered[0] != rendered[1]


def _synthesise(
    graph: Graph,
    contexts: Mapping[str, Any],
    models: Iterable[Node],
    texts: Callable[[Node, str], str | None],
    keys: Mapping[str, Sequence[str]] | None,
    databases: int,
    seconds: float,
    seed: int,
    total: float,
) -> list[ModelSynthesis]:
    held = _tests(graph)
    results = []
    deadline = time.monotonic() + total
    for model in models:
        label = graph.label(model)
        started = time.monotonic()
        if started >= deadline:
            reached = f'not reached: the synthesis had used its {total:g} seconds'
            results.append(ModelSynthesis(label, path=str(model.path or ''), skipped=reached))
            continue
        try:
            queries, seed_types, names = _compose(graph, contexts, model, texts)
        except (LookupError, QueryError, ValueError, SqlglotError) as error:
            result = ModelSynthesis(
                label, path=str(model.path or ''), skipped=str(error) or type(error).__name__
            )
            result.seconds = time.monotonic() - started
            results.append(result)
            continue
        key = list((keys or {}).get(label, [])) or _grouped(queries[1])
        dialect = graph.meta.get('dialect')
        result = synthesise_queries(
            queries[0],
            queries[1],
            key=key,
            model=label,
            types=seed_types,
            tests={names[k]: v for k, v in held.items() if k in names},
            databases=databases,
            seconds=seconds,
            seed=seed,
            dialect=dialect if isinstance(dialect, str) else 'duckdb',
        )
        result.path = str(model.path or '')
        result.seconds = time.monotonic() - started
        results.append(result)
    return results


_REFERENCE = re.compile(r'([\w$"]+\.[\w$"]+\.[\w$"]+)\.([\w$"]+)')


def _tests(graph: Graph) -> dict[str, dict[str, set[str]]]:
    """The ``unique`` and ``not_null`` tests of the project by the source column they hold: a test
    of a source's column, or of a model's column that is that column renamed."""
    found: dict[str, dict[str, set[str]]] = {}
    for node in graph.nodes.values():
        kind = node.attrs.get('test') if node.kind == 'test' else None
        if kind not in ('unique', 'not_null'):
            continue
        targets = [e.target for e in graph.out_edges(node.id) if e.kind == 'tests']
        column = graph.nodes.get(targets[0]) if targets else None
        if column is None or column.kind != 'column':
            continue
        owner = graph.parent_of(column)
        if owner is not None and owner.kind not in ('model', 'snapshot') and owner.relation:
            relation, name = str(owner.relation), column.id.rpartition('#')[2]
        else:
            matched = _REFERENCE.fullmatch(str(column.attrs.get('expression') or ''))
            if matched is None:
                continue
            relation, name = matched.group(1), matched.group(2)
        found.setdefault(relation, {}).setdefault(name.lower(), set()).add(str(kind))
    return found


def _grouped(sql: str) -> list[str]:
    """The output columns of the outermost GROUP BY, when it groups by plain columns it returns."""
    tree = sqlglot.parse_one(sql, dialect='duckdb')
    select = tree
    while isinstance(select, exp.Subquery):
        select = select.this
    if not isinstance(select, exp.Select):
        return []
    # SELECT * FROM a CTE, as dbt models end: the step it names.
    with_ = select.args.get('with_')
    while (
        isinstance(select, exp.Select)
        and len(select.expressions) == 1
        and isinstance(select.expressions[0], exp.Star)
        and isinstance(select.args.get('from_'), exp.From)
    ):
        source = select.args['from_'].this
        inner: exp.Expr | None = None
        if isinstance(source, exp.Subquery):
            inner = source.this
        elif isinstance(source, exp.Table) and not source.db and isinstance(with_, exp.With):
            inner = next((c.this for c in with_.expressions if c.alias_or_name == source.name), None)
        if not isinstance(inner, exp.Select):
            break
        with_ = inner.args.get('with_') or with_
        select = inner
    group = select.args.get('group')
    if not isinstance(select, exp.Select) or not isinstance(group, exp.Group):
        return []
    outputs = {}
    for item in select.expressions:
        inner_item = item.unalias()
        if isinstance(inner_item, exp.Column):
            outputs[inner_item.sql()] = item.alias_or_name.lower()
    names = []
    for grouped in group.expressions:
        if isinstance(grouped, exp.Column) and grouped.sql() in outputs:
            names.append(outputs[grouped.sql()])
        else:
            return []
    return names


def _safe_calls(tree: exp.Expr) -> exp.Expr:
    """``tree`` with each BigQuery ``SAFE.`` call, which sqlglot writes for DuckDB as it is, made
    the ``TRY`` call it is in DuckDB: NULL where the function fails."""

    def replace(node: exp.Expr) -> exp.Expr:
        if (
            isinstance(node, exp.Dot)
            and isinstance(node.this, (exp.Identifier, exp.Column))
            and node.this.name.upper() == 'SAFE'
            and isinstance(node.expression, exp.Func)
        ):
            return exp.Anonymous(this='TRY', expressions=[node.expression])
        return node

    return tree.transform(replace)


def _last(relation: str) -> str:
    return relation.split('.')[-1].strip('"`').lower()


def _seed(graph: Graph, relation: str, seeds: Mapping[str, list[Node]]) -> Node | None:
    """The dbt seed that loads ``relation``: the seed it is, or, for a source read through
    ``source()`` in a schema the seeds are not loaded to, the one seed of the same name."""
    node = graph.node_for_relation(relation)
    if node is not None and node.kind == 'seed':
        return node
    named = seeds.get(_last(relation), [])
    return named[0] if len(named) == 1 else None


def _compose(
    graph: Graph, contexts: Mapping[str, Any], model: Node, texts: Callable[[Node, str], str | None]
) -> tuple[list[str], dict[str, dict[str, str]], dict[str, str]]:
    """The model's query at the base and at the head, composed down to source tables named in
    ``kp_src``, the types of the columns of the sources that are seeds, and the name in ``kp_src``
    of each source relation."""
    from konstruct.analysis.seeds import _UNRENDERED, _upstream
    from konstruct.analysis.why import _Composer
    from konstruct.core.sql import PLACEHOLDER

    upstream = _upstream(graph, [model])
    seeds: dict[str, list[Node]] = {}
    for node in graph.relations():
        if node.kind == 'seed' and node.relation:
            seeds.setdefault(_last(str(node.relation)), []).append(node)
    names: dict[str, str] = {}
    seed_types: dict[str, dict[str, str]] = {}
    queries = []
    dialect = graph.meta.get('dialect')
    read = dialect if isinstance(dialect, str) else 'duckdb'
    for side in ('base', 'head'):
        context = contexts[side]
        found: dict[str, Candidate] = {}
        pending = [n for n in upstream if n.kind in ('model', 'snapshot')]
        tree: exp.Expr | None = None
        for _ in range(8):
            for node in pending:
                text = texts(node, side)
                if text is None:
                    if node.id == model.id:
                        raise LookupError(f'{graph.label(model)} does not exist at the {side}')
                    continue
                if context.renderers.get(node.id) is None and any(m in text for m in ('{%', '{#')):
                    raise LookupError(
                        f'{graph.label(node)} has Jinja that renders only with the dbt artefacts'
                    )
                sql, catalog, schema = context.model_sql(node, text)
                if PLACEHOLDER in sql or _UNRENDERED.search(sql):
                    raise LookupError(f'{graph.label(node)} calls a macro Konstruct could not render')
                found[str(node.relation or node.id)] = Candidate(node, sql, catalog, schema)
            composer = _Composer(graph, found, read, 'duckdb')
            tree = composer.query(found[str(model.relation or model.id)])
            # A model this side reads that the head's graph does not put upstream is read too.
            pending = []
            for source in composer.sources:
                other = graph.node_for_relation(source)
                if (
                    other is not None
                    and other.kind in ('model', 'snapshot')
                    and 'dbt' in other.origins
                    and source not in found
                ):
                    pending.append(other)
            if not pending:
                break
        assert tree is not None
        # Python's None where Jinja rendered a value it did not have reads as a column named None.
        if any(c.name == 'None' and not c.table for c in tree.find_all(exp.Column)):
            raise LookupError(
                f'{graph.label(model)} renders None at the {side} where a dbt var or call has no value here'
            )
        tree = _safe_calls(tree)
        index = {f'__kp_src{i}': key for key, i in composer.sources.items()}
        for table in list(tree.find_all(exp.Table)):
            found_key = index.get(table.name) if not table.db else None
            if found_key is None:
                continue
            key = found_key
            if key not in names:
                short = re.sub(r'\W', '_', key.split('.')[-1].strip('"').lower()) or 'source'
                taken = set(names.values())
                name, number = short, 2
                while name in taken:
                    name, number = f'{short}_{number}', number + 1
                names[key] = name
                seed = _seed(graph, key, seeds)
                if seed is not None:
                    text = texts(seed, side)
                    if text is not None:
                        seed_types[name] = _seed_types(text)
            alias = table.alias or table.name
            table.replace(exp.alias_(exp.table_(names[key], db=_SCHEMA), alias, table=True))
        queries.append(tree.sql(dialect='duckdb'))
    return queries, seed_types, names

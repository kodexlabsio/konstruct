"""Column-level lineage for SQL statements, built on sqlglot.

`analyse()` takes one SQL string (one or more statements) and returns, per statement, the
relation it writes (if any), the relations it reads, the physical columns each output column
is derived from, and the columns it only joins, filters or groups on.
"""

from __future__ import annotations

import datetime
import functools
import hashlib
import logging
import posixpath
import re
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Literal, NamedTuple, TypeVar

import sqlglot
from sqlglot import exp
from sqlglot.dialects.dialect import Dialect, DialectType, NormalizationStrategy
from sqlglot.errors import OptimizeError, ParseError, SqlglotError, TokenError
from sqlglot.lineage import Node as LineageNode
from sqlglot.lineage import lineage, to_node
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.resolver import Resolver
from sqlglot.optimizer.scope import Scope, build_scope
from sqlglot.schema import MappingSchema

from konstruct.core.graph import file_key, key_part, reading_key, relation_key, split_reading

# What parsing SQL can raise: sqlglot's parse functions can fail with TypeError, ValueError,
# AttributeError, IndexError or RecursionError rather than a SqlglotError, for example on `->` in
# DuckDB, `#>` in Postgres, `{:}` in BigQuery or `map(1)` in Spark.
PARSE_ERRORS: tuple[type[Exception], ...] = (
    SqlglotError,
    TypeError,
    ValueError,
    AttributeError,
    IndexError,
    RecursionError,
)

# sqlglot's warnings quote the SQL they are about (a statement it reads as a command, an
# expression it cannot type), and the CLI writes warnings to stderr, which CI keeps in its logs: a
# model's SQL can hold a password. Its errors, which Konstruct reports, are raised, not logged.
logging.getLogger('sqlglot').setLevel(logging.ERROR)

Transform = Literal['direct', 'transformed']

STAR_UNKNOWN = 'SELECT * over relations with unknown columns'
UNPARSED = 'could not parse the SQL'
"""How the error of SQL that does not parse begins; :func:`parse_problem` says where."""
LINEAGE_FAILED = 'column lineage failed'
# Marks a select item added so that a star passes a column on by name.
PASSED_ON = 'konstruct_passed_on'
_WRITTEN = 'konstruct_written'
# Marks a join written with USING, which qualify writes as an ON.
_USING = 'konstruct_using'
# Marks a query that selects a bare star, which qualify expands into the columns it selects.
_STARRED = 'konstruct_starred'
PARTIAL_COLUMNS = (STAR_UNKNOWN, LINEAGE_FAILED)
"""How the errors of a statement whose columns may not be all its relation has begin."""
UNRESOLVED = '?'
"""The expression of an output column whose lineage reaches nothing: the query it is read from
has no such column, as where a macro Konstruct could not render stands for that query's columns."""
MACRO = 'KONSTRUCT_MACRO'
"""The function the sandbox renders a call of a macro it does not know as, with its arguments."""

# dbt adapter types (and common aliases) to sqlglot dialect names.
DIALECTS: dict[str, str] = {
    'duckdb': 'duckdb',
    'postgres': 'postgres',
    'postgresql': 'postgres',
    'redshift': 'redshift',
    'snowflake': 'snowflake',
    'bigquery': 'bigquery',
    'databricks': 'databricks',
    'spark': 'spark',
    'trino': 'trino',
    'athena': 'athena',
    'sqlserver': 'tsql',
    'synapse': 'tsql',
    'fabric': 'tsql',
    'clickhouse': 'clickhouse',
    'mysql': 'mysql',
    'sqlite': 'sqlite',
    'oracle': 'oracle',
    'teradata': 'teradata',
}

# Schema columns: relation key ("catalog.db.table") -> {column: type}
SchemaColumns = Mapping[str, Mapping[str, str]]


_AGGREGATE_SQL = {
    'sum': 'SUM({})',
    'sum_boolean': 'SUM(CASE WHEN {} THEN 1 ELSE 0 END)',
    'count': 'COUNT({})',
    'count_distinct': 'COUNT(DISTINCT {})',
    'average': 'AVG({})',
    'min': 'MIN({})',
    'max': 'MAX({})',
    'median': 'MEDIAN({})',
}


def aggregate_sql(kind: str, expression: str) -> str | None:
    """A semantic layer's aggregation (``sum``, ``count_distinct``, ``average``, as dbt's semantic
    models and LookML name them) applied to ``expression``, as SQL; None for one that SQL cannot
    state without more than the expression, such as a percentile or a sum over distinct keys."""
    template = _AGGREGATE_SQL.get(kind)
    return template.format(expression) if template else None


def dialect_for(name: str | None) -> str | None:
    """The sqlglot dialect of a dbt adapter or profile type (``sqlserver`` is ``tsql``), or None
    when sqlglot has none of that name (``glue``, ``vertica``): reading SQL in a dialect sqlglot
    does not know fails, so such a type names no dialect and the SQL is read in the default."""
    if not name:
        return None
    name = name.lower()
    return DIALECTS.get(name) or (name if name in Dialect.classes else None)


_KEEPS_TEXT = frozenset({exp.DType.VARCHAR, exp.DType.NVARCHAR, exp.DType.TEXT})


def keeps_value(to: exp.Expr | None) -> bool:
    """Whether a cast to the type ``to`` gives back the number it casts: a double (eight bytes, but
    for its rounding) or BigQuery's ``BIGNUMERIC``. A decimal rounds to its places wherever the
    source has more, which the SQL does not tell (``0.1234`` as ``NUMERIC(38, 2)`` is ``0.12``), a
    ``FLOAT`` or ``REAL`` is four bytes in PostgreSQL and DuckDB, and a whole number truncates, so
    a cast to any of them is part of a formula. Text is :func:`keeps_text`."""
    return isinstance(to, exp.DataType) and to.this in (
        exp.DType.DOUBLE,
        exp.DType.UDOUBLE,
        exp.DType.BIGDECIMAL,
    )


def keeps_text(to: exp.Expr | None) -> bool:
    """Whether ``to`` is text of no set length, which keeps whether a value is there but not how it
    orders or compares (``'10' < '9'``), nor, past a dialect's own length (256 in Redshift, 30 in a
    SQL Server ``CAST``), the whole value."""
    return isinstance(to, exp.DataType) and to.this in _KEEPS_TEXT and not to.expressions


DATE_PARTS = frozenset(
    {
        'YEAR', 'ISOYEAR', 'QUARTER', 'MONTH', 'WEEK', 'ISOWEEK', 'DAY', 'DAYOFWEEK', 'DAYOFYEAR', 'HOUR',
        'MINUTE', 'SECOND', 'MILLISECOND', 'MICROSECOND',
    }
)  # fmt: skip
"""The date and time parts a truncation names, as BigQuery and the unit-first dialects write them."""
_TRUNCATIONS = (exp.DateTrunc, exp.TimestampTrunc, exp.DatetimeTrunc, exp.TimeTrunc)


def _date_part(node: exp.Expr | None, text: bool) -> exp.Expr | None:
    """The date part ``node`` names when it is one written as a name (``MONTH``, ``WEEK(MONDAY)``),
    as the unit of a truncation (as text, ``text``, the way sqlglot reads ``DATE_TRUNC``'s); else
    None."""
    if isinstance(node, exp.Column) and not node.table and node.name.upper() in DATE_PARTS:
        name = node.name.upper()
        return exp.Literal.string(name) if text else exp.var(name)
    if isinstance(node, exp.Week) and isinstance(node.this, exp.Column) and not node.this.table:
        return exp.WeekStart(this=exp.var(node.this.name.upper()))
    return None


def date_part_last(tree: exp.Expr) -> exp.Expr:
    """``tree`` with each truncation written date first and part last (BigQuery's
    ``DATE_TRUNC(order_date, MONTH)``) read that way, where SQL of no known dialect was parsed as
    the unit-first dialects write it: the part, read as a column, is the unit, and what was read
    as the unit is the value truncated. A truncation whose unit is a date part already is left as
    it is."""
    for node in list(tree.find_all(*_TRUNCATIONS)):
        unit = node.args.get('unit')
        part = _date_part(node.this, isinstance(node, exp.DateTrunc))
        if part is None or unit is None:
            continue
        if isinstance(unit, exp.Literal | exp.Var):
            if not unit.is_string and not isinstance(unit, exp.Var):
                continue
            if unit.name.upper() in DATE_PARTS:
                continue
            value: exp.Expr = exp.column(unit.name.lower())
        else:
            value = unit
        node.set('this', value)
        node.set('unit', part)
    return tree


@dataclass(frozen=True)
class ColumnSource:
    relation: str
    column: str
    transform: Transform


@dataclass
class StatementLineage:
    kind: str
    target: str | None = None
    reads: list[str] = field(default_factory=list)
    columns: dict[str, list[ColumnSource]] = field(default_factory=dict)
    references: list[tuple[str, str]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    # Each output column's expression with CTEs, subqueries and aliases inlined down to physical
    # columns, and the statement's join, filter and grouping conditions in the same form. Both
    # ignore formatting, quoting, aliases and CTE names, so `konstruct diff` can compare versions.
    expressions: dict[str, str] = field(default_factory=dict)
    conditions: list[str] = field(default_factory=list)
    # For each output column, the positions in ``conditions`` of those that sit on a query the
    # column is computed through: a filter in a CTE the column never reads does not shape its rows.
    row_conditions: dict[str, list[int]] = field(default_factory=dict)
    # For each output column, the positions in ``conditions`` of the filters on any query its value
    # is computed through, on any of its inputs: those that shape which rows it is computed from,
    # where ``row_conditions`` keeps only those that hold on all of them. A filter in a CTE beside
    # the one the column reads is in neither.
    shaped_by: dict[str, list[int]] = field(default_factory=dict)
    # The output columns whose value aggregates rows or computes a window over them: a filter of a
    # query that reads one, here or in another relation, chooses among values made from rows it
    # never saw.
    aggregated: list[str] = field(default_factory=list)
    # For each output column read from one reading of one relation, row for row, that reading's
    # name as canonical text has it (``db.main.orders#2``, or the relation for one read once): two
    # columns of the relation with the same reading come from the same rows.
    readings: dict[str, str] = field(default_factory=dict)
    # Each LEFT JOIN of a CTE or subquery grouped by the columns the join's ON sets equal to the
    # other side, which so keeps every row of that side once, where nothing outside the joined
    # query reads its values but the output columns listed (see :func:`_keyed_joins`): the
    # positions in ``conditions`` of the joined query's conditions and of the ON (``conditions``),
    # of its grouping and the ON alone (``keys``), and the output columns that read it
    # (``columns``).
    keyed_joins: list[dict[str, list[Any]]] = field(default_factory=list)
    # Whether a query of the statement selects a set-returning function (``SELECT UNNEST(tags)``),
    # which makes several rows of one with no condition to say so.
    makes_rows: bool = False
    # The relations read only on the side of an outer join that may find no row of them, with
    # that join's side (LEFT, RIGHT or FULL), and those read before a window function, QUALIFY
    # or LIMIT, with those steps: their own conditions apply there. And the relations whose every
    # column reaches the output through a SELECT * that could not be expanded, with the columns
    # it leaves out.
    nullable: dict[str, str] = field(default_factory=dict)
    read_before: dict[str, list[str]] = field(default_factory=dict)
    star_reads: dict[str, list[str]] = field(default_factory=dict)
    # The files the statement reads by a literal path, by the relation key it reads them as (see
    # :func:`files_as_relations`).
    files: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Every column of a relation a query of the statement names from the relation itself, wherever
    # it does: one a CTE selects and nothing after it reads neither reaches an output nor decides a
    # row, yet the statement fails without it. A star names none: it selects what the relation has.
    columns_read: list[tuple[str, str]] = field(default_factory=list)
    # The select items with no name, in any query of the statement, that call a macro the sandbox
    # did not know (:data:`MACRO`), as SQL: like a star, each may stand for any columns.
    macros: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            'kind': self.kind,
            'target': self.target,
            'reads': self.reads,
            'columns': {
                name: [[s.relation, s.column, s.transform] for s in sources]
                for name, sources in self.columns.items()
            },
            'references': [list(r) for r in self.references],
            'errors': self.errors,
            'expressions': self.expressions,
            'conditions': self.conditions,
            'row_conditions': self.row_conditions,
            'shaped_by': self.shaped_by,
            'aggregated': self.aggregated,
            'readings': self.readings,
            'keyed_joins': self.keyed_joins,
            'makes_rows': self.makes_rows,
            'nullable': self.nullable,
            'read_before': self.read_before,
            'star_reads': self.star_reads,
            'files': self.files,
            'columns_read': [list(r) for r in self.columns_read],
            'macros': self.macros,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> StatementLineage:
        return cls(
            kind=data['kind'],
            target=data.get('target'),
            reads=list(data.get('reads', [])),
            columns={
                name: [ColumnSource(r, c, t) for r, c, t in sources]
                for name, sources in data.get('columns', {}).items()
            },
            references=[(r, c) for r, c in data.get('references', [])],
            errors=list(data.get('errors', [])),
            expressions=dict(data.get('expressions', {})),
            conditions=list(data.get('conditions', [])),
            row_conditions={k: list(v) for k, v in data.get('row_conditions', {}).items()},
            shaped_by={k: list(v) for k, v in data.get('shaped_by', {}).items()},
            aggregated=list(data.get('aggregated', [])),
            readings=dict(data.get('readings', {})),
            keyed_joins=[{k: list(v) for k, v in j.items()} for j in data.get('keyed_joins', [])],
            makes_rows=bool(data.get('makes_rows', False)),
            nullable=dict(data.get('nullable', {})),
            read_before={k: list(v) for k, v in data.get('read_before', {}).items()},
            star_reads={k: list(v) for k, v in data.get('star_reads', {}).items()},
            files={k: dict(v) for k, v in data.get('files', {}).items()},
            columns_read=[(r, c) for r, c in data.get('columns_read', [])],
            macros=list(data.get('macros', [])),
        )


_JINJA_EXPR = re.compile(r"(['\"]?)\{\{.*?\}\}(['\"]?)", re.DOTALL)
_JINJA_BLOCK = re.compile(r'\{%.*?%\}|\{#.*?#\}', re.DOTALL)
PLACEHOLDER = '__konstruct__'
DIGEST = 'KONSTRUCT_DIGEST'
"""The function a canonical expression too long to print in full is named by, with its digest."""
MAX_READINGS = 16_384
"""The most times a statement may read one relation, through CTEs that more than one reference
reads (each CTE joined to itself doubles the readings of what it reads), for its column lineage
to be worked out: each column's lineage walks every reading, and the cost doubles with each level
(on a four-core cloud machine, 1,024 readings take 0.3 s, 8,192 take 3.3 s and 190 MB, 16,384 take
7 s and 300 MB, and a few levels more take minutes and gigabytes). Past it the statement's column
lineage fails, naming the relation and the count."""
MAX_CANONICAL = 20_000
"""The longest canonical expression of one column printed in full."""


def strip_templating(sql: str) -> str:
    """Replace Jinja expressions with placeholders and drop Jinja blocks and comments.

    Good enough for Airflow-style ``{{ ds }}`` parameters; dbt models are read compiled. A
    template next to a dot is part of a name, so it becomes an identifier; anywhere else it
    becomes a string literal.
    """

    def replace(match: re.Match[str]) -> str:
        before = sql[match.start() - 1] if match.start() > 0 else ''
        after = sql[match.end()] if match.end() < len(sql) else ''
        open_quote, close_quote = match.group(1), match.group(2)
        if open_quote == '"' or before == '.' or after == '.':
            return f'{open_quote}{PLACEHOLDER}{close_quote}'
        return f"'{PLACEHOLDER}'"

    return _JINJA_BLOCK.sub('', _JINJA_EXPR.sub(replace, sql))


def build_schema(columns: SchemaColumns, dialect: DialectType) -> MappingSchema:
    """A sqlglot schema with every relation at catalog.db.table depth.

    Its names are matched whatever their case, quoted or not, as Konstruct matches identifiers: a
    build lists them in lower case, while qualify folds Snowflake's unquoted names to upper case and
    keeps a quoted name as written. The names are put in lower case here, once, rather than
    normalised by sqlglot, which costs as much as the rest of an analysis on a large schema; the
    query's are put in lower case by the same case-insensitive dialect when it is qualified.
    """
    nested: dict[str, Any] = {}
    for key, cols in columns.items():
        parts = key.split('.')
        if len(parts) == 2:
            parts = ['', *parts]
        elif len(parts) == 1:
            parts = ['', '', *parts]
        if len(parts) != 3 or not cols:
            continue
        catalog, db, table = (part.lower() for part in parts)
        nested.setdefault(catalog, {}).setdefault(db, {})[table] = {
            name.lower(): _safe_type(dtype, dialect) for name, dtype in cols.items()
        }
    return MappingSchema(nested, dialect=case_insensitive(dialect), normalize=False)


_CASE_INSENSITIVE: dict[type[Dialect], Dialect] = {}


def case_insensitive(dialect: DialectType) -> Dialect:
    """``dialect`` with names that match in any case, made once per dialect."""
    resolved = Dialect.get_or_raise(dialect)
    found = _CASE_INSENSITIVE.get(type(resolved))
    if found is None:
        found = type(resolved)(normalization_strategy=NormalizationStrategy.CASE_INSENSITIVE)
        _CASE_INSENSITIVE[type(resolved)] = found
    return found


# Every analysis builds the schema of the whole project, so each type would be parsed once per
# column per statement; a project has few distinct types.
@functools.lru_cache(maxsize=65536)
def _safe_type(dtype: str | None, dialect: DialectType) -> str:
    if not dtype:
        return 'UNKNOWN'
    try:
        exp.DataType.build(dtype, dialect=dialect)
    except (SqlglotError, ValueError):
        return 'UNKNOWN'
    return dtype


def table_key(table: exp.Table, default_catalog: str | None, default_db: str | None) -> str:
    return relation_key(
        table.catalog or (default_catalog if table.db or default_db else None),
        table.db or default_db,
        table.name,
    )


def relations_named(
    sql: str,
    *,
    dialect: str | None = None,
    default_catalog: str | None = None,
    default_db: str | None = None,
    base: str = '',
) -> list[str]:
    """The keys of the relations ``sql`` names, as :func:`analyse` reads them, or none if it does
    not parse. Only these relations' columns can change what the analysis finds."""
    try:
        resolved = Dialect.get_or_raise(dialect)
        statements = sqlglot.parse(sql, dialect=resolved)
    except PARSE_ERRORS:
        return []
    found: set[str] = set()
    for statement in statements:
        if statement is None:
            continue
        found.update(files_as_relations(statement, resolved, base))
        found.update(
            table_key(t, default_catalog, default_db) for t in statement.find_all(exp.Table) if t.name
        )
    return sorted(found)


# The table functions that read files, by the format of the files they read.
_FILE_READERS = {
    'read_parquet': 'parquet',
    'parquet_scan': 'parquet',
    'read_csv': 'csv',
    'read_csv_auto': 'csv',
    'read_json': 'json',
    'read_json_auto': 'json',
    'read_ndjson': 'json',
    'read_ndjson_auto': 'json',
}
# The options of a read that leave its columns those of its first file, and those that give them.
_PLAIN_OPTIONS = frozenset(
    {
        'header',
        'delim',
        'sep',
        'delimiter',
        'columns',
        'names',
        'column_names',
        'types',
        'dtypes',
        'quote',
        'escape',
        'nullstr',
        'null_padding',
        'ignore_errors',
        'sample_size',
        'dateformat',
        'timestampformat',
        'compression',
        'encoding',
        'new_line',
        'parallel',
        'binary_as_string',
    }
)
_REMOTE = re.compile(r'^[a-z][a-z0-9+.-]*://|^[a-z]:[\\/]', re.IGNORECASE)
_MAY_READ_FILES = re.compile(r'\b(?:' + '|'.join(_FILE_READERS) + r')\b', re.IGNORECASE)
"""Text without which SQL reads no file, so most SQL is never parsed to look for one."""


def may_read_files(sql: str) -> bool:
    """Whether ``sql`` may read files by their path (see :func:`files_as_relations`)."""
    return _MAY_READ_FILES.search(sql) is not None


def files_read(sql: str, *, dialect: str | None = None, base: str = '') -> dict[str, dict[str, Any]]:
    """The files ``sql`` reads by a literal path, by their relation key, as
    :attr:`StatementLineage.files` holds them; none if it does not parse."""
    if not may_read_files(sql):
        return {}
    try:
        resolved = Dialect.get_or_raise(dialect)
        statements = sqlglot.parse(sql, dialect=resolved)
    except PARSE_ERRORS:
        return {}
    found: dict[str, dict[str, Any]] = {}
    for statement in statements:
        if statement is not None:
            found.update(files_as_relations(statement, resolved, base))
    return found


def files_as_relations(tree: exp.Expr, dialect: DialectType, base: str = '') -> dict[str, dict[str, Any]]:
    """Name each read of files by a literal path in ``tree`` as a relation of its own, in place,
    and return what each is, by its key (:func:`konstruct.core.graph.file_key`): its ``format``,
    its ``paths``, and the ``columns`` the call lists (``read_csv(..., columns={'a': 'INT'})``,
    ``names=[...]``) with their types, empty where it gives none, ``complete`` when they are all
    the files have, and a CSV reader's ``delimiter`` and ``header``.

    A table function such as ``read_parquet('data/sales/*.parquet')``, DuckDB's ``read_csv`` and
    ``read_json`` read files, whose rows are of no relation the warehouse has; named so, the
    files are a relation like any other, and two queries that read the same files read the same
    relation. Spark's ``parquet.`path``` stays a table, as it was named before. A path that is not a
    literal (a parameter, or an expression computed when the query runs) is left as it is. A local
    path relative to the folder ``base`` (a dbt project's, from the repository's root) is taken
    from the repository's root, as the reader would find it from there."""
    found: dict[str, dict[str, Any]] = {}
    for table in list(tree.find_all(exp.Table)):
        named = file_relation(table, dialect, base)
        if named is None:
            continue
        key, read = named
        found.setdefault(key, read)
        _, fmt, last = key.split('.', 2)
        table.set('this', exp.to_identifier(last, quoted=True))
        table.set('db', exp.to_identifier(fmt))
        table.set('catalog', exp.to_identifier('file'))
    return found


def file_relation(
    table: exp.Table, dialect: DialectType, base: str = ''
) -> tuple[str, dict[str, Any]] | None:
    """The key of the files ``table`` reads by a literal path, and what they are (see
    :func:`files_as_relations`), or None where it reads none."""
    read = _file_read(table, base)
    return None if read is None else (file_key(read['format'], read['paths']), read)


def _file_read(table: exp.Table, base: str) -> dict[str, Any] | None:
    this = table.this
    if not isinstance(this, exp.Func):
        return None
    name = this.name if isinstance(this, exp.Anonymous) else this.sql_name()
    fmt = _FILE_READERS.get(name.lower())
    if fmt is None:
        return None
    # An anonymous function's ``this`` is its name; a known reader's is its first argument.
    first = None if isinstance(this, exp.Anonymous) else this.args.get('this')
    arguments = [a for a in (first, *this.expressions) if isinstance(a, exp.Expr)]
    if not arguments:
        return None
    paths = _literal_strings(arguments[0])
    if not paths:
        return None
    read: dict[str, Any] = {
        'format': fmt,
        'paths': [_located(p, base) for p in paths],
        'columns': [],
        'complete': False,
        'extra': False,
    }
    for option in arguments[1:]:
        if not isinstance(option, (exp.EQ, exp.PropertyEQ)):
            continue
        named, value = option.this.name.lower(), option.expression
        # An option that adds columns (a partition key, the file's name) or takes them from every
        # file makes the call's columns more than the first file's.
        if named not in _PLAIN_OPTIONS:
            read['extra'] = True
        # DuckDB computes an option that is not a literal of the form it expects, so what it gives
        # the columns is not known: the read is not plain.
        if named == 'columns':
            if isinstance(value, exp.Struct) and all(
                isinstance(p, exp.PropertyEQ) for p in value.expressions
            ):
                read['columns'] = [
                    [p.this.name, p.expression.name if isinstance(p.expression, exp.Literal) else '']
                    for p in value.expressions
                ]
                read['complete'] = True
            else:
                read['extra'] = True
        elif named in ('names', 'column_names'):
            listed = _literal_strings(value)
            if not listed:
                read['extra'] = True
            elif not read['complete']:
                read['columns'] = [[n, ''] for n in listed]
        elif fmt == 'csv' and named in ('delim', 'sep', 'delimiter'):
            if isinstance(value, exp.Literal):
                read['delimiter'] = value.name
            else:
                read['extra'] = True
        elif fmt == 'csv' and named == 'header':
            if isinstance(value, exp.Boolean):
                read['header'] = bool(value.this)
            else:
                read['extra'] = True
    return read


def plain_read(read: Mapping[str, Any]) -> bool:
    """Whether a read of files (as :func:`files_as_relations` describes it) leaves their columns
    those of the first file: it lists none, takes none from every file or adds none (a partition
    key, the file's name), and reads the first record of a CSV file as names, by the delimiter the
    record suggests."""
    return not (read['columns'] or read['extra'] or 'delimiter' in read or not read.get('header', True))


def _literal_strings(node: exp.Expr) -> list[str]:
    """The strings of a string literal, or of an array of them; none for anything else, or for a
    template left unrendered."""
    items = node.expressions if isinstance(node, exp.Array) else [node]
    if not items or not all(isinstance(i, exp.Literal) and i.is_string and i.name for i in items):
        return []
    texts = [i.name for i in items]
    return [] if any(PLACEHOLDER in t or '{{' in t or '{%' in t for t in texts) else texts


def is_local_path(path: str) -> bool:
    """Whether ``path`` names files under the repository's root: not a URL, an absolute path, one
    from the home folder, with a drive or backslash, or that leaves the root."""
    return bool(path) and not path.startswith(('/', '~', '..')) and ':' not in path and '\\' not in path


def _located(path: str, base: str) -> str:
    """``path`` from the repository's root where it is local and relative to ``base``, and as it
    is otherwise (a URL, an absolute path, a path from the home folder)."""
    if _REMOTE.match(path) or path.startswith(('~', '\\')):
        return path
    if path.startswith('/'):
        # ``//a//b`` is ``/a/b`` to every file system that matters here, so one key names the files.
        return '/' + '/'.join(part for part in path.split('/') if part)
    joined = posixpath.normpath(posixpath.join(base, path.replace('\\', '/')))
    return '' if joined == '.' else joined


def _unnamed_as_empty_string(tree: exp.Expr) -> None:
    """Read a column named by a quoted name with no characters as the empty string: no dialect
    accepts such a name, and BigQuery writes the empty string so (``nullif(a, "")``), which a
    project read with no adapter known parses as a name."""
    for column in list(tree.find_all(exp.Column)):
        name = column.this
        if not column.table and isinstance(name, exp.Identifier) and name.quoted and name.this == '':
            column.replace(exp.Literal.string(''))


def analyse(
    sql: str,
    *,
    dialect: str | None = None,
    schema: SchemaColumns | None = None,
    default_catalog: str | None = None,
    default_db: str | None = None,
    target: str | None = None,
    guessed: Collection[str] = (),
    base: str = '',
) -> list[StatementLineage]:
    """Analyse every statement in ``sql``.

    ``target`` names the relation a bare SELECT writes (a dbt model's relation). Relations
    created by earlier statements become part of the schema for later ones. ``guessed`` names the
    relations of ``schema`` whose columns are only those other queries were seen to read: they place
    a column, but are not taken to be all the columns the relation has. Files read by a literal
    path are relations of their own (see :func:`files_as_relations`), a local path relative to the
    folder ``base`` from the repository's root; the columns a read lists are theirs.
    """
    known: dict[str, dict[str, str]] = {k: dict(v) for k, v in (schema or {}).items()}
    partial = {key.lower() for key in guessed}
    # One dialect object for the whole analysis: sqlglot otherwise builds a new one for every parse
    # and every expression it prints.
    resolved = Dialect.get_or_raise(dialect)
    try:
        statements = [s for s in sqlglot.parse(sql, dialect=resolved) if s is not None]
    except PARSE_ERRORS as error:
        return [
            StatementLineage(
                kind='unparsed', target=target, errors=[f'{UNPARSED} {parse_problem(error, sql, dialect)}']
            )
        ]
    if dialect is None:
        # With no dialect known (a dbt project read from its files, with no adapter), a
        # truncation may be written either way round; the column it reads is the one truncated.
        statements = [date_part_last(s) for s in statements]
    for statement in statements:
        _unnamed_as_empty_string(statement)

    results: list[StatementLineage] = []
    for statement in statements:
        files = files_as_relations(statement, resolved, base)
        # A call's own list of columns is the columns of that call alone, whatever the files hold.
        before = {k: (known.get(k), k in partial) for k, read in files.items() if read['columns']}
        for key, read in files.items():
            if read['columns']:
                known[key] = {name: dtype or 'UNKNOWN' for name, dtype in read['columns']}
                if read['complete']:
                    partial.discard(key)
                else:
                    partial.add(key)
        result = _analyse_statement(statement, resolved, known, partial, default_catalog, default_db, target)
        for key, (kept, was_partial) in before.items():
            if kept is None:
                known.pop(key, None)
            else:
                known[key] = kept
            partial.discard(key)
            if was_partial:
                partial.add(key)
        if result is None:
            continue
        result.files = {k: read for k, read in files.items() if k in result.reads or k == result.target}
        if result.target and result.columns and (result.target not in known or result.target in partial):
            known[result.target] = dict.fromkeys(result.columns, 'UNKNOWN')
            partial.discard(result.target)
        results.append(result)
    return results


_MISSING_KEYWORD = re.compile(r"^Required keyword: '\w+' missing for <class '[\w.]*?(\w+)'>$")
_TOKENISING = re.compile(
    r'^(?:Missing (?P<missing>\S+)|(?P<numeric>Numeric string)[^:]*) from \d+:(?P<at>\d+)$'
)
"""What sqlglot's tokenizer says stopped it, and where in the SQL, counted in characters."""


def parse_problem(error: Exception, sql: str, dialect: str | None) -> str:
    """Where ``sql`` fails to parse, in words: the line, the column, the dialect and, where it names
    nothing of the parser's own, the reason (``at line 63, column 29 (dialect bigquery): Expected
    AS after CAST``; ``could not tokenise it, as the ' there is never closed``). Neither the
    parser's classes nor the SQL around the error are shown: the SQL can hold a password, and its
    text would be written to REPORT.md."""
    line: int | None = None
    column: int | None = None
    reason = ''
    if isinstance(error, TokenError):
        cause = _TOKENISING.match(str(error.__context__ or ''))
        at: int | None = int(cause['at']) if cause else None
        if at is None and error.start is not None and error.end is not None:
            at = (error.start + error.end) // 2
        if at is not None and sql:
            at = min(at, len(sql))
            line = sql.count('\n', 0, at) + 1
            column = at - sql.rfind('\n', 0, at) if cause else None
        reason = 'could not tokenise it'
        if cause and cause['missing']:
            reason += f', as the {cause["missing"]} there is never closed'
        elif cause:
            reason += ', as a number there holds a character its base does not allow'
    elif isinstance(error, ParseError) and error.errors:
        first = error.errors[0]
        line = first.get('line') if isinstance(first.get('line'), int) else None
        column = first.get('col') if isinstance(first.get('col'), int) and line else None
        reason = str(first.get('description') or '').strip()
        missing = _MISSING_KEYWORD.match(reason)
        if missing:
            reason = f'{missing[1].upper()} is missing a required part'
        elif '<' in reason or 'sqlglot' in reason or '\n' in reason:
            reason = ''
    where = f'at line {line}{f", column {column}" if column else ""} ' if line else ''
    return f'{where}(dialect {dialect or "not set"})' + (f': {reason}' if reason else '')


_QUOTED_QUERY = re.compile(r'\b(?:SELECT|WITH)\b')
"""Where sqlglot's message of a failed lineage begins to quote the query, which it writes in upper
case (``... with index 14 in query: SELECT ...``)."""


def lineage_problem(error: Exception) -> str:
    """Why column lineage failed, from the first line of ``error``, without the query some of
    sqlglot's messages quote whole: the SQL can hold a password, and its text would be written to
    REPORT.md (``Cannot find column's source with index 14 in the query``)."""
    text = _first_line(error)
    quoted = _QUOTED_QUERY.search(text)
    if quoted is None:
        return text
    head = re.sub(r'\s+in(?:\s+query)?$', '', text[: quoted.start()].rstrip(' :('))
    return f'{head} in the query' if head else 'the query could not be read'


def _first_line(error: Exception, sql: str = '') -> str:
    """The first line of an error's message, which is what a problem shows of it. sqlglot's
    tokenizer quotes the hundred characters around where it stopped, which can hold a password
    and would be written to REPORT.md, so its error gives the line of ``sql`` instead."""
    if isinstance(error, TokenError):
        if error.start is None or error.end is None or not sql:
            return 'Error tokenizing the SQL'
        line = sql.count('\n', 0, (error.start + error.end) // 2) + 1
        return f'Error tokenizing the SQL near line {line}'
    text = str(error).strip()
    return text.splitlines()[0] if text else type(error).__name__


def _analyse_statement(
    statement: exp.Expr,
    dialect: DialectType,
    known: SchemaColumns,
    partial: Collection[str],
    default_catalog: str | None,
    default_db: str | None,
    target: str | None,
) -> StatementLineage | None:
    query: exp.Expr | None = None
    out_names: list[str] | None = None
    kind = type(statement).__name__.lower()
    write: exp.Table | None = None

    if isinstance(statement, exp.Query):
        query, kind = statement, 'select'
    elif isinstance(statement, exp.Create):
        if str(statement.args.get('kind') or '').upper() not in ('TABLE', 'VIEW'):
            return None
        this = statement.this
        write = this.this if isinstance(this, exp.Schema) else this
        if isinstance(this, exp.Schema):
            out_names = [c.name for c in this.expressions if isinstance(c, exp.ColumnDef)] or None
        expression = statement.expression
        query = expression if isinstance(expression, exp.Query) else None
        kind = f'create_{(statement.args.get("kind") or "table").lower()}'
        if kind == 'create_view' and statement.find(exp.MaterializedProperty) is not None:
            # A materialised view holds rows of its own, as a table does.
            kind = 'create_materialized_view'
        if query is None and not isinstance(write, exp.Table):
            return None
    elif isinstance(statement, exp.Insert):
        this = statement.this
        write = this.this if isinstance(this, exp.Schema) else this
        if isinstance(this, exp.Schema):
            out_names = [c.name for c in this.expressions] or None
        expression = statement.expression
        query = expression if isinstance(expression, exp.Query) else None
    elif isinstance(statement, (exp.Merge, exp.Update, exp.Delete, exp.Copy)):
        this = statement.this
        write = this if isinstance(this, exp.Table) else None
    else:
        return None

    write_key = table_key(write, default_catalog, default_db) if isinstance(write, exp.Table) else target
    result = StatementLineage(kind=kind, target=write_key)

    ctes = {cte.alias_or_name.lower() for cte in statement.find_all(exp.CTE)}
    reads: list[str] = []
    for table in statement.find_all(exp.Table):
        if table is write or (not table.db and table.name.lower() in ctes) or not table.name:
            continue
        key = table_key(table, default_catalog, default_db)
        if key != write_key and key not in reads:
            reads.append(key)
    result.reads = reads

    if query is None:
        return result

    try:
        _column_lineage(query, dialect, known, partial, default_catalog, default_db, out_names, result)
    # An AssertionError is one of sqlglot's internal checks, as on a position over a star qualify
    # cannot expand or a subquery that is not a query.
    except (
        SqlglotError,
        ValueError,
        KeyError,
        IndexError,
        AttributeError,
        RecursionError,
        AssertionError,
    ) as error:
        result.errors.append(f'{LINEAGE_FAILED}: {lineage_problem(error)}')
    return result


def _column_lineage(
    query: exp.Expr,
    dialect: DialectType,
    known: SchemaColumns,
    partial: Collection[str],
    default_catalog: str | None,
    default_db: str | None,
    out_names: list[str] | None,
    result: StatementLineage,
) -> None:
    # The columns the SQL names itself, before qualify expands its stars into columns of the
    # relations as the schema has them, which a changed relation no longer has.
    for column in query.find_all(exp.Column):
        column.meta[_WRITTEN] = True
    # A column a star leaves out, renames or replaces is named too, though it is selected by name
    # nowhere once the star is expanded: ``SELECT * EXCLUDE (total)`` fails without total.
    spared: list[tuple[exp.Select, str | None, list[str]]] = []
    for star in query.find_all(exp.Star):
        names = [
            *(c.name for c in star.args.get('except_') or [] if isinstance(c, exp.Column)),
            *(r.this.name for r in star.args.get('rename') or [] if isinstance(r, exp.Alias)),
            *(r.alias for r in star.args.get('replace') or [] if isinstance(r, exp.Alias)),
        ]
        select = star.find_ancestor(exp.Select)
        if names and select is not None:
            spared.append((select, star.parent.table if isinstance(star.parent, exp.Column) else None, names))
    # Names match whatever their case, as in the schema: Snowflake would fold the query's unquoted
    # names to upper case and keep its quoted ones as written.
    dialect = case_insensitive(dialect)
    qualify_kwargs: dict[str, Any] = {
        'dialect': dialect,
        'validate_qualify_columns': False,
        'identify': False,
    }
    if default_db:
        qualify_kwargs['db'] = default_db
        if default_catalog:
            qualify_kwargs['catalog'] = default_catalog
    # A bind parameter (`from ?`) or a Snowflake stage (`from @stage`) where a relation's name belongs
    # names nothing a schema can hold, and qualify cannot normalise it.
    if any(
        isinstance(part, (exp.Placeholder, exp.Var)) for t in query.find_all(exp.Table) for part in t.parts
    ):
        result.errors.append(f'{LINEAGE_FAILED}: a relation is named by a parameter or a stage')
        return
    # A relation whose columns are only guessed may have others, so naming treats them as unknown.
    known_columns = {
        key.lower(): {c.lower() for c in columns}
        for key, columns in known.items()
        if columns and key.lower() not in partial
    }
    named: dict[str, set[str]] = {}
    # Relations whose columns are only guessed that a star expands over: what it selects may not be
    # all there is.
    guessed_stars: set[str] = set()
    unlisted: set[str] = set()
    if any(read not in known_columns for read in result.reads):
        result.errors += _name_unknown_columns(
            query,
            Dialect.get_or_raise(dialect),
            known_columns,
            default_catalog,
            default_db,
            {key.lower() for key, columns in known.items() if columns},
            named,
            guessed_stars,
            unlisted,
        )
    # The columns of a relation whose columns are only guessed are those, and those the query was
    # just found to name: the schema places them and expands a star to them, and none is missing.
    widened = {
        key: {**columns, **dict.fromkeys(sorted(named.get(key.lower(), set()) - set(columns)), 'UNKNOWN')}
        if key.lower() in partial
        else columns
        for key, columns in known.items()
        if key.lower() not in unlisted
    }
    schema = build_schema(widened, dialect)
    qualify_kwargs['schema'] = schema
    # The statement was parsed for this analysis alone and is not read again, so it is qualified in
    # place rather than copied first. qualify names an unaliased relation's alias after it and
    # parses that name again as SQL, so a name such as "a;b" reads as two statements and sqlglot
    # raises a TypeError rather than one of its own errors. Only the call is guarded, so that a
    # TypeError in Konstruct's own code below still raises.
    for join in query.find_all(exp.Join):
        if join.args.get('using'):
            join.meta[_USING] = True
    for select in query.find_all(exp.Select):
        if any(isinstance(item, exp.Star) for item in select.expressions):
            select.meta[_STARRED] = True
    try:
        qualified = qualify(query, **qualify_kwargs)
    except TypeError as error:
        raise OptimizeError(_first_line(error)) from error
    scope = build_scope(qualified)
    if scope is None:
        result.errors.append(f'{LINEAGE_FAILED}: not a query')
        return
    for inner in scope.traverse():
        _spell_out_group_by_all(inner.expression)
        _select_through_laterals(inner)
        _using_after_commas(inner, schema)
    result.macros = _unnamed_macros(scope, dialect)
    counts = Readings(scope, Canonical(dialect, default_catalog, default_db).key).counts()
    most = max(counts.items(), key=lambda item: (item[1], item[0]), default=None)
    if most is not None and most[1] > MAX_READINGS:
        result.errors.append(
            f'{LINEAGE_FAILED}: reads {most[0]} {most[1]:,} times through CTEs referenced more than once '
            f'(more than {MAX_READINGS:,})'
        )
        return

    # trim_selects only tidies node labels, at the cost of copying the query for every node.
    nodes = lineage(
        None, qualified, schema=schema, dialect=dialect, scope=scope, copy=False, trim_selects=False
    )
    if out_names is not None and len(out_names) != len(nodes):
        result.errors.append('INSERT column list does not match the SELECT list')
        out_names = None

    star_tables = [table_key(t, default_catalog, default_db) for t in _unexpanded_star_tables(scope)]
    star_tables += guessed_stars
    for index, (name, node) in enumerate(nodes.items()):
        if name == '*':
            continue
        out_name = (out_names[index] if out_names else name).lower()
        sources: list[ColumnSource] = []
        for leaf, transform, asked_for, path in _leaves(node):
            source = _leaf_source(leaf, asked_for, transform, default_catalog, default_db, path)
            if source and source not in sources:
                sources.append(source)
        result.columns[out_name] = sources
    if star_tables:
        result.errors.append(f'{STAR_UNKNOWN}: ' + ', '.join(sorted(set(star_tables))))

    tracer = _Tracer(dialect)
    owners = _Sources(scope)
    made = _made_rows(scope)
    result.references = _references(scope, owners, tracer, dialect, schema, default_catalog, default_db, made)
    result.columns_read = _columns_read(scope, owners, default_catalog, default_db)
    if spared:
        result.columns_read = sorted(
            {*result.columns_read, *_spared(scope, spared, tracer, schema, default_catalog, default_db)}
        )
    canon = Canonical(dialect, default_catalog, default_db)
    canon.tracer, canon.schema = tracer, schema
    canon.prepare(scope)
    for index, (name, node) in enumerate(nodes.items()):
        if name != '*':
            out_name = (out_names[index] if out_names else name).lower()
            result.expressions[out_name] = _unbracket(canon.node(node))

    def key(table: exp.Table) -> str:
        return table_key(table, default_catalog, default_db)

    scopes = _scopes(scope, lambda table, _: key(table))
    result.conditions = canon.conditions(scope, schema, scopes, made)
    if canon.repeated:
        scopes = _named_readings(canon, scope, key, result)
    result.nullable, result.read_before, result.star_reads = scopes.nullable, scopes.read_before, scopes.stars
    _keyed_joins(canon, scope, nodes, out_names, result)
    _claims(canon, nodes, out_names, result)
    result.makes_rows = any(made.values())


UNNAMED = re.compile(r'_col_\d+')
"""The name sqlglot gives a selected expression the SQL leaves unnamed."""


def _unnamed_macros(root: Scope, dialect: DialectType) -> list[str]:
    """The select items of every query under ``root`` that the SQL leaves unnamed and that call
    :data:`MACRO` (see :attr:`StatementLineage.macros`)."""
    return [
        item.this.sql(dialect=dialect, comments=False)
        for inner in root.traverse()
        if isinstance(inner.expression, exp.Select)
        for item in inner.expression.selects
        if isinstance(item, exp.Alias)
        and UNNAMED.fullmatch(item.alias)
        and any(call.name.upper() == MACRO for call in item.find_all(exp.Anonymous))
    ]


def _made_rows(root: Scope) -> dict[int, list[exp.Expr]]:
    """The calls of a set-returning function each SELECT of the statement selects (see
    :func:`set_returning`), by the query's id: found once for the conditions, the references and
    :attr:`StatementLineage.makes_rows`, as a walk of every column each time costs."""
    return {
        id(inner.expression): [call for item in inner.expression.selects for call in set_returning(item)]
        for inner in root.traverse()
        if isinstance(inner.expression, exp.Select)
    }


class Readings:
    """How many times a statement reads each relation: once for each place that names it, times
    the readings of the query it is in, where a CTE is read once for each reference to it. Linear
    in the statement's scopes, so it bounds the work before any column's lineage walks them."""

    def __init__(self, root: Scope, key: Callable[[exp.Table], str]) -> None:
        self.referrers: dict[int, list[Scope]] = defaultdict(list)
        self.references: dict[int, int] = {}  # by the id of each reference to a CTE, the CTE's scope
        self.tables: dict[int, tuple[exp.Table, Scope]] = {}
        for scope in root.traverse():
            for table, source in scope.selected_sources.values():
                if isinstance(source, Scope) and source.is_cte and isinstance(table, exp.Table):
                    self.referrers[id(source)].append(scope)
                    self.references[id(table)] = id(source)
            for source in scope.sources.values():
                if isinstance(source, exp.Table) and isinstance(source.this, (exp.Identifier, exp.Func)):
                    self.tables.setdefault(id(source), (source, scope))
        self.keys = {i: key(t) for i, (t, _) in self.tables.items()}
        self.reach: dict[int, int] = {}

    def reached(self, scope: Scope) -> int:
        """How many times the statement reads the rows of ``scope``."""
        reach = self.reach
        if id(scope) not in reach:
            reach[id(scope)] = 1  # a recursive CTE reads itself
            if scope.is_cte:
                reach[id(scope)] = sum(self.reached(r) for r in self.referrers.get(id(scope), [])) or 1
            elif scope.parent is not None:
                reach[id(scope)] = self.reached(scope.parent)
        return reach[id(scope)]

    def counts(self) -> Counter[str]:
        """The readings of each relation, by its key."""
        totals: Counter[str] = Counter()
        for i, (_, scope) in self.tables.items():
            totals[self.keys[i]] += self.reached(scope)
        return totals


def _named_readings(
    canon: Canonical, root: Scope, key: Callable[[exp.Table], str], result: StatementLineage
) -> _Scopes:
    """Name every reading of a relation ``root`` reads more than once in ``result``'s conditions and
    formulas (see :meth:`Canonical.name_readings`), and what the statement says of each reading
    beyond them: ``o LEFT JOIN p`` is not ``o RIGHT JOIN p``, nor ``SELECT o.*`` ``SELECT p.*``.
    The statement's scopes, with each table keyed by its reading."""

    # The readings of each relation the statement makes, as its scopes are walked: through each
    # reference to a CTE referenced more than once, the CTE's tables are read once more.
    tokens: dict[str, set[str]] = defaultdict(set)

    def reading(table: exp.Table, path: str) -> str:
        if id(table) not in canon.repeated:
            return key(table)
        token = canon.relation(table, path)
        tokens[canon.relations[token]].add(token)
        return token

    scopes = _scopes(root, reading, canon.segment)
    canon.name_readings(
        [
            *result.conditions,
            *(f'{k}: {v}' for k, v in result.expressions.items()),
            *(f'NULLABLE {side}: {k}' for k, side in scopes.nullable.items()),
            *(f'BEFORE {", ".join(steps)}: {k}' for k, steps in scopes.read_before.items()),
            *(f'STAR {", ".join(sorted(left))}: {k}.*' for k, left in scopes.stars.items()),
        ]
    )
    result.expressions = {k: canon.rename(v) for k, v in result.expressions.items()}
    conditions = {canon.rename(c) for c in result.conditions}
    readings = {relation: {canon.reading_of(t) for t in named} for relation, named in tokens.items()}
    scopes.nullable = _by_relation({canon.reading_of(k): v for k, v in scopes.nullable.items()}, readings)
    scopes.read_before = _by_relation(
        {canon.reading_of(k): v for k, v in scopes.read_before.items()}, readings
    )
    scopes.stars = _by_relation({canon.reading_of(k): v for k, v in scopes.stars.items()}, readings)
    # Which reading a star passes on is which rows' columns the statement returns.
    for name, left in scopes.stars.items():
        if split_reading(name)[1]:
            except_ = f' EXCLUDE ({", ".join(sorted(left))})' if left else ''
            conditions.add(f'SELECT: {_sql_name(name, canon.dialect)}.*{except_}')
    result.conditions = sorted(conditions)
    return scopes


def _by_relation(found: dict[str, _V], readings: Mapping[str, set[str]]) -> dict[str, _V]:
    """``found`` with what it says of each reading of a relation keyed by the relation where it
    says the same of every reading, as of a relation read once: only a difference between
    readings needs them."""
    for relation, names in readings.items():
        values = [found.get(name) for name in names]
        first = values[0]
        if first is not None and all(v == first for v in values):
            for name in names:
                del found[name]
            found[relation] = first
    return found


def _claims(
    canon: Canonical, nodes: Mapping[str, LineageNode], out_names: list[str] | None, result: StatementLineage
) -> None:
    """What the statement shows of each output column's rows, in its conditions as printed, readings
    named: which conditions hold on every source row (``row_conditions``), whether it aggregates
    rows or computes a window over them, and the one reading of a table it is read from, if one.
    A left join that reads each row once (``keyed_joins``) shapes the columns that do not read it
    only by its keys, however many rows they count."""
    rename = canon.rename if canon.repeated else (lambda text: text)
    position = {text: i for i, text in enumerate(result.conditions)}
    keyed = [(join['columns'], set(join['conditions']) - set(join['keys'])) for join in result.keyed_joins]
    memo: dict[int, tuple[frozenset[str], bool]] = {}
    shaping: dict[int, frozenset[str]] = {}
    for index, (name, node) in enumerate(nodes.items()):
        if name == '*':
            continue
        held, aggregated = _row_conditions(node, canon, memo, frozenset())
        out_name = (out_names[index] if out_names else name).lower()
        if result.conditions:
            result.row_conditions[out_name] = sorted(
                i for text in held if (i := position.get(rename(text))) is not None
            )
            shaped = {
                i
                for text in _shaped_by(node, canon, shaping, frozenset())
                if (i := position.get(rename(text))) is not None
            }
            for columns, values in keyed:
                if out_name not in columns:
                    shaped -= values
            result.shaped_by[out_name] = sorted(shaped)
        if aggregated:
            result.aggregated.append(out_name)
        read = canon.read_from(node, '')
        if len(read) == 1:
            [reading] = read
            if reading[0] != '*':
                result.readings[out_name] = canon.reading_name(reading)


SET_RETURNING: tuple[type[exp.Expr], ...] = (
    exp.Explode,
    exp.ExplodeOuter,
    exp.Posexplode,
    exp.Inline,
    exp.GenerateSeries,
    exp.Unnest,
    exp.Stack,
)
"""Projections that return several rows for each input row."""
SET_RETURNING_NAMES = frozenset(
    {
        'unnest',
        'explode',
        'explode_outer',
        'posexplode',
        'posexplode_outer',
        'inline',
        'inline_outer',
        'generate_series',
        'generate_subscripts',
        'json_array_elements',
        'json_array_elements_text',
        'jsonb_array_elements',
        'jsonb_array_elements_text',
        'json_each',
        'json_each_text',
        'jsonb_each',
        'jsonb_each_text',
        'json_object_keys',
        'jsonb_object_keys',
        'json_to_recordset',
        'jsonb_to_recordset',
        'json_populate_recordset',
        'jsonb_populate_recordset',
        'jsonb_path_query',
        'regexp_matches',
        'regexp_split_to_table',
        'string_to_table',
        'flatten',
        'stack',
    }
)
"""The functions sqlglot does not know that do so too, by name."""


def set_returning(expression: exp.Expr) -> Iterator[exp.Expr]:
    """The calls of a set-returning function (:data:`SET_RETURNING`, :data:`SET_RETURNING_NAMES`) in
    ``expression`` outside a subquery, each outermost one once."""
    for node in expression.find_all(*SET_RETURNING, exp.Anonymous):
        if _returns_set(node) and not _held(node, expression, _returns_set):
            yield node


def _returns_set(node: exp.Expr) -> bool:
    return isinstance(node, SET_RETURNING) or (
        isinstance(node, exp.Anonymous) and str(node.this).lower() in SET_RETURNING_NAMES
    )


def calls(expression: exp.Expr, classes: tuple[type[exp.Expr], ...], names: frozenset[str]) -> bool:
    """Whether ``expression`` calls one of ``classes``, or a function sqlglot does not know by one of
    ``names``, outside a subquery."""
    return any(
        (isinstance(node, classes) or str(node.this).lower() in names) and not _held(node, expression, _no)
        for node in expression.find_all(*classes, exp.Anonymous)
    )


def _held(node: exp.Expr, expression: exp.Expr, by: Callable[[exp.Expr], bool]) -> bool:
    """Whether a subquery inside ``expression``, or ``expression`` or a node between them that ``by``
    accepts, holds ``node``. Asking from the few nodes a search finds, rather than pruning a walk at
    each node, keeps the search over every node in sqlglot's compiled code."""
    while node is not expression and node.parent is not None:
        node = node.parent
        if by(node) or (node is not expression and isinstance(node, (exp.Subquery, exp.Select))):
            return True
    return False


def _no(node: exp.Expr) -> bool:
    return False


def _keyed_joins(
    canon: Canonical,
    root: Scope,
    nodes: Mapping[str, LineageNode],
    out_names: list[str] | None,
    result: StatementLineage,
) -> None:
    """Record the statement's left joins that keep every row of their left side once, whatever the
    joined query's own conditions (``keyed_joins``): of a CTE or subquery read once, grouped by
    columns it outputs as they are, each set equal by the ON to something of the other side, so it
    holds at most one row for each row it is joined to. Its conditions then decide only the values
    of the columns read from it. A join is not recorded where a condition outside the joined query
    reads its values (a filter on whether a row was found, a later join on one of its columns, a
    grouping or DISTINCT over them), where a query outside it makes rows with a set-returning
    function, or where the statement's columns are not all known (an unexpanded star): each would
    let the joined query's rows decide the statement's."""
    if '*' in nodes or not result.conditions:
        return
    readings = Readings(root, canon.key)
    scopes = list(root.traverse())
    rename = canon.rename if canon.repeated else (lambda text: text)
    position = {text: i for i, text in enumerate(result.conditions)}
    unread = set(result.conditions) - {rename(t) for t in canon.origins}
    for scope in scopes:
        select = scope.expression
        if not isinstance(select, exp.Select):
            continue
        for join in select.args.get('joins') or []:
            alias = join.this.alias_or_name
            selected = scope.selected_sources.get(alias)
            inner = selected[1] if selected else None
            on = join.args.get('on')
            if (
                (join.side or '').upper() != 'LEFT'
                or (join.kind or '').upper() not in ('', 'OUTER')
                or join.args.get('using')
                or join.args.get('method')
                or not isinstance(inner, Scope)
                or not isinstance(on, exp.Expr)
                or readings.reached(inner) != 1
                or readings.reached(scope) != 1
                or not _kept_whole(scope, readings)
            ):
                continue
            keys = _output_keys(inner)
            equated = _equated(on, alias)
            if not keys or not all(names & equated for names in keys):
                continue
            inside = _inside(scopes, inner, readings)
            if any(
                id(s) not in inside
                and isinstance(s.expression, exp.Select)
                and any(calls(item, SET_RETURNING, SET_RETURNING_NAMES) for item in s.expression.selects)
                for s in scopes
            ):
                continue
            ids = {id(s.expression) for s in scopes if id(s) in inside}
            reads = canon._readings_in(inner, '')
            named = [canon.names.get(r, r) for r in reads]
            kept: set[str] = set()
            group: set[str] = set()
            ons: set[str] = set()
            outside: set[str] = set()
            for text, origins in canon.origins.items():
                if all(query in ids for query, _ in origins):
                    kept.add(text)
                    if (id(inner.expression), 'GROUP BY') in origins:
                        group.add(text)
                elif origins == {(id(select), id(join))}:
                    kept.add(text)
                    ons.add(text)
                elif any(_names(text, r) for r in reads):
                    break
                else:
                    outside.add(rename(text))
            else:
                if not reads or not group or not ons or any(_names(t, r) for t in unread for r in named):
                    continue
                columns = [
                    (out_names[index] if out_names else name).lower()
                    for index, (name, node) in enumerate(nodes.items())
                    if any(id(n.source) in ids for n in node.walk())
                ]
                at = {position[rename(t)] for t in kept if rename(t) not in outside}
                result.keyed_joins.append(
                    {
                        'conditions': sorted(at),
                        'keys': sorted(position[rename(t)] for t in group | ons if position[rename(t)] in at),
                        'columns': sorted(columns),
                    }
                )


def _output_keys(scope: Scope) -> list[set[str]]:
    """For a query grouped only by columns, without ROLLUP, CUBE or GROUPING SETS, and making no
    rows with a set-returning function: for each column it is grouped by, the names it outputs that
    column under as it is. Empty when it is not so grouped, or a column it is grouped by is not
    output as it is (``parent_id % 2 AS parent_id`` for ``GROUP BY parent_id``)."""
    select = scope.expression
    group = select.args.get('group') if isinstance(select, exp.Select) else None
    if (
        not isinstance(select, exp.Select)
        or not isinstance(group, exp.Group)
        or not group.expressions
        # ``WITH ROLLUP``, ``WITH CUBE`` and ClickHouse's ``WITH TOTALS`` are of the grouping, not
        # its keys; ``ROLLUP (a)``, ``CUBE (a)`` and ``GROUPING SETS`` are keys no column is.
        or any(group.args.get(k) for k in ('rollup', 'cube', 'totals'))
        or any(calls(item, SET_RETURNING, SET_RETURNING_NAMES) for item in select.selects)
    ):
        return []
    outputs = [(item.alias_or_name.lower(), item.unalias()) for item in select.selects]
    if len({name for name, _ in outputs}) != len(outputs):
        return []
    found = []
    for key in group.expressions:
        names = {
            name
            for name, item in outputs
            if isinstance(key, exp.Column)
            and isinstance(item, exp.Column)
            and item.name.lower() == key.name.lower()
            and item.table.lower() == key.table.lower()
        }
        if not names:
            return []
        found.append(names)
    return found


def _equated(on: exp.Expr, alias: str) -> set[str]:
    """The names of the columns of ``alias`` that a conjunct of the join condition ``on`` sets equal
    to a column of another relation, both as they are or both cast alike to text of no set length.
    Any other comparison may match two keys of ``alias`` to one row: a collation (``COLLATE
    NOCASE``), a cast to a number (``'1'`` and ``'01'``), or a computed value. Two columns of
    different types are compared as one type, which the SQL alone does not tell."""
    found = set()
    for part in split_conjuncts(on):
        if not isinstance(part, exp.EQ):
            continue
        sides = (part.this, part.expression)
        if all(isinstance(side, exp.Cast) and keeps_text(side.args.get('to')) for side in sides):
            if sides[0].args['to'] != sides[1].args['to']:
                continue
            sides = (sides[0].this, sides[1].this)
        for mine, theirs in (sides, sides[::-1]):
            if (
                isinstance(mine, exp.Column)
                and isinstance(theirs, exp.Column)
                and mine.table == alias
                and theirs.table != alias
            ):
                found.add(mine.name.lower())
    return found


def _kept_whole(scope: Scope, readings: Readings) -> bool:
    """Whether the rows ``scope`` returns reach the statement each as many times as it returns
    them: no query they pass through on the way, the set operation it is a branch of, the query it
    is a subquery of or a query that reads it as a CTE, up to the statement, is a set operation
    other than UNION ALL, which merges or matches rows alike, so their values decide which are kept."""
    pending, seen = [scope], set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        query = current.expression
        if isinstance(query, exp.SetOperation) and (
            not isinstance(query, exp.Union) or query.args.get('distinct') is not False
        ):
            return False
        if current.is_cte:
            pending += readings.referrers.get(id(current), [])
        elif current.parent is not None:
            pending.append(current.parent)
    return True


def _inside(scopes: list[Scope], inner: Scope, readings: Readings) -> set[int]:
    """The ids of ``inner`` and of the scopes whose rows reach the statement only through it: its
    subqueries and set operation branches, and the CTEs only those read."""
    inside = {id(inner)}
    grown = True
    while grown:
        grown = False
        for scope in scopes:
            referrers = readings.referrers.get(id(scope))
            if id(scope) not in inside and (
                (referrers and all(id(r) in inside for r in referrers))
                if scope.is_cte
                else scope.parent is not None and id(scope.parent) in inside
            ):
                inside.add(id(scope))
                grown = True
    return inside


_AFTER_AGGREGATING = (
    'HAVING',
    'QUALIFY',
    'LIMIT',
    'OFFSET',
    'ORDER BY',
    'DISTINCT',
    'UNION',
    'EXCEPT',
    'INTERSECT',
)
"""Conditions that apply after a query aggregates or computes its windows, to the rows it returns."""


_COUNTED = ('LIMIT', 'OFFSET')
"""Conditions that leave a number of rows that follows from the number they see, whichever rows."""


def _one_row(query: exp.Expr) -> bool:
    """Whether ``query`` aggregates with no GROUP BY, HAVING or QUALIFY, so gives one row however
    many it reads."""
    return (
        isinstance(query, exp.Select)
        and not any(query.args.get(key) for key in ('group', 'having', 'qualify'))
        and any(
            isinstance(node, exp.AggFunc)
            for item in query.selects
            for node in item.walk(prune=lambda n: isinstance(n, (exp.Window, exp.Query)))
        )
    )


_SPARED_BY_REPEATS = (
    exp.Max,
    exp.Min,
    exp.AnyValue,
    exp.ArgMax,
    exp.ArgMin,
    exp.LogicalAnd,
    exp.LogicalOr,
    exp.BitwiseAndAgg,
    exp.BitwiseOrAgg,
    exp.ApproxDistinct,
    exp.DenseRank,
    exp.FirstValue,
    exp.LastValue,
)
"""Aggregates and window functions whose value is the same however many times each row is read,
as long as it is read once: over a frame that holds every reading of a row or none."""

_COUNTING_CALLS = frozenset(
    {
        'PRODUCT',
        'FSUM',
        'SUMKAHAN',
        'KAHAN_SUM',
        'SUM_NO_OVERFLOW',
        'FAVG',
        'GEOMEAN',
        'GEOMETRIC_MEAN',
        'WEIGHTED_AVG',
        'WAVG',
        'ENTROPY',
        'HISTOGRAM',
        'HISTOGRAM_EXACT',
        'RESERVOIR_QUANTILE',
        'KURTOSIS_POP',
        'MAD',
    }
)
"""DuckDB aggregates that sqlglot reads as calls it does not know, whose value follows how many
times each row is read, as that of ``SUM`` does."""


def _counts_rows(expression: exp.Expr) -> bool | None:
    """Whether the value of ``expression`` follows how many times each row it reads is read, as
    ``SUM``, ``COUNT``, ``ROW_NUMBER`` and any window over a ``ROWS`` frame do; False if it
    aggregates or computes a window whose value follows only which rows are read, as ``MAX``,
    ``COUNT(DISTINCT ...)`` or ``DENSE_RANK`` do over every row or a ``RANGE`` or ``GROUPS``
    frame, which holds each reading of a row or none of them; None if it does neither."""
    found: bool | None = None
    for node in expression.walk(prune=lambda n: isinstance(n, exp.Query)):
        if isinstance(node, exp.Window):
            spec = node.args.get('spec')
            exclude = spec.args.get('exclude') if isinstance(spec, exp.WindowSpec) else None
            if node.args.get('alias') or (
                isinstance(spec, exp.WindowSpec)
                and (
                    str(spec.args.get('kind') or '').upper() == 'ROWS'
                    or (isinstance(exclude, exp.Expr) and exclude.name.upper() == 'CURRENT ROW')
                )
            ):
                return True  # a named window's frame is not here to read
            found = False
        elif isinstance(node, (exp.AggFunc, exp.RowNumber)):
            spared = isinstance(node, _SPARED_BY_REPEATS) or isinstance(node.this, exp.Distinct)
            # DuckDB's top-n forms, as MAX(x, 3), list a row once each time it is read.
            if not spared or node.args.get('count'):
                return True
            found = False
        elif isinstance(node, exp.Anonymous) and node.name.upper() in _COUNTING_CALLS:
            return True
    return found


def _repeats_matter(scope: Scope, which: bool) -> bool:
    """Whether which rows ``scope`` gives, or what they hold where they are read (``which``),
    follows how many times each row it reads is read: through a LIMIT, OFFSET, sample or EXCEPT
    ALL, a HAVING or QUALIFY that counts rows (:func:`_first_rows_kept`), or a value that counts
    the rows it reads."""
    query = scope.expression
    if isinstance(query, exp.Except) and not query.args.get('distinct'):
        return True
    if any(query.args.get(key) for key in ('limit', 'offset', 'sample')):
        return True
    if any(
        isinstance(clause := query.args.get(key), exp.Expr) and _counts_rows(_first_rows_kept(clause))
        for key in ('having', 'qualify')
    ):
        return True
    return which and isinstance(query, exp.Select) and any(_counts_rows(item) for item in query.selects)


def _plain_left(join: exp.Join) -> bool:
    """Whether ``join`` is a LEFT JOIN that keeps every row of the other side once for each row it
    finds, or once where it finds none: not an ASOF, SEMI or ANTI join, nor one of a table function
    or a LATERAL subquery."""
    return (
        (join.side or '').upper() == 'LEFT'
        and (join.kind or '').upper() in ('', 'OUTER')
        and not join.args.get('method')
        and not isinstance(join.this, (exp.Unnest, exp.Lateral, exp.TableFromRows))
    )


def _aliases_read(parts: Iterable[Any]) -> set[str]:
    """The aliases of the query around ``parts``, expressions or lists of them, that their columns
    are read through: in a query within them, only those of the columns that none of its own
    relations names, which it reads from the query around it, as a correlated subquery does."""
    found: set[str] = set()
    stack = [
        (value, frozenset[str]())
        for part in parts
        for value in (part if isinstance(part, list) else [part])
        if isinstance(value, exp.Expr)
    ]
    while stack:
        node, own = stack.pop()
        if isinstance(node, exp.Column):
            if node.table not in own:
                found.add(node.table)
            continue
        if isinstance(node, exp.Select):
            sources = [node.args.get('from_'), *(node.args.get('joins') or [])]
            own = own | {source.this.alias_or_name for source in sources if source is not None}
        stack.extend((child, own) for child in node.iter_expressions())
    return found


def _clauses_read(query: exp.Expr, which: bool) -> set[str]:
    """The aliases the clauses of ``query`` that decide which rows it gives read: each but its CTEs,
    its joins, its ORDER BY (unless a DISTINCT ON picks rows by it) and, unless what its rows hold
    is read (``which``), its select list."""
    skipped = {'with', 'joins', 'expressions', 'order'}
    if which:
        skipped.discard('expressions')
    distinct = query.args.get('distinct')
    if isinstance(distinct, exp.Distinct) and distinct.args.get('on'):
        skipped.discard('order')  # it picks the row of each key by the order
    return _aliases_read(value for key, value in query.args.items() if key not in skipped)


def _repeating_joins(scope: Scope, which: bool) -> dict[int, exp.Join]:
    """The left joins of ``scope``, by the ``id`` of what each joins, that decide only how many
    times each row of the other side is read: those of a relation, CTE or subquery whose columns
    no other clause of the query reads, nor the ON of another such join that is read, nor, where
    what its rows hold is read (``which``), its select list. Every row of the other side is read
    once whatever the joined side gives."""
    query = scope.expression
    joins = [join for join in query.args.get('joins') or [] if _plain_left(join)]
    if not joins:
        return {}
    if which and isinstance(query, exp.Select) and any(isinstance(item, exp.Star) for item in query.selects):
        return {}  # a star reads every side
    read = _clauses_read(query, which) | _aliases_read(
        join for join in query.args.get('joins') or [] if join not in joins
    )
    # The ON of a left join whose side is read reads the sides it names in turn: which rows they
    # give decides which rows that side gives.
    ons = {
        join.this.alias_or_name: _aliases_read([join.args.get('on'), join.args.get('using')])
        for join in joins
    }
    stack = [alias for alias in read if alias in ons]
    while stack:
        for alias in ons.pop(stack.pop(), set()) - read:
            read.add(alias)
            stack.append(alias)
    if '' in read:
        return {}  # a column of no alias may be of any side
    return {id(join.this): join for join in joins if join.this.alias_or_name not in read}


def _row_conditions(
    node: LineageNode,
    canon: Canonical,
    memo: dict[int, tuple[frozenset[str], bool]],
    seen: frozenset[int],
) -> tuple[frozenset[str], bool]:
    """The conditions that hold on every source row a column's value is computed from, and whether
    the value aggregates rows on the way. A query's conditions hold on the inputs of a value it
    passes on row for row, and those it applies before aggregating on the inputs of an aggregate or
    a window it computes; never on the inputs of a value aggregated below it, which a filter above
    chooses among, nor on a value with an input they do not hold on (a COALESCE or a sum of a
    filtered and an unfiltered CTE, or the branches of a union). Each input is read through an
    alias of the query, and only the conditions that hold there count (:meth:`Canonical.held`)."""
    if id(node) in memo:
        return memo[id(node)]
    if id(node) in seen:
        return frozenset(), True  # a cycle: claim nothing
    query = node.source if isinstance(node.source, exp.Query) else None
    expression = node.expression
    aggregates = isinstance(expression, exp.Expr) and expression.find(exp.AggFunc, exp.Window) is not None

    def own(child: LineageNode | None) -> frozenset[str]:
        found = canon.held(id(query), child) if query is not None else frozenset()
        if aggregates:
            found = frozenset(c for c in found if not c.split(':', 1)[0].startswith(_AFTER_AGGREGATING))
        return found

    below = [(*_row_conditions(child, canon, memo, seen | {id(node)}), child) for child in node.downstream]
    if below:
        inputs = [found if aggregated else found | own(child) for found, aggregated, child in below]
        # One condition on each of two readings, as the same filter in two CTEs over orders, holds
        # on every input: each input has it on its own reading, which is the only one it reads.
        common = set.intersection(*({canon.unread(text) for text in found} for found in inputs))
        held = frozenset(text for found in inputs for text in found if canon.unread(text) in common)
        result = (held, aggregates or any(aggregated for _, aggregated, _ in below))
    else:
        result = (own(None), aggregates)
    memo[id(node)] = result
    return result


def _shaped_by(
    node: LineageNode, canon: Canonical, memo: dict[int, frozenset[str]], seen: frozenset[int]
) -> frozenset[str]:
    """The filters of every query a column's value is computed through that hold on any of its
    inputs: each decides some of the rows the value is made from. Unlike
    :func:`_row_conditions`, a filter on one input of two counts, and one below an aggregate too.
    A value with no input, as ``COUNT(*)``, or one that counts the rows it reads, as ``SUM`` does,
    is shaped by the rows its query reads (:meth:`Canonical.rows_read`); an aggregate or window
    that follows only which rows it reads, as ``MAX`` does, by those that decide whether each is
    read. A filter that reads a subquery brings the conditions that decide what the subquery gives
    (:meth:`Canonical.beneath`)."""
    if id(node) in memo:
        return memo[id(node)]
    if id(node) in seen:
        return frozenset()  # a cycle: claim nothing
    query = node.source if isinstance(node.source, exp.Query) else None
    found: set[str] = set()
    counts = (
        _counts_rows(node.expression)
        if node.downstream and isinstance(node.expression, exp.Expr)
        else None
        if node.downstream
        else True
    )
    if query is not None and counts is not None:
        rows = canon.rows_read(id(query))
        found |= rows.whether | rows.times if counts else rows.whether
    for child in node.downstream:
        if query is not None:
            held = canon.held(id(query), child, shaping=True)
            found |= held | canon.beneath(id(query), held)
        found |= _shaped_by(child, canon, memo, seen | {id(node)})
    memo[id(node)] = frozenset(found)
    return memo[id(node)]


def _apart(theirs: Reading, ours: Reading) -> bool:
    """Whether two readings may read different rows of one relation: the same relation under
    different reading names. A relation read once has one reading, never apart from itself; one
    whose relation is not known (``*``) may be any reading, and is apart from every one."""
    if '*' in (theirs[0], ours[0]):
        return True
    return theirs[0] == ours[0] and theirs[1] != ours[1]


def _alias_read(node: LineageNode) -> str | None:
    """The alias of the query above that ``node``, an input of one of its values, is read through:
    lineage names an input ``alias.column``."""
    return _alias_named(node.name)


@functools.lru_cache(maxsize=4096)
def _alias_named(name: str) -> str | None:
    try:
        column = exp.to_column(name)
    except (SqlglotError, TypeError, ValueError):
        return None  # a literal or a star
    return column.table or None if isinstance(column, exp.Column) else None


def _name_unknown_columns(
    query: exp.Expr,
    dialect: Dialect,
    known: Mapping[str, set[str]],
    default_catalog: str | None,
    default_db: str | None,
    listed: Collection[str],
    named: dict[str, set[str]],
    guessed_stars: set[str],
    unlisted: set[str],
) -> list[str]:
    """Name, before qualify, the columns a query reads from relations whose columns are unknown.

    sqlglot leaves an unqualified column unqualified when its scope's one relation has unknown
    columns: lineage then cannot place it once CTEs are in view, it is missing from the references,
    and in a subquery, where it could as well belong to the outer query, qualify refuses the whole
    statement. Such a column is qualified with that relation, as SQL looks a name up in the innermost
    scope first. And lineage cannot follow a column through a ``SELECT *`` it cannot expand, so a CTE
    or subquery whose star passes on a column another scope reads also selects that column by name.
    ``listed`` are the relations the schema lists columns for, ``known`` those of them whose list is
    complete. Each column it names in a relation is added to ``named``, by the relation's key, and each
    relation of those not complete that a star selects from to ``guessed_stars``, and to ``unlisted``
    those of them whose star must stay a star, as the column a query reads could be any's. Returns a warning
    for the unqualified columns of subqueries that a relation of the outer query could also have.
    """

    def record(source: exp.Table | Scope, column: str) -> None:
        if isinstance(source, exp.Table):
            named.setdefault(table_key(source, default_catalog, default_db), set()).add(column.lower())

    guessed: list[str] = []

    def outer_may_have(scope: Scope, name: str) -> bool:
        """Whether a relation of a query around ``scope``, a subquery that can name the outer query's
        columns, has or may have the column ``name``: one with known columns that lists it, or one
        whose columns are unknown or only guessed, a CTE or subquery's as it passes them on."""
        if not (scope.is_subquery or scope.is_udtf or scope.can_be_correlated):
            return False
        around = scope.parent
        while around is not None:
            for _, source in around.selected_sources.values():
                if source is not scope and ((found := columns(source)) is None or name in found):
                    return True
            around = around.parent
        return False

    # What each scope is known to have does not change during the pass: a column passed on joins a
    # scope only while that scope may have columns it does not list. Without the memo every star
    # in a chain of CTEs looks through all the stars below it, again for every column.
    memo: dict[int, tuple[Scope, set[str] | None]] = {}
    expandable_memo: dict[int, tuple[Scope, bool]] = {}
    selected_memo: dict[int, tuple[Scope, set[str]]] = {}
    stars_memo: dict[int, tuple[Scope, list[tuple[exp.Expr, exp.Table | Scope]], set[str]]] = {}

    def stars(scope: Scope) -> tuple[list[tuple[exp.Expr, exp.Table | Scope]], set[str]]:
        """What the stars of ``scope`` pass on, and the names they leave out, replace or rename.
        The select list grows as columns are passed on, but its stars do not change."""
        cached = stars_memo.get(id(scope))
        if cached is None or cached[0] is not scope:
            changed: set[str] = set()
            if isinstance(scope.expression, exp.Select):
                for item in scope.expression.selects:
                    star = item.this if isinstance(item, exp.Column) else item
                    if isinstance(star, exp.Star):
                        changed |= _changed_by(star)
            cached = stars_memo[id(scope)] = (scope, _star_sources(scope), changed)
        return cached[1], cached[2]

    def selected(scope: Scope) -> set[str]:
        """The names ``scope`` selects, kept up to date as columns are passed on to it: worked out
        again for every column, they made a chain of stars cost the square of its length."""
        cached = selected_memo.get(id(scope))
        if cached is None or cached[0] is not scope:
            query = scope.expression
            names = {n.lower() for n in query.named_selects} if isinstance(query, exp.Select) else set()
            cached = selected_memo[id(scope)] = (scope, names)
        return cached[1]

    def columns(source: exp.Table | Scope) -> set[str] | None:
        """The columns ``source`` is known to have, or None when it may have others."""
        if isinstance(source, exp.Table):
            if not isinstance(source.this, exp.Identifier):
                return set()  # a table function such as read_parquet(...), which Konstruct cannot read
            return known.get(table_key(source, default_catalog, default_db))
        cached = memo.get(id(source))
        if cached is not None and cached[0] is source:
            return cached[1]
        found = scope_columns(source)
        memo[id(source)] = (source, found)
        return found

    def scope_columns(source: Scope) -> set[str] | None:
        query = source.expression
        if isinstance(query, exp.SetOperation):
            branches = [columns(branch) for branch in source.set_operation_scopes]
            return None if None in branches else branches[0]
        if not isinstance(query, exp.Select):
            return set()
        found = {item.alias_or_name.lower() for item in query.selects if not _is_star(item)}
        for _, inner in stars(source)[0]:
            inner_columns = columns(inner)
            if inner_columns is None:
                return None
            found |= inner_columns
        return found

    def supplier(scope: Scope, name: str) -> tuple[exp.Identifier, exp.Table | Scope] | None:
        """The one relation the ``SELECT *`` in ``scope`` can pass the column ``name`` on from."""
        if not isinstance(scope.expression, exp.Select):
            return None
        found = candidates(scope, name)
        identifier = _source_name(found[0][0]) if len(found) == 1 else None
        return (identifier, found[0][1]) if identifier is not None else None

    def candidates(scope: Scope, name: str) -> list[tuple[exp.Expr, exp.Table | Scope]]:
        """The relations the ``SELECT *`` in ``scope`` can pass the column ``name`` on from."""
        if not isinstance(scope.expression, exp.Select):
            return []
        sources, changed = stars(scope)
        if name in changed:
            return []  # a star that leaves out, replaces or renames the column
        return [
            (node, source) for node, source in sources if (inner := columns(source)) is None or name in inner
        ]

    def expandable(source: exp.Table | Scope) -> bool:
        """Whether qualify can expand every star ``source`` passes on: each reaches a relation the
        schema lists, if only by the columns seen read."""
        if isinstance(source, exp.Table):
            return not isinstance(source.this, exp.Identifier) or (
                table_key(source, default_catalog, default_db) in listed
            )
        cached = expandable_memo.get(id(source))
        if cached is not None and cached[0] is source:
            return cached[1]
        query = source.expression
        if isinstance(query, exp.SetOperation):
            found = all(expandable(branch) for branch in source.set_operation_scopes)
        else:
            found = all(expandable(inner) for _, inner in stars(source)[0])
        expandable_memo[id(source)] = (source, found)
        return found

    def pass_on(scope: Scope, column: exp.Column, add: bool = True) -> None:
        """Have ``scope``, whose ``SELECT *`` lineage cannot expand, select ``column`` by name. Where
        qualify can expand the stars (``add`` false), the column is only recorded for the relation
        that supplies it, which then lists it: selecting it as well would name it twice."""
        query = scope.expression
        name = column.name.lower()
        alias = query.parent.args.get('alias') if query.parent else None
        if columns(scope) is not None or (isinstance(alias, exp.TableAlias) and alias.columns):
            return  # known columns, which qualify expands, or columns renamed by position
        add = add and not expandable(scope)
        if isinstance(query, exp.Select):
            if name in selected(scope):
                return
            branches = [scope]
        elif isinstance(query, exp.SetOperation):
            branches = scope.set_operation_scopes
        else:
            return
        found = [(branch, supplier(branch, name)) for branch in branches]
        if add and any(supplied is None for _, supplied in found):
            return
        for branch, supplied in found:
            if supplied is None:
                if not add and len(may := candidates(branch, name)) > 1:
                    # More than one relation whose columns are only guessed may have it: expanded to
                    # what is listed, the star would have it from none, so it stays a star.
                    for _, source in may:
                        if isinstance(source, exp.Table):
                            unlisted.add(table_key(source, default_catalog, default_db))
                continue
            identifier, source = supplied
            if add:
                # Built rather than copied: copying an expression is the commonest cost of a build.
                new = exp.Alias(
                    this=exp.Column(this=_renamed(column.this), table=_renamed(identifier)),
                    alias=_renamed(column.this),
                )
                new.meta[PASSED_ON] = True
                # First, so that a union's branches stay aligned and lineage finds it before the star.
                branch.expression.set('expressions', [new, *branch.expression.expressions])
                selected(branch).add(name)
            if isinstance(source, Scope):
                pass_on(source, column, add)
            else:
                record(source, column.name)

    root = build_scope(query)
    scopes = list(root.traverse()) if root is not None else []
    # A position over a star that qualify cannot expand names no column it can find, and qualify
    # fails on it. It stays the position, which the condition records as it is, and no longer
    # moves when a column is selected before the star.
    for scope in scopes:
        if not expandable(scope):
            for position in _positions(scope.expression):
                position.replace(exp.Var(this=position.sql()))
    output = _output_scopes(root) if root is not None else set()
    for scope in scopes:
        select = scope.expression
        if not isinstance(select, exp.Select):
            continue
        # The scope's own columns, wherever they are in it: sqlglot leaves those in QUALIFY, and in
        # an ORDER BY that names a select item, out of the scope's columns.
        own = _own_columns(select)
        passed = [source for _, source in _star_sources(scope)] + _struct_star_sources(scope)
        for source in passed if id(scope) in output else ():
            if isinstance(source, exp.Table) and isinstance(source.this, exp.Identifier):
                key = table_key(source, default_catalog, default_db)
                if key in listed and key not in known:
                    guessed_stars.add(key)
        if len(scope.selected_sources) == 1:
            [(name, (node, source))] = scope.selected_sources.items()
            identifier = _source_name(node)
            if identifier is not None and columns(source) is None:
                # A select alias that WHERE or GROUP BY refers to, a pseudocolumn such as Oracle's
                # ROWNUM and a relation read as a record (BigQuery's `select t from t`) are not
                # columns of the relation.
                others = {name.lower()} | {p.lower() for p in dialect.PSEUDOCOLUMNS}
                # An alias computed from the relation's column of its own name
                # (``nullif(d, '')::date as d``) shows the relation has that column, which a name
                # elsewhere in the query is read as, the column before the alias, as the warehouse
                # reads it.
                others |= {
                    item.alias.lower()
                    for item in select.selects
                    if isinstance(item, exp.Alias)
                    and not any(
                        not c.table and c.name.lower() == item.alias.lower()
                        for c in item.this.find_all(exp.Column)
                    )
                }
                # SQL looks a name up in the innermost scope first, so it is the subquery's relation's;
                # it is reported where a relation of the outer query could have it too.
                for column in own:
                    if column.table or column.name.lower() in others:
                        continue
                    column.set('table', identifier.copy())
                    record(source, column.name)
                    if outer_may_have(scope, column.name.lower()):
                        guessed.append(f'{identifier.name}.{column.name}')
        for column in own:
            # The relation a column names is this scope's, or for a correlated reference, that of a
            # query around it.
            around: Scope | None = scope
            read = None
            while around is not None and read is None and column.table:
                read = around.sources.get(column.table)
                around = around.parent
            if isinstance(read, Scope):
                pass_on(read, column)
            elif isinstance(read, exp.Table):
                record(read, column.name)
    if not guessed:
        return []
    return [
        "unqualified columns in a subquery taken to be its own relation's, though a relation of the outer "
        f'query could also have them (a correlated subquery): {", ".join(dict.fromkeys(guessed))}'
    ]


def _own_columns(select: exp.Select) -> list[exp.Column]:
    """The columns of ``select`` itself, outside the queries within it and the names a star leaves
    out."""

    def inside(node: exp.Expr) -> bool:
        return node is not select and isinstance(node, (exp.Query, exp.Star))

    return [node for node in select.walk(prune=inside) if isinstance(node, exp.Column)]


def _renamed(identifier: exp.Identifier) -> exp.Identifier:
    """A new identifier spelled as ``identifier`` is."""
    return exp.Identifier(this=identifier.this, quoted=identifier.args.get('quoted'))


def _positions(query: exp.Expr) -> list[exp.Literal]:
    """The positions of select items by which ``query`` orders, groups or picks distinct rows."""
    clauses = [query.args.get('order'), query.args.get('group')]
    distinct = query.args.get('distinct')
    if isinstance(distinct, exp.Distinct):
        clauses.append(distinct.args.get('on'))
    found = []
    for clause in clauses:
        if not isinstance(clause, exp.Expr):
            continue
        terms = clause.expressions if isinstance(clause, (exp.Order, exp.Group, exp.Tuple)) else [clause]
        for term in terms:
            if isinstance(term, exp.Ordered):
                term = term.this
            if isinstance(term, exp.Literal) and not term.is_string:
                found.append(term)
    return found


def _renames(query: exp.Expr) -> bool:
    """Whether a star in ``query`` replaces or renames columns."""
    return isinstance(query, exp.Select) and any(
        isinstance(star := item.this if isinstance(item, exp.Column) else item, exp.Star)
        and bool(star.args.get('replace') or star.args.get('rename'))
        for item in query.selects
    )


def _star_changes(query: exp.Expr) -> tuple[dict[str, str], set[str]]:
    """What the stars of ``query`` rename (new name to old) and replace."""
    renamed: dict[str, str] = {}
    replaced: set[str] = set()
    for item in query.selects if isinstance(query, exp.Select) else []:
        star = item.this if isinstance(item, exp.Column) else item
        if not isinstance(star, exp.Star):
            continue
        for alias in star.args.get('rename') or []:
            if isinstance(alias, exp.Alias) and isinstance(alias.this, exp.Column):
                renamed[alias.alias.lower()] = alias.this.name.lower()
        for alias in star.args.get('replace') or []:
            if isinstance(alias, exp.Alias):
                replaced.add(alias.alias.lower())
    return renamed, replaced


def _changed_by(star: exp.Star) -> set[str]:
    """The columns a star leaves out (EXCEPT, EXCLUDE), replaces (REPLACE) or renames, by either name."""
    names: set[str] = set()
    for key in ('except_', 'replace', 'rename'):
        for item in star.args.get(key) or []:
            if isinstance(item, exp.Alias):
                names.add(item.alias.lower())
                item = item.this
            if isinstance(item, exp.Column):
                names.add(item.name.lower())
    return names


def _source_name(node: exp.Expr) -> exp.Identifier | None:
    """The name a query gives the relation it reads in FROM or JOIN: its alias, or the table's name."""
    if isinstance(node, exp.Query) and isinstance(node.parent, exp.Subquery):
        node = node.parent  # a subquery in FROM, whose alias is on its brackets
    alias = node.args.get('alias')
    name = alias.this if isinstance(alias, exp.TableAlias) else node.this
    return name if isinstance(name, exp.Identifier) else None


def _is_star(item: exp.Expr) -> bool:
    return isinstance(item, exp.Star) or (isinstance(item, exp.Column) and isinstance(item.this, exp.Star))


def _star_sources(scope: Scope) -> list[tuple[exp.Expr, exp.Table | Scope]]:
    """The relations, with the node that reads each, whose every column a ``SELECT *`` or ``t.*`` in
    ``scope`` passes on."""
    select = scope.expression
    if not isinstance(select, exp.Select):
        return []
    found: list[tuple[exp.Expr, exp.Table | Scope]] = []
    for item in select.selects:
        if isinstance(item, exp.Star):
            found.extend(scope.selected_sources.values())
        elif isinstance(item, exp.Column) and _is_star(item) and item.table in scope.selected_sources:
            found.append(scope.selected_sources[item.table])
    return found


class _Sources:
    """The relation each column of a query reads, including the columns of subqueries in its filters."""

    def __init__(self, root: Scope) -> None:
        self.root = root
        self.owners: dict[int, Scope] | None = None

    def of(self, column: exp.Column, scope: Scope) -> exp.Table | Scope | None:
        """The source ``column`` names: one of ``scope``'s, or, for a column inside one of its
        subqueries, one of that subquery's or of a query around it (a correlated reference). As in
        SQL, a name is looked up in the scope that holds the column first, so a subquery's alias
        hides an outer relation's of the same name."""
        found = self.found(column, scope)
        return found[1] if found is not None else None

    def reference(self, column: exp.Column, scope: Scope) -> exp.Expr | None:
        """The table, subquery or other source in a FROM or JOIN that ``column`` names, such as one
        of two references to the same CTE, which :meth:`of` gives as the one scope they share."""
        found = self.found(column, scope)
        selected = found[0].selected_sources.get(column.table) if found is not None else None
        return selected[0] if selected is not None else None

    def found(self, column: exp.Column, scope: Scope) -> tuple[Scope, exp.Table | Scope] | None:
        """The scope whose name ``column`` reads, and the source it names there."""
        if not column.table:
            source = scope.sources.get(column.table)
            return (scope, source) if source is not None else None
        if self.owners is None:
            self.owners = {}
            for inner in self.root.traverse():
                for found in inner.columns:
                    self.owners.setdefault(id(found), inner)
        owner = self.owners.get(id(column))
        while owner is not None:
            source = owner.sources.get(column.table)
            if source is not None:
                return owner, source
            owner = owner.parent
        source = scope.sources.get(column.table)
        return (scope, source) if source is not None else None


def _strip_fields(expression: exp.Expr) -> exp.Expr:
    """``customer.address.city`` or ``customer['city']`` down to the ``customer`` column."""
    while _is_field_access(expression):
        expression = expression.this
    return expression


def _is_field_access(expression: exp.Expr | None) -> bool:
    if isinstance(expression, exp.Dot):
        return isinstance(expression.expression, exp.Identifier)
    return isinstance(expression, exp.Bracket)


def _is_index(bracket: exp.Bracket) -> bool:
    """``items[1]``: an element of a list, which reads the same field path as the list itself."""
    keys = bracket.expressions
    return len(keys) == 1 and isinstance(keys[0], exp.Literal) and not keys[0].is_string


def _bracket_field(bracket: exp.Bracket) -> str | None:
    keys = bracket.expressions
    if len(keys) == 1 and isinstance(keys[0], exp.Literal) and keys[0].is_string:
        return str(keys[0].this)
    return None


def _is_passthrough(node: LineageNode) -> bool:
    expression = node.expression
    if isinstance(node.source, exp.SetOperation) or isinstance(expression, (exp.Table, exp.Star)):
        return True
    if isinstance(node.source, (exp.Unnest, exp.Explode)) and isinstance(expression, exp.Identifier):
        return True
    if isinstance(expression, exp.Alias):
        expression = expression.this
    expression = _strip_fields(expression)
    # Unnesting a list passes its elements through unchanged; only the rows multiply.
    if isinstance(expression, (exp.Unnest, exp.Explode)):
        arguments = expression.expressions if isinstance(expression, exp.Unnest) else [expression.this]
        return len(arguments) == 1 and isinstance(_strip_fields(arguments[0]), exp.Column)
    return isinstance(expression, (exp.Column, exp.Star))


def _plain(name: str) -> str:
    return re.sub(r'["`\[\]]', '', name).lower()


def _fields_read(column: exp.Column) -> tuple[str, ...]:
    parts: list[str] = []
    node: exp.Expr = column
    while True:
        parent = node.parent
        if (
            isinstance(parent, exp.Dot)
            and parent.this is node
            and isinstance(parent.expression, exp.Identifier)
        ):
            parts.append(parent.expression.name.lower())
        elif isinstance(parent, exp.Bracket) and parent.this is node and _bracket_field(parent) is not None:
            parts.append(str(_bracket_field(parent)).lower())
        elif not (isinstance(parent, exp.Bracket) and parent.this is node and _is_index(parent)):
            return tuple(parts)
        node = parent


def _field_suffixes(expression: exp.Expr, child: LineageNode) -> set[tuple[str, ...]]:
    """The struct fields ``expression`` reads from the column ``child`` stands for: ``{("country",)}``
    for ``o.customer.country``, ``{()}`` when it uses the whole column."""
    wanted = _plain(child.name)
    suffixes: set[tuple[str, ...]] = set()
    for column in expression.find_all(exp.Column):
        name = f'{column.table}.{column.name}' if column.table else column.name
        if _plain(name) != wanted:
            continue
        suffixes.add(_fields_read(column))
    if not suffixes or () in suffixes:
        return {()}
    return suffixes


Leaf = tuple[LineageNode, Transform, str, tuple[str, ...]]


def _leaves(node: LineageNode) -> Iterator[Leaf]:
    """Leaf (physical table) nodes under ``node``: whether the path changes the value, the name of
    the node that reached the leaf (for a ``*`` leaf, the column that was asked for), and the struct
    field path read from the leaf column."""
    stack: list[tuple[LineageNode, bool, frozenset[int], str, tuple[str, ...]]] = [
        (node, True, frozenset(), node.name, ())
    ]
    while stack:
        current, direct, seen, parent, path = stack.pop()
        if id(current) in seen:
            continue
        direct = direct and _is_passthrough(current)
        if not current.downstream:
            if isinstance(current.expression, exp.Table):
                yield current, 'direct' if direct else 'transformed', parent, path
            continue
        # sqlglot collects a node's inputs in a set, whose order follows string hashing and so
        # changes between processes; walking them by name makes the sources, and the edges built
        # from them, come out in the same order on every build.
        name = current.name
        if isinstance(current.expression, exp.Star) and _renames(current.source):
            # A star that renames or replaces columns: the relation's column is the one renamed, and a
            # replaced column is computed.
            asked = _plain(name.rsplit('.', 1)[-1])
            renamed, replaced = _star_changes(current.source)
            name = renamed.get(asked, name)
            direct = direct and asked not in replaced
        for child in sorted(current.downstream, key=lambda c: c.name)[::-1]:
            for suffix in sorted(_field_suffixes(current.expression, child)):
                stack.append((child, direct, seen | {id(current)}, name, suffix + path))


def _leaf_source(
    leaf: LineageNode,
    asked_for: str,
    transform: Transform,
    default_catalog: str | None,
    default_db: str | None,
    path: tuple[str, ...] = (),
) -> ColumnSource | None:
    table = leaf.expression
    # A table-valued function (generate_series(...) AS t(x)) has no name and no upstream columns.
    if not isinstance(table, exp.Table) or not table.name:
        return None
    relation = table_key(table, default_catalog, default_db)
    column = leaf.name.rsplit('.', 1)[-1].strip('"`[]').lower()
    if column == '*':
        # A relation whose columns sqlglot could not expand: the column is the one the query
        # asked the star for, which the relation must therefore have.
        column = asked_for.rsplit('.', 1)[-1].strip('"`[]').lower()
        if not column or column == '*':
            return None
    return ColumnSource(relation, '.'.join((column, *path)), transform)


def _struct_star_sources(scope: Scope) -> list[exp.Table | Scope]:
    """The relations whose every column a ``STRUCT(t.*)`` or ``STRUCT(*)`` in ``scope``'s select
    list passes on, as fields of one column."""
    select = scope.expression
    if not isinstance(select, exp.Select):
        return []
    found: list[exp.Table | Scope] = []
    for item in select.selects:
        for struct in item.find_all(exp.Struct):
            for part in struct.expressions:
                if isinstance(part, exp.Star):
                    found.extend(source for _, source in scope.selected_sources.values())
                elif isinstance(part, exp.Column) and _is_star(part) and part.table in scope.selected_sources:
                    found.append(scope.selected_sources[part.table][1])
    return found


def _output_scopes(root: Scope) -> set[int]:
    """The scopes, by ``id``, whose columns are the query's output: the query, the branches of a
    union it is, each CTE or subquery a star of one of them passes on whole, whether as columns or
    as the fields of a struct, and each subquery in one's select list (``array(select as struct *
    ...)``). A star elsewhere reads columns the output names one by one, so whatever it reads, the
    output's columns are known."""
    found: set[int] = set()
    stack = [root]
    while stack:
        scope = stack.pop()
        if id(scope) in found:
            continue
        found.add(id(scope))
        stack.extend(scope.set_operation_scopes)
        stack.extend(source for _, source in _star_sources(scope) if isinstance(source, Scope))
        stack.extend(source for source in _struct_star_sources(scope) if isinstance(source, Scope))
        if isinstance(scope.expression, exp.Select):
            listed = {id(node) for item in scope.expression.selects for node in item.walk()}
            stack.extend(inner for inner in scope.subquery_scopes if id(inner.expression) in listed)
    return found


def _unexpanded_star_tables(scope: Scope) -> Iterator[exp.Table]:
    """The tables a star that reaches the output (:func:`_output_scopes`) could not expand."""
    output = _output_scopes(scope)
    for inner in scope.traverse():
        if id(inner) not in output or not isinstance(inner.expression, exp.Select):
            continue
        if inner.expression.is_star:
            yield from (source for source in inner.sources.values() if isinstance(source, exp.Table))
        yield from (source for source in _struct_star_sources(inner) if isinstance(source, exp.Table))


class _Printed(NamedTuple):
    """A term of a condition printed as SQL as it is, rather than in terms of physical columns."""

    expression: exp.Expr
    unbracket: bool = False


Reading = tuple[str, str]
"""A reading of a relation: its key, and its name, the token canonical text stands for this
reading by until the readings are named (see :meth:`Canonical.name_readings`), or the key again
for a relation the statement reads once. Two readings of one relation read different rows of it."""


class _Where(NamedTuple):
    """Where a condition of a query holds: on its values read through the aliases ``only`` (every
    alias when None), and not on one read from another reading of a table than one of ``readings``,
    those its filters' columns are read from, row for row. It shapes the values read through the
    aliases ``shapes`` (every alias when None), those of ``only`` and those found through them
    (:func:`_ons_hold`)."""

    only: frozenset[str] | None
    readings: frozenset[Reading]
    shapes: frozenset[str] | None


def _filtered_columns(clause: _Clause) -> list[exp.Column]:
    """The columns the filters of ``clause`` name: not those of a join's equalities between two
    aliases, which are the join itself, nor those of a clause that does not filter."""
    found: list[exp.Column] = []
    for term in clause.terms:
        if not isinstance(term, exp.Expr) or (clause.label not in _FILTERED and clause.join is None):
            continue
        for part in split_conjuncts(term):
            pair = (part.this, part.expression) if isinstance(part, exp.EQ) else ()
            if pair and all(isinstance(x, exp.Column) for x in pair) and pair[0].table != pair[1].table:
                continue
            found += list(part.find_all(exp.Column))
    return found


def _join_groups(query: exp.Expr) -> list[tuple[exp.Expr, list[exp.Join]]]:
    """The FROM of ``query`` and each comma of it, with the joins that join to the relation it
    reads. A JOIN binds tighter than a comma: ``a, c RIGHT JOIN b ON q`` is ``a`` with every row of
    ``c RIGHT JOIN b ON q``. A comma is a join of no kind, side or method, with no ON or USING;
    where a comma binds as a JOIN does, sqlglot reads it as a CROSS JOIN, which joins to the
    relations before it."""
    start = query.args.get('from_')
    groups: list[tuple[exp.Expr, list[exp.Join]]] = [(start, [])] if start else []
    for join in query.args.get('joins') or []:
        if not groups or not any(join.args.get(k) for k in ('kind', 'side', 'method', 'on', 'using')):
            groups.append((join, []))
        else:
            groups[-1][1].append(join)
    return groups


def _using_after_commas(scope: Scope, schema: MappingSchema) -> None:
    """Compare the columns of a USING after a comma with the relations after that comma, as a
    JOIN binds tighter than a comma (:func:`_join_groups`): ``a, c JOIN b USING (id)`` is
    ``c.id = b.id``. qualify writes a USING as an ON that compares the first relation of the whole
    FROM that has the column, ``a.id = b.id``. A column an earlier USING since the comma joined is
    the COALESCE of the relations it joined, as qualify writes it, and so is the column the query
    names unqualified, which the USING merges: ``id`` is ``COALESCE(c.id, b.id)``, where qualify
    wrote ``COALESCE(a.id, b.id)``. A column of a bare star keeps qualify's expansion."""
    resolver: Resolver | None = None
    first: set[str] = set()
    merged: dict[str, list[list[str]]] = {}
    for at, (start, joins) in enumerate(_join_groups(scope.expression)):
        before = [str(start.this.alias_or_name)]
        joined: dict[str, list[str]] = {}
        for join in joins:
            name = str(join.this.alias_or_name)
            on = join.args.get('on')
            if join.meta.get(_USING) and on is not None:
                resolver = resolver or Resolver(scope, schema)
                for equal in on.flatten() if isinstance(on, exp.And) else [on]:
                    column = equal.expression
                    if not isinstance(equal, exp.EQ) or not isinstance(column, exp.Column):
                        continue
                    if at == 0:
                        first.add(column.name)
                        continue
                    tables = joined.get(column.name) or [
                        next((t for t in before if column.name in resolver.get_source_columns(t)), before[-1])
                    ]
                    sides = [exp.column(column.name, table=t) for t in tables]
                    equal.set('this', sides[0] if len(sides) == 1 else exp.func('coalesce', *sides))
                    if not join.is_semi_or_anti_join:
                        joined[column.name] = [*tables, name]
                scope.clear_cache()
            before.append(name)
        for column_name, tables in joined.items():
            merged.setdefault(column_name, []).append(tables)
    select = scope.expression
    # A name a USING merges in two places is ambiguous, and qualify's reading of it stays.
    names = {n: groups[0] for n, groups in merged.items() if len(groups) == 1 and n not in first}
    if not names:
        return
    starred = (
        {id(n) for item in select.expressions for n in item.walk()} if select.meta.get(_STARRED) else set()
    )
    for coalesce in list(select.find_all(exp.Coalesce)):
        args = [coalesce.this, *coalesce.expressions]
        name = args[0].name if isinstance(args[0], exp.Column) else ''
        if (
            name in names
            and all(isinstance(a, exp.Column) and a.name == name and not a.meta.get(_WRITTEN) for a in args)
            and coalesce.find_ancestor(exp.Select, exp.Join) is select
            and id(coalesce) not in starred
        ):
            coalesce.replace(exp.func('coalesce', *(exp.column(name, table=t) for t in names[name])))
            scope.clear_cache()


def _first_relation(start: exp.Expr, joins: list[exp.Join]) -> str:
    """The alias of the relation a group of :func:`_join_groups` starts from once its RIGHT JOINs
    are written as LEFT JOINs: the one read FROM or after the comma, or the last a RIGHT JOIN
    joins."""
    kept = start.this.alias_or_name
    for join in joins:
        if (join.side or '').upper() == 'RIGHT':
            kept = join.this.alias_or_name
    return str(kept)


def _drops_rows(join: exp.Join) -> bool:
    """Whether ``join`` can drop a row of the relations before it for what the columns it reads
    hold, NULL among them: an inner, CROSS, SEMI or ANTI join, or one of a table function, which
    gives no row of an empty list. A LEFT, RIGHT or FULL JOIN keeps every row before it, or with a
    RIGHT JOIN every row of what it joins."""
    return not join.side or (join.kind or '').upper() in ('SEMI', 'ANTI')


def _first_rows_kept(condition: exp.Expr) -> exp.Expr:
    """``condition``, a HAVING or QUALIFY, with each test that keeps the first row of a window's
    partition (``ROW_NUMBER() OVER (...) = 1``) taken as TRUE: a row read twice is the first row
    once, or two equal rows are, so it keeps the same values however many times a row is read."""

    def first(node: exp.Expr) -> exp.Expr:
        if isinstance(node, (exp.EQ, exp.LTE, exp.LT)):
            window, bound = node.this, node.expression
            if isinstance(node, exp.EQ) and isinstance(bound, exp.Window):
                window, bound = bound, window
            limit = 2 if isinstance(node, exp.LT) else 1
            if (
                isinstance(window, exp.Window)
                and isinstance(window.this, (exp.RowNumber, exp.Rank, exp.DenseRank))
                and isinstance(bound, exp.Literal)
                and bound.is_int
                and int(bound.name) == limit
            ):
                return exp.true()
        return node

    return condition.copy().transform(first)


def _ons_hold(scope: Scope) -> dict[int, tuple[frozenset[str] | None, frozenset[str] | None]]:
    """For each join of ``scope`` (by id), the aliases whose values its ON holds on, and those whose
    values it shapes, None for every alias. Joins nest to the left: ``a JOIN c ON p RIGHT JOIN b ON
    q`` is ``b LEFT JOIN (a JOIN c ON p) ON q``. An outer join's ON holds only on its side that may
    find no row: the relation a LEFT JOIN joins, those before a RIGHT JOIN, and neither side of a
    FULL JOIN. Any other ON holds on every row the joins before it make, and so on those a later
    LEFT JOIN joins to them; a RIGHT or FULL JOIN keeps every row of the relation it joins whatever
    held before it since the last comma (:func:`_join_groups`). An inner join's ON may leave no row
    at all, so it holds on the relations across a comma too. An ON shapes the values it holds on,
    and those of the relation a later LEFT or inner join joins by an ON that reads one of them,
    which finds its rows by what that side holds, NULL where the ON found none. It is not taken to
    hold there: the later ON can find a row for a NULL, as ``COALESCE`` can. A FULL JOIN keeps
    every row of both its sides, and its ON shapes neither's values. Where a clause after the join
    that can drop the rows an alias is NULL on reads it (:func:`_drops_rows`), the ON decides which
    rows of every side are kept, and shapes every alias: even where the clause keeps the rows it
    found none for, as ``c.id IS NULL`` does, it drops the others. So it does where a LIMIT or the
    like picks rows by how many there are. A RIGHT JOIN keeps every row of what it joins, and so
    decides only which rows of the relations before it are kept. A GROUP BY, a DISTINCT, a FULL
    JOIN and a LEFT JOIN of a LATERAL subquery or a table function keep a row of every row."""
    query = scope.expression
    position = {id(join): i for i, join in enumerate(query.args.get('joins') or [])}
    # For each alias, the position of the last join that drops the rows it is NULL on, or one past
    # them all where a filter reads it.
    dropped_at = {
        alias: i
        for i, join in enumerate(query.args.get('joins') or [])
        if _drops_rows(join)
        for alias in _aliases_read([join])
    }
    filters = [query.args.get(key) for key in ('where', 'having', 'qualify')]
    dropped_at |= dict.fromkeys(_aliases_read(filters), len(position))
    picked = _repeats_matter(scope, False) or '' in dropped_at  # '' may be any alias
    found: dict[int, tuple[frozenset[str] | None, frozenset[str] | None]] = {}
    for start, joins in _join_groups(query):
        before = [start.this.alias_or_name]
        made: dict[int, frozenset[str] | None] = {}
        # For each ON that holds on some aliases only, those that are NULL where it finds no row,
        # from the join at the position given on, and the RIGHT JOINs that read them.
        nulls: dict[int, tuple[set[str], int]] = {}
        rights: dict[int, list[int]] = {}
        for join in joins:
            side = (join.side or '').upper()
            alias = join.this.alias_or_name
            at = position[id(join)]
            read = _aliases_read([join])
            if side == 'RIGHT':
                for k, (aliases, _) in nulls.items():
                    if not aliases.isdisjoint(read):
                        rights.setdefault(k, []).append(id(join))
            if side in ('RIGHT', 'FULL'):
                nulls |= {k: (set(before), at) for k, v in made.items() if v is None}
                made = {k: frozenset(before) if v is None else v for k, v in made.items()}
            else:
                for aliases, _ in nulls.values():
                    if not aliases.isdisjoint(read):
                        aliases.add(alias)
            made[id(join)] = {
                'LEFT': frozenset({alias}),
                'RIGHT': frozenset(before),
                'FULL': frozenset(),
            }.get(side)
            if side == 'FULL':
                nulls[id(join)] = ({*before, alias}, at)
            elif (holds := made[id(join)]) is not None:
                nulls[id(join)] = (set(holds), at)
            before.append(alias)
        for k, v in made.items():
            if k not in nulls:
                found[k] = (v, None)
                continue
            aliases, since = nulls[k]
            if picked or any(dropped_at.get(a, -1) > since for a in aliases):
                found[k] = (v, None)
                continue
            shaped = set(aliases) if v else set()
            for right in rights.get(k, ()):
                shaped |= aliases | nulls[right][0]
            found[k] = (v, frozenset(shaped))
    return found


def _nullable_alias(select: exp.Expr, join: exp.Join) -> str | None:
    """The alias of the one relation on the side of ``join`` that may find no row: the one a LEFT
    JOIN joins, or the one read FROM or after a comma when a RIGHT JOIN is the first join to it
    (:func:`_join_groups`). None for another join."""
    side = (join.side or '').upper()
    if side == 'LEFT':
        return str(join.this.alias_or_name)
    if side == 'RIGHT':
        groups = _join_groups(select)
        return next(
            (str(start.this.alias_or_name) for start, joins in groups if joins and joins[0] is join), None
        )
    return None


_FILTERED = ('WHERE', 'HAVING', 'QUALIFY')


class _Clause(NamedTuple):
    """A clause that decides which rows a query returns."""

    label: str | None
    """How its condition is labelled, such as ``LEFT JOIN ON``; None if it records no condition."""
    terms: list[exp.Expr | _Printed | str]
    """What its condition says, in order: an expression over the query's columns, SQL printed as it
    is, or text."""
    parts: list[exp.Expr]
    """The parts of the query whose columns are references."""
    ordered: bool = False
    """Whether the order of the terms matters (ORDER BY), or they are sorted (GROUP BY)."""
    union: exp.SetOperation | None = None
    """For an ORDER BY of a set operation, the set operation, whose branches its terms name."""
    join: exp.Join | None = None
    """The join, for a join's ON."""


def _row_clauses(
    query: exp.Query, scope: Scope, selected: Mapping[int, Sequence[exp.Expr]], folded: Collection[int] = ()
) -> Iterator[_Clause]:
    """The joins, filters and grouping of ``query``, its DISTINCT and DISTINCT ON, LIMIT and OFFSET,
    the ORDER BY those pick rows by, the rows a set operation that removes duplicates compares, and
    the rows it makes from a table function, VALUES, an UNNEST, a LATERAL, a Snowflake TABLE(...),
    a PIVOT, an UNPIVOT or a CTE or subquery that reads no relation, and a sample of them.
    One walk gives both the conditions and the references; the WHERE of a scope in ``folded`` (by
    id) is part of a join's ON instead, and ``selected`` holds the set-returning calls each SELECT
    selects (see :func:`_made_rows`)."""
    args = query.args
    for join in args.get('joins') or []:
        on = join.args.get('on')
        label = ' '.join(x for x in (join.side, join.kind, 'JOIN ON') if x).upper()
        # The columns an UNNEST, FLATTEN or table function joined expands decide the rows too; a
        # joined subquery's own columns belong to its scope.
        expanded = [
            n for n in join.this.walk(prune=lambda n: isinstance(n, exp.Query)) if isinstance(n, exp.Column)
        ]
        matched = [on] if isinstance(on, exp.Expr) else []
        yield _Clause(
            label if matched else None,
            list(matched),
            [*matched, *(join.args.get('using') or []), *expanded],
            join=join,
        )
    for key, label in (('where', 'WHERE'), ('having', 'HAVING'), ('qualify', 'QUALIFY')):
        clause = args.get(key)
        if isinstance(clause, exp.Expr):
            here = not (key == 'where' and id(scope) in folded)
            yield _Clause(label if here else None, [clause.this], [clause])
    group = args.get('group')
    if isinstance(group, exp.Group) and group.expressions:
        yield _Clause('GROUP BY', list(group.expressions), [group])
    distinct = args.get('distinct')
    on = distinct.args.get('on') if isinstance(distinct, exp.Distinct) else None
    if isinstance(distinct, exp.Distinct) and isinstance(query, exp.Select):
        if isinstance(on, exp.Expr):
            keys = [_named(query, k) for k in (on.expressions if isinstance(on, exp.Tuple) else [on])]
            yield _Clause('DISTINCT ON', list(keys), list(keys))
        else:
            items = [s.unalias() for s in query.selects if not s.meta.get(PASSED_ON)]
            yield _Clause('DISTINCT', list(items), _selected(query))
    limit, offset = args.get('limit'), args.get('offset')
    if isinstance(limit, exp.Limit) and isinstance(limit.expression, exp.Expr):
        yield _Clause('LIMIT', [_Printed(limit.expression)], [])
    elif isinstance(limit, exp.Fetch):
        count = limit.args.get('count')
        yield _Clause('LIMIT', [_Printed(count) if isinstance(count, exp.Expr) else '1'], [])
    if isinstance(offset, exp.Offset) and isinstance(offset.expression, exp.Expr):
        yield _Clause('OFFSET', [_Printed(offset.expression)], [])
    order = args.get('order')
    if isinstance(order, exp.Order) and (limit or offset or isinstance(on, exp.Expr)):
        terms = list(order.expressions)
        if isinstance(query, exp.SetOperation):
            items = [
                item for term in terms for items in _branch_items(query, term).values() for item in items
            ]
            yield _Clause('ORDER BY', list(terms), items, ordered=True, union=query)
        else:
            named = [_named(query, term) for term in terms]
            yield _Clause('ORDER BY', list(named), list(named), ordered=True)
    if isinstance(query, exp.SetOperation):
        kind = type(query).__name__.upper()
        if query.args.get('distinct') or kind != 'UNION':
            items = [item for select in _branches(query) for item in _selected(select)]
            yield _Clause(kind, ['DISTINCT' if query.args.get('distinct') else 'ALL'], items)
    # A sample of the rows the query reads (DuckDB's USING SAMPLE), or of those of one source.
    sample = args.get('sample')
    if isinstance(sample, exp.TableSample):
        yield _Clause('SAMPLE', [_Printed(sample)], [])
    # Rows the query makes itself, from a table function, VALUES or a query that reads no relation,
    # which no column of a relation describes: what they are is in the SQL.
    for node, source in scope.selected_sources.values():
        sample = node.args.get('sample')
        if isinstance(sample, exp.TableSample):
            yield _Clause('SAMPLE', [_Printed(sample)], [])
        # A PIVOT groups the rows it reads and an UNPIVOT makes several rows of each.
        for pivot in node.args.get('pivots') or []:
            made = pivot.copy()
            made.set('alias', None)  # what it is called is not what it holds
            yield _Clause('ROWS FROM', [made], [])
        if isinstance(source, exp.Table) and not isinstance(source.this, exp.Identifier):
            yield _Clause('ROWS FROM', [source.this], [])
        elif isinstance(source, Scope) and isinstance(source.expression, exp.Values):
            values = source.expression.copy()
            values.set('alias', None)  # what it is called is not what it holds
            yield _Clause('ROWS FROM', [_Printed(values, unbracket=True)], [])
        elif isinstance(source, Scope) and not any(source.expression.find_all(*_ROW_SOURCES)):
            yield _Clause('ROWS FROM', [_Printed(source.expression, unbracket=True)], [])
    # An UNNEST, a LATERAL or a Snowflake TABLE(...) makes rows from each row of another source, and
    # no relation describes them.
    joined = [args.get('from_'), *(args.get('joins') or [])]
    for made in [*(j.this for j in joined if j is not None), *(args.get('laterals') or [])]:
        if isinstance(made, (exp.Unnest, exp.Lateral, exp.TableFromRows)):
            yield _Clause('ROWS FROM', [made], [])
    # A set-returning function the query selects makes several rows of each row it reads, as an
    # UNNEST joined does, and what they are follows the columns it reads.
    for call in selected.get(id(query), ()):
        yield _Clause('ROWS FROM', [call], [call])


# What a query reads rows from: a relation or table function, VALUES, or rows another source makes.
_ROW_SOURCES = (exp.Table, exp.Values, exp.Unnest, exp.Lateral, exp.TableFromRows)


def _selected(select: exp.Select) -> list[exp.Expr]:
    """The items of ``select`` that name columns, leaving out stars and the columns a star was made to
    pass on by name, which depend on what other queries read from it."""
    return [item.unalias() for item in select.selects if not _is_star(item) and not item.meta.get(PASSED_ON)]


def _branches(query: exp.Expr) -> Iterator[exp.Select]:
    """The SELECTs a set operation combines, through nested set operations and brackets."""
    while isinstance(query, exp.Subquery):
        query = query.this
    if isinstance(query, exp.SetOperation):
        yield from _branches(query.this)
        yield from _branches(query.expression)
    elif isinstance(query, exp.Select):
        yield query


def _branch_items(query: exp.SetOperation, term: exp.Expr) -> dict[str, list[exp.Expr]]:
    """The items of every branch of ``query`` that an ORDER BY ``term`` orders by, by the name or
    position it uses for them: a name or position is an item of the first branch, and so the item
    at the same place in every branch. ``a + b`` uses two names; a position is the whole term."""
    key = term.this if isinstance(term, exp.Ordered) else term
    branches = list(_branches(query))
    names = [name.lower() for name in branches[0].named_selects] if branches else []

    def at(index: int) -> list[exp.Expr]:
        return [b.selects[index].unalias() for b in branches if 0 <= index < len(b.selects)]

    if isinstance(key, exp.Literal) and not key.is_string and str(key.this).isdigit():
        return {key.sql(): at(int(str(key.this)) - 1)}
    found: dict[str, list[exp.Expr]] = {}
    for column in [key] if isinstance(key, exp.Column) else list(key.find_all(exp.Column)):
        if not column.table and column.name.lower() in names:
            found[column.name.lower()] = at(names.index(column.name.lower()))
    return found


_PART = r'(?:[\w$#]+|"(?:[^"]|"")*"|`(?:[^`]|``)*`|\[[^\]]*\])'
# A name, which needs no brackets inside another expression: its parts, each quoted or not.
_ATOM = re.compile(rf'{_PART}(?:\.{_PART})*(?:\.\*)?')


_TOKEN = re.compile(r'__kreading\d+__')
_V = TypeVar('_V')


# The set operations whose branches are in no order: an EXCEPT takes its second from its first.
_SET_OPERATION = re.compile(r'\b(?:UNION|INTERSECT)\(')


def _sorted_branches(text: str) -> str:
    """``text`` with the branches of each ``UNION(...)`` in it, as a set operation's column
    prints, in order, inner ones first."""
    if '(' not in text or not _SET_OPERATION.search(text):
        return text
    out: list[str] = []
    index = 0
    while (found := _SET_OPERATION.search(text, index)) is not None:
        out.append(text[index : found.end()])
        branches: list[str] = []
        start = position = found.end()
        depth, quote = 1, ''
        while position < len(text):
            char = text[position]
            if quote:
                quote = '' if char == quote else quote
            elif char in '\'"`':
                quote = char
            elif char == '(':
                depth += 1
            elif char == ')':
                depth -= 1
                if depth == 0:
                    branches.append(text[start:position])
                    break
            elif char == ',' and depth == 1 and text[position + 1 : position + 2] == ' ':
                branches.append(text[start:position])
                start = position + 2
            position += 1
        out.append(', '.join(sorted(_sorted_branches(b) for b in branches)) + ')')
        index = position + 1
    out.append(text[index:])
    return ''.join(out)


_DECIMAL = re.compile(r'(\d*)\.(\d*?)0+')

# Each comparison, and the one that says the same with its operands the other way round.
_MIRRORED: dict[type[exp.Expr], type[exp.Expr]] = {
    exp.EQ: exp.EQ,
    exp.NEQ: exp.NEQ,
    exp.NullSafeEQ: exp.NullSafeEQ,
    exp.NullSafeNEQ: exp.NullSafeNEQ,
    exp.GT: exp.LT,
    exp.LT: exp.GT,
    exp.GTE: exp.LTE,
    exp.LTE: exp.GTE,
}


def canonical_tree(tree: exp.Expr) -> exp.Expr:
    """``tree`` without the differences in how it was written that do not change what it means:
    the operands of a comparison in order (a constant, such as ``1`` or ``-1``, last, as it is
    usually written; otherwise by their text), with the
    comparison mirrored to match (``10 <= a`` is ``a >= 10``); the operands of ``AND`` and ``OR``
    flattened through brackets, in order and each once; the items of an ``IN`` list in order and
    each once; and decimals without trailing zeros (``1.10`` is ``1.1``; ``1.0`` stays a decimal).
    Rewritten in place: the result is ``tree`` or what replaced it."""
    # Reversed pre-order puts every node after its descendants, so each is ordered by the final
    # text of its operands.
    for node in reversed(list(tree.dfs())):
        mirrored = _MIRRORED.get(type(node))
        if mirrored is not None:
            left, right = node.this, node.expression
            if _order(right) < _order(left):
                tree = _replace(tree, node, mirrored(this=right, expression=left))
        elif isinstance(node, (exp.And, exp.Or)):
            if not isinstance(node.parent, type(node)):
                operands = {o.sql(): o for o in conjuncts(node)}
                combine = exp.and_ if isinstance(node, exp.And) else exp.or_
                tree = _replace(tree, node, combine(*(operands[k] for k in sorted(operands)), copy=False))
        elif isinstance(node, exp.In) and node.expressions:
            items = {e.sql(): e for e in node.expressions}
            node.set('expressions', [items[k] for k in sorted(items)])
        elif isinstance(node, exp.Literal) and not node.is_string:
            match = _DECIMAL.fullmatch(node.this)
            if match:
                node.set('this', f'{match[1]}.{match[2] or "0"}')
    return tree


def conjuncts(node: exp.Expr) -> list[exp.Expr]:
    """The operands of an ``AND`` (or an ``OR``), and of those it holds, in brackets or not."""
    found: list[exp.Expr] = []
    for operand in (node.this, node.expression):
        operand = operand.unnest()
        found += conjuncts(operand) if type(operand) is type(node) else [operand]
    return found


def _replace(tree: exp.Expr, node: exp.Expr, new: exp.Expr) -> exp.Expr:
    if node is tree:
        return new
    node.replace(new)
    return tree


def _order(operand: exp.Expr) -> tuple[bool, str]:
    """Constants (a literal, negated or not, NULL, TRUE, FALSE) sort last."""
    constant = operand.this if isinstance(operand, exp.Neg) else operand
    return isinstance(constant, (exp.Literal, exp.Null, exp.Boolean)), operand.sql()


def canonical_condition(text: str, dialect: DialectType = None) -> str:
    """A recorded condition (``JOIN ON: a = b``) in one form however it is written (see
    :func:`canonical_tree`), for comparing two versions of it: the text itself where it does not
    parse."""
    label, sep, rest = text.partition(': ')
    if not sep:
        label, rest = '', text
    try:
        tree = sqlglot.parse_one(rest, read=dialect)
    except PARSE_ERRORS:
        return text
    return f'{label}{sep}{canonical_tree(tree).sql(dialect=dialect)}'


def without_readings(text: str, dialect: DialectType = None) -> str:
    """``text``, canonical SQL, with each reading of a relation named by the relation (see
    :func:`reading_key`), for comparing what is said of a relation whichever reading it is said of."""
    if '#' not in text:
        return text
    try:
        tree = sqlglot.parse_one(text, read=dialect)
    except PARSE_ERRORS:
        return text
    # Only a relation's name is a reading's: a column may have a # in its own name.
    names = [c.args.get('table') for c in tree.find_all(exp.Column)]
    names += [t.this for t in tree.find_all(exp.Table)]
    for identifier in names:
        if not isinstance(identifier, exp.Identifier):
            continue
        relation, reading = split_reading(identifier.name)
        if reading:
            escaped = reading_key(relation)
            identifier.set('this', escaped)
            identifier.set('quoted', needs_quotes(escaped, dialect))
    return tree.sql(dialect=dialect)


_WORD = re.compile(r'[a-z_][a-z0-9_]*')


@functools.cache
def _meaningful_words(dialect: type[Dialect]) -> frozenset[str]:
    """The lower-case words ``dialect`` reads as something other than a column: its keywords (the
    literals ``true`` and ``null``, ``current_date`` and the other functions without brackets
    among them), the functions it parses without brackets, and the words its printer quotes, and
    ``while``, which sqlglot reads as the start of a loop wherever a statement can start."""
    words = {
        'while',
        *dialect.tokenizer_class.KEYWORDS,
        *dialect.parser_class.NO_PAREN_FUNCTION_PARSERS,
        *dialect.generator_class.RESERVED_KEYWORDS,
    }
    return frozenset(w.lower() for w in words)


@functools.lru_cache(maxsize=16384)
def needs_quotes(part: str, dialect: DialectType) -> bool:
    """Whether ``part``, one part of a name in canonical text, is quoted there: where it has a
    ``#``, which names a reading (see :func:`reading_key`), or where ``dialect`` would not read it
    back, alone, as a column of that name. ``ds6-module-2`` reads as a subtraction, ``2024`` and
    ``true`` as literals, ``end`` as a keyword: a column of a table function is named alone, so a
    part must read back as itself there as well as after a relation."""
    if '#' in part:
        return True
    resolved = Dialect.get_or_raise(dialect)
    # A plain word reads back as itself unless the dialect gives it a meaning of its own, which
    # spares parsing the commonest names, and the cache, which a large project's parts outgrow.
    if _WORD.fullmatch(part) and part not in _meaningful_words(type(resolved)):
        return False
    # The words the dialect's printer quotes itself, as a name may stand where only a name can.
    if part.lower() in resolved.generator_class.RESERVED_KEYWORDS:
        return True
    try:
        tree = sqlglot.parse_one(part, read=dialect)
    except PARSE_ERRORS:
        return True
    return not (
        isinstance(tree, exp.Column)
        and not tree.table
        and isinstance(tree.this, exp.Identifier)
        and not tree.this.quoted
        and tree.name == part
    )


@functools.lru_cache(maxsize=16384)
def sql_part(part: str, dialect: DialectType) -> str:
    """One part of a name in canonical text as SQL: quoted as ``dialect`` quotes where it needs it
    (see :func:`needs_quotes`), and as it is otherwise."""
    return exp.to_identifier(part, quoted=True).sql(dialect=dialect) if needs_quotes(part, dialect) else part


@functools.lru_cache(maxsize=16384)
def _sql_name(name: str, dialect: DialectType) -> str:
    """A name in canonical text (see :func:`reading_key`), a relation key or one with a column, as
    SQL: each part as :func:`sql_part` prints it."""
    parts = name.split('.')
    if len(parts) > 2 and parts[0] == 'file':
        # Files' paths are written as they are, not as a key escapes their dots (``x%2ecsv``).
        parts[2] = parts[2].replace('%2e', '.')
    return '.'.join(sql_part(part, dialect) for part in parts)


def _unquoted(name: str) -> str:
    """``db.main."orders#2"`` as the name it prints, ``db.main.orders#2``."""
    return '.'.join(part.strip('"`[]') for part in name.split('.'))


_MAX_LEAVES = 120
"""How many labellings of readings nothing tells apart are compared at most (see
:meth:`Canonical.name_readings`); beyond that, readings still tied are numbered in the order the
statement names them."""

_SET_OPERATIONS = ('UNION', 'INTERSECT')
# What may have operands in no order: =, <>, IS [NOT] DISTINCT FROM, a comparison, AND, OR, an IN
# list and a set operation's branches.
_UNORDERED = re.compile(r'[=<>]|\b(?:AND|OR|IN|DISTINCT)\b|\b(?:UNION|INTERSECT)\(', re.IGNORECASE)

# A text in which readings are to be named, as a tree of the parts that do not depend on what the
# readings are named, already printed, and those that do: ``('t', token)`` a reading, ``('s',
# parts)`` parts in a row, ``('c', name, operands)`` operands whose order does not matter, and
# ``('b', template)`` text whose set operations' branches are put in order once printed.
_Template = Any


def _template(node: Any) -> _Template:
    """The template of a parsed text (see ``_Template``): each node by its kind and arguments, the
    operands of =, <>, AND, OR, a UNION or INTERSECT and an IN list in any order, and a comparison
    by which side is the smaller, however it is written (``a < b`` is ``b > a``)."""
    if isinstance(node, exp.Identifier):
        return ('t', node.name) if _TOKEN.fullmatch(node.name) else f'`{node.name.lower()}`'
    if not isinstance(node, exp.Expr):
        return repr(node)
    if isinstance(node, (exp.And, exp.Or)):
        flat: list[exp.Expr] = []
        stack = [node]
        while stack:
            item = stack.pop()
            if type(item) is type(node):
                stack += [item.expression, item.this]
            else:
                flat.append(item)
        return _sealed(('c', node.key, tuple(_template(o) for o in flat)))
    if isinstance(node, (exp.EQ, exp.NEQ, exp.NullSafeEQ, exp.NullSafeNEQ)):
        return _sealed(('c', node.key, (_template(node.this), _template(node.expression))))
    if isinstance(node, (exp.LT, exp.LTE, exp.GT, exp.GTE)):
        low, high = (
            (node.this, node.expression)
            if isinstance(node, (exp.LT, exp.LTE))
            else (node.expression, node.this)
        )
        operator = 'lte' if isinstance(node, (exp.LTE, exp.GTE)) else 'lt'
        return _sealed(
            ('c', operator, (_sealed(('s', ('<', _template(low)))), _sealed(('s', ('>', _template(high))))))
        )
    if isinstance(node, exp.In) and node.expressions and len(node.args) == 2:
        items = _sealed(('c', 'items', tuple(_template(e) for e in node.expressions)))
        return _sealed(('s', ('in(', _template(node.this), ',', items, ')')))
    if isinstance(node, exp.Anonymous) and str(node.this).upper() in _SET_OPERATIONS:
        return _sealed(('c', str(node.this).upper(), tuple(_template(e) for e in node.expressions)))
    parts: list[_Template] = [f'{node.key}(']
    for key in sorted(node.args):
        value = node.args[key]
        if value is None or value is False or (isinstance(value, list) and not value):
            continue
        parts.append(f'{key}=')
        if isinstance(value, list):
            for item in value:
                parts += [_template(item), ',']
        else:
            parts.append(_template(value))
        parts.append(';')
    parts.append(')')
    return _sealed(('s', tuple(parts)))


def _sealed(template: _Template) -> _Template:
    """``template`` printed where nothing in it is a reading, with its printed parts run together."""
    tag = template[0]
    if tag == 's':
        parts: list[_Template] = []
        for part in template[1]:
            if isinstance(part, str) and parts and isinstance(parts[-1], str):
                parts[-1] += part
            else:
                parts.append(part)
        if len(parts) == 1 and isinstance(parts[0], str):
            return parts[0]
        return ('s', tuple(parts))
    if tag == 'c' and all(isinstance(o, str) for o in template[2]):
        return _rendered(template, str)
    return template


def _rendered(template: _Template, mark: Callable[[str], str]) -> str:
    """``template`` printed with each reading as ``mark`` names it."""
    if isinstance(template, str):
        return template
    tag = template[0]
    if tag == 't':
        return mark(template[1])
    if tag == 's':
        return ''.join(_rendered(p, mark) for p in template[1])
    if tag == 'c':
        return f'{template[1]}{{{",".join(sorted(_rendered(o, mark) for o in template[2]))}}}'
    return _sorted_branches(_rendered(template[1], mark))


def _raw_template(text: str) -> _Template:
    """The template of a text that does not parse: as it is, its set operations' branches in order."""
    parts: list[_Template] = []
    last = 0
    for match in _TOKEN.finditer(text):
        parts += [text[last : match.start()], ('t', match.group())]
        last = match.end()
    parts.append(text[last:])
    return ('b', _sealed(('s', tuple(parts))))


def _inline(text: str) -> exp.Expr:
    """An already-canonical expression placed inside another, bracketed unless it is a name."""
    return exp.Var(this=text) if _ATOM.fullmatch(text) else exp.Paren(this=exp.Var(this=text))


def _unbracket(text: str) -> str:
    """Drop brackets that enclose the whole expression: ``(a / 100)`` becomes ``a / 100``."""
    while text.startswith('(') and text.endswith(')'):
        depth = 0
        for index, char in enumerate(text):
            depth += char == '('
            depth -= char == ')'
            if depth == 0 and index < len(text) - 1:
                return text
        text = text[1:-1]
    return text


OUTER_SIDES = ('LEFT', 'RIGHT', 'FULL')
"""The sides of an outer join, as ``Join.side`` spells them."""


def _inner_joins(query: exp.Expr) -> set[int]:
    """The ids of ``query``'s inner joins: a JOIN, INNER JOIN, CROSS JOIN or comma join, which
    commute with each other, of a relation, CTE or subquery rather than of rows another source
    makes (an UNNEST, a LATERAL, a table function of another source's columns)."""
    return {
        id(join)
        for join in query.args.get('joins') or []
        if not join.side
        and (join.kind or '').upper() in ('', 'INNER', 'CROSS')
        and not join.args.get('method')
        and not isinstance(join.this, (exp.Unnest, exp.Lateral, exp.TableFromRows))
    }


def _joined(scope: Scope, join: exp.Join) -> tuple[exp.Expr, exp.Table | Scope] | None:
    """What ``join`` joins in ``scope``: the reference to it and the table or query it reads. The
    right side of a SEMI or ANTI join selects no column, so it is not among the scope's selected
    sources, yet which relation it is decides which rows the join keeps."""
    name = join.this.alias_or_name
    selected = scope.selected_sources.get(name)
    if selected is None and isinstance(source := scope.sources.get(name), (exp.Table, Scope)):
        return join.this, source
    return selected


def _names(text: str, reading: str) -> bool:
    """Whether ``text``, a condition, names the relation or reading ``reading``."""
    return re.search(rf'(?<![\w"]){re.escape(reading)}(?![\w"#])', text) is not None


def in_context(condition: str, side: str | None = None, before: Sequence[str] = ()) -> str:
    """``condition`` labelled with where it applies, so that moving it changes it.

    A WHERE on the nullable side of an outer join (``side``: ``LEFT``, ``RIGHT`` or ``FULL``)
    decides which rows join, not which rows there are: it is a ``LEFT JOIN WHERE``. A condition
    applied before a window function or QUALIFY (``WINDOW``) or a LIMIT or OFFSET (``LIMIT``)
    changes what they see: it lists them, nearest first, as ``WHERE BEFORE WINDOW, LIMIT``.
    ``before`` adds steps further away than those the label lists already."""
    label, sep, rest = condition.partition(': ')
    if not sep:
        return condition
    base, _, earlier = label.partition(' BEFORE ')
    if side and base == 'WHERE':
        base = f'{side} JOIN WHERE'
    steps = [s for s in earlier.split(', ') if s] + list(before)
    return f'{base} BEFORE {", ".join(steps)}: {rest}' if steps else f'{base}: {rest}'


def _steps_after(query: exp.Expr, clause: str) -> list[str]:
    """The steps of ``query`` that see the rows its ``clause`` leaves: its window functions and
    QUALIFY after its joins, filters and grouping, and its LIMIT or OFFSET after everything."""
    args = query.args
    window = isinstance(query, exp.Select) and (
        bool(args.get('qualify')) or any(item.find(exp.Window) for item in query.selects)
    )
    limited = bool(args.get('limit') or args.get('offset'))
    if clause in ('LIMIT', 'OFFSET', 'ORDER BY'):
        return []
    if clause in ('QUALIFY', 'DISTINCT', 'DISTINCT ON'):
        return ['LIMIT'] if limited else []
    return (['WINDOW'] if window else []) + (['LIMIT'] if limited else [])


@dataclass
class _Scopes:
    """Where each scope of a statement, and each table it reads, sits: on the nullable side of
    an outer join, and before which window functions, QUALIFYs and LIMITs."""

    sides: dict[int, str] = field(default_factory=dict)
    """The side of the outer join each scope (by id) is on the nullable side of."""
    before: dict[int, list[str]] = field(default_factory=dict)
    """The steps that see each scope's rows after the scope itself, nearest first."""
    nullable: dict[str, str] = field(default_factory=dict)
    """Tables read only on the nullable side of an outer join, with its side, each keyed as
    :func:`_scopes` is asked to key its readings."""
    read_before: dict[str, list[str]] = field(default_factory=dict)
    """Tables read before a window function, QUALIFY or LIMIT, with those steps, keyed so too."""
    folded: dict[int, Scope] = field(default_factory=dict)
    """For an outer join (by id) whose side that may find no row is one CTE or subquery that only
    selects and filters (:func:`_nullable_alias`), that scope: its WHERE is part of the join's ON,
    as it decides the same rows."""
    stars: dict[str, list[str]] = field(default_factory=dict)
    """Tables whose every column reaches the output through a ``SELECT *`` that could not be
    expanded, with the columns the star leaves out."""


def _scopes(
    root: Scope, key: Callable[[exp.Table, str], str], segment: Callable[[exp.Expr], str] | None = None
) -> _Scopes:
    """Where each scope of ``root``, and each table it reads, sits, by reading: each table is keyed
    by ``key`` from the table and the path of the CTE references it is read through, each
    reference's part of it given by ``segment``. Each reference to a CTE reads its rows once more,
    and two references can sit on two sides of a join: ``r a LEFT JOIN r b`` finds no row of
    ``b``'s reading of what ``r`` reads, and every row of ``a``'s."""
    found = _Scopes()
    # Each scope's readings, in the order they are found: the path of the CTE references it is
    # read through, the side of an outer join it is on the nullable side of, and the steps after it.
    readings: dict[int, dict[tuple[str, str | None, tuple[str, ...]], None]] = {}
    table_reads: dict[str, list[tuple[str | None, list[str]]]] = {}
    references: Counter[int] = Counter()
    # Reversed, a scope comes before the scopes it reads.
    for scope in reversed(list(root.traverse())):
        reads = list(readings.get(id(scope), ()))
        if not reads and scope.parent is not None:
            # A union's branch, or a subquery in a filter: where its parent's filters are, in each
            # of its parent's readings.
            steps = tuple(_steps_after(scope.parent.expression, 'WHERE'))
            parent = readings.get(id(scope.parent), {})
            reads = [(path, side, steps + before) for path, side, before in parent]
        if not reads:
            reads = [('', None, ())]
        readings[id(scope)] = dict.fromkeys(reads)
        if all(side for _, side, _ in reads):
            found.sides[id(scope)] = str(reads[0][1])
        found.before[id(scope)] = list(reads[0][2])
        select = scope.expression
        if not isinstance(select, exp.Select):
            continue
        nullable = _nullable_names(select, list(scope.selected_sources))
        for path, side, before in reads:
            inner = (*_steps_after(select, 'WHERE'), *before)
            for name, (node, source) in scope.selected_sources.items():
                read = side or nullable.get(name)
                if isinstance(source, Scope):
                    through = path + (segment(node) if segment else '')
                    readings.setdefault(id(source), {})[through, read, inner] = None
                elif isinstance(source, exp.Table):
                    table_reads.setdefault(key(source, path), []).append((read, list(inner)))
        for _, source in scope.selected_sources.values():
            if isinstance(source, Scope):
                references[id(source)] += 1
        for join in select.args.get('joins') or []:
            joined = scope.selected_sources.get(_nullable_alias(select, join) or '')
            target = joined[1] if joined else None
            if isinstance(target, Scope) and _filters_only(target):
                found.folded[id(join)] = target
    for table, table_read in table_reads.items():
        if all(r[0] for r in table_read):
            found.nullable[table] = str(table_read[0][0])
        if table_read[0][1]:
            found.read_before[table] = table_read[0][1]
    # A folded scope read more than once is read elsewhere too, where its WHERE is its own.
    for join_id, source in list(found.folded.items()):
        if references[id(source)] != 1:
            del found.folded[join_id]
    _star_reads(root, key, found.stars, segment)
    return found


def _filters_only(scope: Scope) -> bool:
    """Whether ``scope`` only selects and filters rows, so its WHERE could as well be in the ON
    of a join that reads it."""
    select = scope.expression
    if not isinstance(select, exp.Select) or not isinstance(select.args.get('where'), exp.Where):
        return False
    shaping = ('group', 'having', 'qualify', 'distinct', 'limit', 'offset', 'joins')
    return not any(select.args.get(k) for k in shaping) and not any(
        i.find(exp.Window) for i in select.selects
    )


def _star_reads(
    scope: Scope,
    key: Callable[[exp.Table, str], str],
    found: dict[str, list[str]],
    segment: Callable[[exp.Expr], str] | None = None,
    path: str = '',
) -> None:
    """The tables whose columns ``scope`` outputs through a ``SELECT *`` or ``t.*`` it could not
    expand, through the CTEs and subqueries the star reads, each with the columns it leaves out:
    each keyed by ``key`` from the table and the path of the CTE references it is read through,
    each reference's part of it given by ``segment``."""
    select = scope.expression
    if isinstance(select, exp.SetOperation):
        for branch in scope.set_operation_scopes:
            _star_reads(branch, key, found, segment, path)
        return
    if not isinstance(select, exp.Select):
        return
    for item in select.selects:
        star = item.this if isinstance(item, exp.Column) else item
        if not isinstance(star, exp.Star):
            continue
        left_out = star.args.get('except_') or star.args.get('except') or []
        excluded = [c.name.lower() for c in left_out if isinstance(c, exp.Column)]
        if isinstance(item, exp.Column) and item.table:
            sources = [scope.selected_sources[item.table]] if item.table in scope.selected_sources else []
        else:
            sources = list(scope.selected_sources.values())
        for node, source in sources:
            if isinstance(source, exp.Table):
                found.setdefault(key(source, path), excluded)
            elif isinstance(source, Scope):
                _star_reads(source, key, found, segment, path + (segment(node) if segment else ''))


def _nullable_names(select: exp.Select, names: list[str]) -> dict[str, str]:
    """The relations ``select`` reads, by name, that an outer join may find no row of: the one a
    LEFT JOIN joins, those before a RIGHT JOIN since the last comma (:func:`_join_groups`), and both
    sides of a FULL JOIN."""
    joined = {j.this.alias_or_name for j in select.args.get('joins') or []}
    found: dict[str, str] = {}
    for start, joins in _join_groups(select):
        # Before the first comma, any relation the joins do not join, as the FROM.
        earlier = (
            [start.this.alias_or_name]
            if isinstance(start, exp.Join)
            else [n for n in names if n not in joined]
        )
        for join in joins:
            name = join.this.alias_or_name
            side = (join.side or '').upper()
            if side in ('LEFT', 'FULL'):
                found.setdefault(name, side)
            if side in ('RIGHT', 'FULL'):
                for other in earlier:
                    found.setdefault(other, side)
            earlier.append(name)
    return found


def _named(query: exp.Query, term: exp.Expr) -> exp.Expr:
    """``term`` of an ORDER BY or DISTINCT ON with each bare name of a select item, which they may
    use, replaced by that item's expression."""
    if not isinstance(query, exp.Select):
        return term
    items = {i.alias_or_name.lower(): i.unalias() for i in query.selects if not isinstance(i, exp.Star)}

    def replace(node: exp.Expr) -> exp.Expr:
        if isinstance(node, exp.Column) and not node.table and node.name.lower() in items:
            named = items[node.name.lower()]
            return node if named is node or named == node else named.copy()
        return node

    return term.transform(replace)


def _select_through_laterals(scope: Scope) -> None:
    """Make a lateral subquery's columns those its SELECT makes. sqlglot gives a lateral a scope of
    its own around the subquery's, and a column traced into it reads every column of the LATERAL,
    the outer columns it is correlated on among them, rather than the select that makes it."""
    for name, source in list(scope.sources.items()):
        if not (
            isinstance(source, Scope)
            and isinstance(source.expression, exp.Lateral)
            and isinstance(source.expression.this, exp.Subquery)
            and len(source.subquery_scopes) == 1
        ):
            continue
        inner = source.subquery_scopes[0]
        if not isinstance(inner.expression, exp.Query):
            continue
        # The subquery's own scope lacks the outer relations the lateral's has. Only those its
        # select list reads are added, so that a star in it still selects its own relations alone.
        for column in (c for select in inner.expression.selects for c in select.find_all(exp.Column)):
            if column.table not in inner.sources and column.table in source.sources:
                inner.sources[column.table] = source.sources[column.table]
        scope.sources[name] = inner


def _spell_out_group_by_all(select: exp.Expr) -> None:
    """Rewrite ``GROUP BY ALL`` as the select items it groups by, those without an aggregate, a
    window function or a function sqlglot does not know, so that its columns are references and its
    condition names them."""
    group = select.args.get('group')
    if not isinstance(select, exp.Select) or not isinstance(group, exp.Group):
        return
    if not group.args.get('all') or group.expressions:
        return
    # A function sqlglot does not know (a user-defined aggregate, or one such as DuckDB's product)
    # could aggregate, so an item that calls one is left out rather than claimed as a key.
    keys = [s.unalias().copy() for s in select.selects if not s.find(exp.AggFunc, exp.Window, exp.Anonymous)]
    if keys:
        group.set('all', None)
        group.set('expressions', keys)
    else:
        select.set('group', None)  # only aggregates: one row, as with no GROUP BY at all


class Rows(NamedTuple):
    """The conditions that decide the rows a query reads (:meth:`Canonical.rows_read`)."""

    whether: frozenset[str]
    """Those that decide whether each row is read at all, or, below one that picks rows by how
    many there are, as a LIMIT does, how many times."""
    times: frozenset[str]
    """Those that decide only how many times a row is read: the ON of a left join, and the
    conditions of the side it joins, where nothing else reads that side."""


class _Repeats(Enum):
    """How the conditions of a scope decide the rows a value reads through it."""

    SPLIT = 'split'
    """Those that only repeat rows apart from those that decide whether they are read."""
    MATTER = 'matter'
    """Every one decides whether: how many times a row is read decides which rows are."""
    ONLY = 'only'
    """Every one decides only how many times a row of the other side of a left join is read."""


class Canonical:
    """Column expressions and conditions in terms of physical columns only: CTEs, subqueries and
    aliases inlined, each column named by its relation key, as the graph holds them."""

    def __init__(self, dialect: DialectType, default_catalog: str | None, default_db: str | None) -> None:
        self.dialect = dialect
        self.default_catalog = default_catalog
        self.default_db = default_db
        # Keyed by id(), so each entry keeps its node alive: lineage nodes built for conditions are
        # temporary, and a freed node's id can be reused by the next one.
        self.memo: dict[tuple[int, str], tuple[LineageNode, str]] = {}
        self.sources: _Sources | None = None
        self.scopes: dict[int, Scope] = {}
        self.tracer = _Tracer(dialect)
        self.schema: MappingSchema | None = None  # what the tracer traces a set operation's columns by
        self.by_name: dict[tuple[int, str], LineageNode | None] = {}  # see trace()
        # Readings of a relation the statement reads more than once are printed as tokens, and
        # named once every condition and formula is printed (see :meth:`name_readings`).
        self.repeated: set[int] = set()  # the ids of the tables of such relations
        self.ctes: dict[str, int] = {}  # by path segment, the CTE a reference referenced twice names
        self.tokens: dict[tuple[str, int], str] = {}  # by path through CTEs and id of the table
        self.relations: dict[str, str] = {}  # the relation each token is a reading of
        self.names: dict[str, str] = {}  # each token's name in SQL, once named
        self.readings: dict[str, str] = {}  # each token's name as a key (db.main.orders#2)
        # The conditions whose terms are in no order, with their terms: put in order again once
        # their readings are named.
        self.term_lists: dict[str, list[str]] = {}
        self.star_lists: dict[str, list[str]] = {}  # a star over several relations, by its text
        # Each condition's text, as printed before its readings are named, to the queries (by
        # ``id``) whose clauses give it, with where in each it holds.
        self.condition_scopes: dict[str, dict[int, list[_Where]]] = {}
        # Each condition's text, as printed before its readings are named, to the clauses that give
        # it: the query (by ``id``) and the join (by ``id``) or the clause's label.
        self.origins: dict[str, set[tuple[int, int | str]]] = {}
        self._wheres: dict[int, list[tuple[str, _Where]]] = {}
        self._read: dict[tuple[int, str], tuple[LineageNode, frozenset[Reading]]] = {}
        # The subqueries each condition of a query (by ``id`` and text) reads, each with whether
        # only its giving a row or none matters (EXISTS), and the conditions they bring.
        self._subqueries: dict[tuple[int, str], list[tuple[Scope, bool]]] = {}
        self._beneath: dict[tuple[int, str], frozenset[str]] = {}
        self._rows: dict[int, Rows] = {}

    def held(self, query: int, child: LineageNode | None, shaping: bool = False) -> frozenset[str]:
        """The conditions of ``query`` that hold on the rows of ``child``, an input of one of its
        values (None for a value with none, as ``COUNT(*)``): those on the alias it is read through,
        whose filters read no other reading of a relation it is read from (:func:`_apart`). With
        ``shaping``, those that shape its values there, as the ON of a left join does the side of
        another whose ON reads it (:class:`_Where`)."""
        wheres = self._wheres.get(query)
        if not wheres:
            return frozenset()
        alias = _alias_read(child) if child is not None else None
        mine: frozenset[Reading] | None = None
        found: set[str] = set()
        for text, where in wheres:
            aliases = where.shapes if shaping else where.only
            if aliases is not None and alias not in aliases:
                continue
            if where.readings and child is not None:
                if mine is None:
                    mine = self.read_from(child, self.reference(self.scopes.get(query), alias))
                if any(_apart(theirs, ours) for theirs in where.readings for ours in mine):
                    continue
            found.add(text)
        return frozenset(found)

    def rows_read(self, query: int) -> Rows:
        """The conditions that shape a value of ``query`` that reads no column, as ``COUNT(*)``,
        ``1`` or ``ROW_NUMBER() OVER ()``: it follows how many rows the query reads, which each of
        its conditions but an ORDER BY can change, and each of those of the CTEs, subqueries and set
        operation branches it reads rows from. Below a condition that picks some rows over others,
        which rows reach it matters too, so every condition does, as for a value read from them.
        Of these, the ON of a left join and the conditions of the side it joins decide only how many
        times each row of the other side is read (``times``), where nothing else reads that side;
        each other decides whether a row is read at all (``whether``)."""
        if query not in self._rows:
            scope = self.scopes.get(query)
            whether: set[str] = set()
            times: set[str] = set()
            if scope is not None:
                self._rows_read(scope, False, False, _Repeats.SPLIT, whether, times, set())
            self._rows[query] = Rows(frozenset(whether), frozenset(times - whether))
        return self._rows[query]

    def beneath(self, query: int, texts: Iterable[str]) -> frozenset[str]:
        """The conditions that decide what the subqueries the conditions ``texts`` of ``query``
        read give, and so whether those conditions keep a row: each of the subquery's own and of
        those it reads rows from, or for an EXISTS, those that can change whether it gives a row
        (:meth:`rows_read`)."""
        found: set[str] = set()
        for text in texts:
            key = (query, text)
            if key not in self._subqueries:
                continue
            if key not in self._beneath:
                inner: set[str] = set()
                seen: set[tuple[int, bool, _Repeats]] = set()
                for scope, exists in self._subqueries[key]:
                    self._rows_read(scope, not exists, True, _Repeats.MATTER, inner, inner, seen)
                self._beneath[key] = frozenset(inner)
            found |= self._beneath[key]
        return frozenset(found)

    def _rows_read(
        self,
        scope: Scope,
        which: bool,
        counted: bool,
        repeats: _Repeats,
        whether: set[str],
        times: set[str],
        seen: set[tuple[int, bool, _Repeats]],
    ) -> None:
        """Add the conditions of ``scope`` and of the scopes it reads rows from that decide which
        rows it gives (``which``), or else how many: of its own rows if ``counted``, or of those it
        reads, which an aggregate with no GROUP BY makes one row of. Each goes to ``times`` if it
        decides only how many times a row is read (see :class:`_Repeats`), else to ``whether``."""
        if (id(scope), which, repeats) in seen:
            return
        seen.add((id(scope), which, repeats))
        query = scope.expression
        if repeats is _Repeats.SPLIT and _repeats_matter(scope, which):
            repeats = _Repeats.MATTER
        joins = _repeating_joins(scope, which) if repeats is _Repeats.SPLIT else {}
        clauses = {id(join) for join in joins.values()}

        def repeating(text: str) -> bool:
            if repeats is not _Repeats.SPLIT:
                return repeats is _Repeats.ONLY
            mine = {clause for at, clause in self.origins.get(text, ()) if at == id(query)}
            return bool(mine) and mine <= clauses

        texts = {text for text, _ in self._wheres.get(id(query), ())}
        one_row = False
        if not which:
            labels = {text: text.partition(': ')[0].partition(' BEFORE ')[0] for text in texts}
            # The order a LIMIT picks rows in never changes how many it picks.
            texts = {text for text in texts if labels[text] != 'ORDER BY'}
            one_row = counted and _one_row(query) and 'ROWS FROM' not in labels.values()
            if one_row:
                texts = {text for text in texts if labels[text] in _COUNTED}
            which = any(labels[text] not in _COUNTED for text in texts)
        repeated = {text for text in texts if repeating(text)}
        whether |= texts - repeated
        times |= repeated
        whether |= self.beneath(id(query), texts - repeated)
        times |= self.beneath(id(query), repeated)
        if one_row:
            return
        for inner in scope.set_operation_scopes:
            if isinstance(inner, Scope):
                self._rows_read(inner, which, True, repeats, whether, times, seen)
        for node, source in scope.selected_sources.values():
            if isinstance(source, Scope):
                below = _Repeats.ONLY if id(node) in joins else repeats
                self._rows_read(source, which, True, below, whether, times, seen)

    def reference(self, scope: Scope | None, alias: str | None) -> str:
        """The path segment of the reference to a CTE referenced more than once that ``alias`` in
        ``scope`` names, if it names one (see :meth:`through`)."""
        if scope is None or not alias:
            return ''
        selected = scope.selected_sources.get(alias)
        segment = f'/{id(selected[0])}' if selected is not None else ''
        return segment if segment in self.ctes else ''

    def read_from(self, node: LineageNode, path: str) -> frozenset[Reading]:
        """The readings of relations ``node``'s value is read from, row for row, through the CTE
        references ``path`` names, as the statement's conditions and formulas name them."""
        key = (id(node), path)
        cached = self._read.get(key)
        if cached is not None and cached[0] is node:
            return cached[1]
        if isinstance(node.expression, exp.Table):
            found = frozenset({self.reading(node.expression, path)})
        else:
            self._read[key] = (node, frozenset())  # guards against a cycle
            scope = self.scopes.get(id(node.source))
            below: set[Reading] = set()
            for child in node.downstream:
                below |= self.read_from(child, path + self.reference(scope, _alias_read(child)))
            found = frozenset(below)
        self._read[key] = (node, found)
        return found

    def reading(self, table: exp.Table, path: str = '') -> Reading:
        """A reading of ``table`` through the CTE references ``path`` names: its relation, and the
        token that stands for this reading where the statement reads the relation more than once,
        else the relation again, as one reading of a relation read once is any other."""
        key = self.key(table)
        return (key, self.relation(table, path) if id(table) in self.repeated else key)

    def reading_name(self, reading: Reading) -> str:
        """A reading's name as canonical text has it, once the readings are named
        (``db.main.orders#2``, or the relation key for a relation read once)."""
        relation, token = reading
        return self.reading_of(token) if token in self.relations else reading_key(relation)

    def column_readings(
        self, column: exp.Column, scope: Scope, schema: MappingSchema, path: str = ''
    ) -> frozenset[Reading]:
        """The readings of relations a column of ``scope``'s query is read from, row for row."""
        alias = column.table
        found = scope.selected_sources.get(alias)
        source = found[1] if found else None
        if isinstance(source, exp.Table) and isinstance(source.this, (exp.Identifier, exp.Func)):
            return frozenset({self.reading(source, path)})
        if isinstance(source, Scope):
            try:
                traced = self.tracer.trace(column.name, source, schema)
                return self.read_from(traced, path + self.through(scope, column))
            except (SqlglotError, ValueError, KeyError, IndexError, AttributeError):
                pass
        # Where it comes from is not known: apart from every reading (see :func:`_apart`).
        return frozenset({('*', f'{path}/{alias}')})

    def prepare(self, root: Scope) -> None:
        """Find the relations ``root`` reads more than once: in two places, or in a CTE that two
        references read."""
        self.scopes = {id(inner.expression): inner for inner in root.traverse()}
        readings = Readings(root, self.key)
        if not readings.tables:
            return
        self.ctes = {
            f'/{r}': cte for r, cte in readings.references.items() if len(readings.referrers[cte]) > 1
        }
        totals = readings.counts()
        self.repeated = {i for i in readings.tables if totals[readings.keys[i]] > 1}

    def key(self, table: exp.Table) -> str:
        """The key canonical text names ``table`` by: its relation's, or for a table function that
        reads no files by a literal path (``range(3)``, ``read_parquet($path)``), whose rows are of
        no relation, its call as one part of a key (``range(0, 3)``), so that the columns of two such
        functions in one query, or of two readings of one, are named apart."""
        if table.name:
            return table_key(table, self.default_catalog, self.default_db)
        return key_part(table.this.sql(dialect=self.dialect))

    def relation(self, table: exp.Table, path: str = '') -> str:
        """How ``table``, read through the CTE references ``path`` names, is named in a canonical
        expression: by its relation, or, where the statement reads that relation more than once,
        by a token for this reading, named later (see :meth:`name_readings`)."""
        key = self.key(table)
        if id(table) not in self.repeated:
            return _sql_name(reading_key(key), self.dialect)
        token = self.tokens.get((path, id(table)))
        if token is None:
            token = self.tokens[path, id(table)] = f'__kreading{len(self.tokens)}__'
            self.relations[token] = key
        return token

    def column(self, table: exp.Table, name: str, path: str = '') -> str:
        """How the column ``name`` of ``table``, read through the CTE references ``path`` names, is
        named in canonical text: by its relation, or a table function's by its call (see
        :meth:`key`), as :meth:`relation` names either."""
        return f'{self.relation(table, path)}.{sql_part(name, self.dialect)}'

    def segment(self, reference: exp.Expr) -> str:
        """The path segment of ``reference``, a reference to a CTE, if the CTE is referenced more
        than once: each reference reads the relations in it once more."""
        segment = f'/{id(reference)}'
        return segment if segment in self.ctes else ''

    def through(self, scope: Scope | None, column: exp.Column) -> str:
        """The path segment of the reference to a CTE referenced more than once that ``column`` in
        ``scope`` reads, if it reads one: each reference reads the relations in it once more."""
        if scope is None or not column.table:
            return ''
        selected = scope.selected_sources.get(column.table)
        segment = f'/{id(selected[0])}' if selected is not None else ''
        return segment if segment in self.ctes else ''

    def name_readings(self, texts: Iterable[str]) -> None:
        """Name the tokens in ``texts``: the statement's conditions, its columns' formulas and what
        it says of each reading besides (on the nullable side of a join, before a window or a
        LIMIT, read through a star).

        Every reading of a relation the statement reads more than once is named by a number,
        ``db.main."orders#1"``, so that which reading each column is from, which is what a
        self-join means, is in what the statement prints. The numbers are a canonical labelling:
        of all the ways to number the readings, the one whose texts, printed with the operands of
        =, <>, AND, OR and a set operation in order, come first. That does not depend on aliases,
        on the order of select items, CTEs or union branches, nor on which side of an = a column
        is written, and two statements print the same only where some numbering makes their texts
        the same. Readings are first told apart by what is said of each, refined by what is said
        of the readings it is said with, so only readings still tied are numbered every way; past
        ``_MAX_LEAVES`` ways, the readings still tied are numbered in the order the statement
        names them.

        A CTE referenced more than once is read once more by each reference, numbered the same
        way: ``"orders#2/1"`` is the CTE's second reading of orders through the CTE's first
        reference."""
        info: dict[str, tuple[tuple[str, int], tuple[tuple[str, str], ...]]] = {}
        objects: list[tuple[str, Any]] = []
        group: dict[tuple[str, Any], tuple[str, Any]] = {}
        for (path, table), token in sorted(self.tokens.items(), key=lambda item: item[1]):
            segments = tuple(('r', segment) for segment in re.findall(r'/\d+', path))
            info[token] = (('t', table), segments)
            for obj in (('t', table), *segments):
                if obj not in group:
                    objects.append(obj)
                    group[obj] = ('t', self.relations[token]) if obj[0] == 't' else ('r', self.ctes[obj[1]])
        templates: list[_Template] = []
        texts_of: dict[tuple[str, Any], list[int]] = defaultdict(list)
        for text in dict.fromkeys(texts):
            tokens = set(_TOKEN.findall(text))
            if not tokens:
                continue
            for obj in {o for token in tokens for o in (info[token][0], *info[token][1])}:
                texts_of[obj].append(len(templates))
            templates.append(self._template(text))

        def marker(
            colors: Mapping[tuple[str, Any], int], focus: tuple[str, Any] | None
        ) -> Callable[[str], str]:
            def mark(token: str) -> str:
                table, segments = info[token]
                return ''.join(f'{o[0]}{colors[o]}{"s" if o == focus else ""}' for o in (table, *segments))

            return mark

        def refine(colors: dict[tuple[str, Any], int]) -> dict[tuple[str, Any], int]:
            """Split readings of the same colour by what is said of each, until nothing splits."""
            while True:
                sizes = Counter(colors.values())
                said = {
                    o: (
                        colors[o],
                        tuple(sorted(_rendered(templates[i], marker(colors, o)) for i in texts_of[o]))
                        if sizes[colors[o]] > 1
                        else (),
                    )
                    for o in objects
                }
                order = {value: rank for rank, value in enumerate(sorted(set(said.values())))}
                refined = {o: order[said[o]] for o in objects}
                if len(order) == len(sizes):
                    return refined
                colors = refined

        best: list[tuple[tuple[str, ...], dict[str, str]]] = []
        leaves = 0

        def search(colors: dict[tuple[str, Any], int]) -> None:
            nonlocal leaves
            colors = refine(colors)
            cells: dict[int, list[tuple[str, Any]]] = defaultdict(list)
            for obj in objects:
                cells[colors[obj]].append(obj)
            tied = next((cells[c] for c in sorted(cells) if len(cells[c]) > 1), None)
            if tied is None:
                leaves += 1
                names = self._numbered(colors, info, group)
                printed = tuple(sorted(_rendered(t, names.__getitem__) for t in templates))
                if not best or printed < best[0][0]:
                    best[:] = [(printed, names)]
                return
            for obj in tied:
                if leaves >= _MAX_LEAVES and best:
                    return
                # One of the tied readings is taken to come first, and the rest are told apart
                # by what is said of them with it.
                search({o: 2 * c + (1 if c == colors[obj] and o != obj else 0) for o, c in colors.items()})

        # At first, readings are told apart only by their relations, and references not at all.
        kinds = {o: f't|{group[o][1]}' if o[0] == 't' else 'r' for o in objects}
        order = sorted(set(kinds.values()))
        search({o: order.index(kind) for o, kind in kinds.items()})
        for token, name in best[0][1].items():
            self.readings[token] = name
            self.names[token] = _sql_name(name, self.dialect)

    def _numbered(
        self,
        colors: Mapping[tuple[str, Any], int],
        info: Mapping[str, tuple[tuple[str, int], tuple[tuple[str, str], ...]]],
        group: Mapping[tuple[str, Any], tuple[str, Any]],
    ) -> dict[str, str]:
        """The name of each token where each relation's readings, and each CTE's references, are
        numbered in the order of their colours."""
        members: dict[tuple[str, Any], list[tuple[str, Any]]] = defaultdict(list)
        for obj, owner in group.items():
            members[owner].append(obj)
        number = {
            obj: str(rank + 1)
            for objs in members.values()
            for rank, obj in enumerate(sorted(objs, key=colors.__getitem__))
        }
        return {
            token: reading_key(
                self.relations[token], number[table] + ''.join(f'/{number[s]}' for s in segments)
            )
            for token, (table, segments) in info.items()
        }

    def _template(self, text: str) -> _Template:
        label, sep, rest = text.partition(': ')
        if not sep:
            label, rest = '', text
        terms = self.term_lists.get(text)
        if terms is None and not _UNORDERED.search(rest):
            # Nothing in it is in no order: it is its template as it is, without parsing it.
            return _raw_template(text)
        try:
            if terms is not None:
                body: _Template = ('c', 'TERMS', tuple(self._parsed(t) for t in terms))
            else:
                body = self._parsed(rest)
        except PARSE_ERRORS:
            return _raw_template(text)
        # A join's label can name the reading it joins.
        return _sealed(('s', (_raw_template(label + sep)[1], body)))

    def _parsed(self, text: str) -> _Template:
        return _template(sqlglot.parse_one(text, read=self.dialect))

    def unread(self, text: str) -> str:
        """``text``, as printed before its readings are named, with each reading printed as its
        relation, as a relation read once is."""
        if '__kreading' not in text:
            return text
        return _TOKEN.sub(lambda m: self._printed(self.relations.get(m.group(), m.group())), text)

    def _printed(self, key: str) -> str:
        return _sql_name(reading_key(key), self.dialect)

    def rename(self, text: str) -> str:
        """``text`` with each token in it named, and the branches of a set operation, and the terms
        of a GROUP BY or another clause whose terms are in no order, in order by their names."""
        if '__kreading' not in text:
            return text
        terms = self.term_lists.get(text)
        if terms is not None:
            label = text.partition(': ')[0]
            return f'{label}: ' + ', '.join(sorted(self.rename(term) for term in terms))
        return _sorted_branches(_TOKEN.sub(lambda m: self.names[m.group(0)], text))

    def reading_of(self, token: str) -> str:
        """The name of the reading ``token`` stands for, as the statement's nullable relations, the
        relations it reads before a window or LIMIT, and its stars are keyed by: ``token`` itself
        when it is no token."""
        return self.readings.get(token, token)

    def node(self, node: LineageNode, path: str = '') -> str:
        """The canonical expression of ``node``, read through the CTE references ``path`` names."""
        key = (id(node), path)
        cached = self.memo.get(key)
        if cached is not None and cached[0] is node:
            return cached[1]
        self.memo[key] = (node, '...')  # guards against cycles while this node is expanded
        text = self._expand(node, path)
        if len(text) > MAX_CANONICAL:
            # A formula that reads a column more than once doubles at each step it is inlined
            # through: past a size it is named by its digest, which two equal formulas share, so
            # the text of every step after it stays bounded.
            text = f"{DIGEST}('{hashlib.sha256(text.encode()).hexdigest()[:32]}')"
        self.memo[key] = (node, text)
        return text

    def _expand(self, node: LineageNode, path: str = '') -> str:
        expression = node.expression
        if isinstance(expression, exp.Table):
            return self.column(expression, _plain(node.name.rsplit('.', 1)[-1]), path)
        if isinstance(node.source, exp.SetOperation) and node.downstream:
            branches = [self.node(child, path) for child in node.downstream]
            if not isinstance(node.source, exp.Except):
                branches.sort()
            return f'{node.name}({", ".join(branches)})'
        if isinstance(expression, exp.Alias):
            expression = expression.this
        if isinstance(expression, exp.Star):
            # A star that could not be expanded, over several relations: each could supply the column
            # asked for, as in the column's sources. One that replaces or renames columns may not pass
            # the column on as it is, so its formula keeps the relation's star.
            asked = (
                '*' if _renames(node.source) else sql_part(_plain(node.name.rsplit('.', 1)[-1]), self.dialect)
            )
            return ', '.join(
                f'{self.relation(child.expression, path)}.{asked}'
                if isinstance(child.expression, exp.Table) and child.name == '*'
                else self.node(child, path)
                for child in node.downstream
            )
        children = {_plain(child.name): child for child in node.downstream}
        star_tables = [
            c for c in node.downstream if isinstance(c.expression, exp.Table) and c.name.endswith('*')
        ]

        def replace(item: exp.Expr) -> exp.Expr:
            if not isinstance(item, exp.Column):
                return item
            name = f'{item.table}.{item.name}' if item.table else item.name
            scope = self.scopes.get(id(node.source))
            child = children.get(_plain(name)) or self._set_operation(scope, item)
            if child is not None:
                return _inline(self.node(child, path + self.through(scope, item)))
            if len(star_tables) == 1 and isinstance(star_tables[0].expression, exp.Table):
                return exp.Var(this=self.column(star_tables[0].expression, item.name.lower(), path))
            return item

        # The lineage node's expression belongs to the analysed statement, so rather than copying
        # it (the commonest cost of a build), each column is swapped for its replacement, the SQL
        # is printed, and the columns are put back.
        if isinstance(expression, exp.Column):
            return replace(expression).sql(dialect=self.dialect)
        swapped: list[tuple[exp.Expr, exp.Expr]] = []
        try:
            for found in list(expression.find_all(exp.Column)):
                new = replace(found)
                if new is not found:
                    found.replace(new)
                    swapped.append((new, found))
            return expression.sql(dialect=self.dialect, copy=False)
        finally:
            for new, old in reversed(swapped):
                new.replace(old)

    def _set_operation(self, scope: Scope | None, column: exp.Column) -> LineageNode | None:
        """The lineage of ``column`` of ``scope`` where it reads a set operation. sqlglot's lineage
        gives such a column the columns of the operation's branches, by position, rather than a
        node of its own, so it is traced as a condition's column is: ``UNION(...)`` of its
        branches, each through the reading it is read in."""
        selected = scope.selected_sources.get(column.table) if scope is not None and column.table else None
        source = selected[1] if selected is not None else None
        if self.schema is None or not isinstance(source, Scope):
            return None
        return self.trace(column.name, source, self.schema)

    def trace(self, name: str, source: Scope, schema: MappingSchema) -> LineageNode | None:
        """The lineage of the column ``name`` of ``source``, a CTE, subquery or set operation, or
        None where it cannot be traced. sqlglot's lineage takes a set operation's columns by
        position; those of one that matches its branches' columns by name (DuckDB's ``UNION BY
        NAME``, ``CORRESPONDING``) are taken by name, and a column some branch lacks, which that
        branch fills with NULL or leaves out, has no formula."""
        query = source.expression
        try:
            if not (isinstance(query, exp.SetOperation) and query.args.get('by_name')):
                return self.tracer.trace(name, source, schema)
            key = (id(source), name.lower())
            if key not in self.by_name:
                branches = []
                for branch in source.set_operation_scopes:
                    names = {s.alias_or_name.lower() for s in getattr(branch.expression, 'selects', [])}
                    found = (
                        self.trace(name, branch, schema)
                        if isinstance(branch.expression, exp.SetOperation) or name.lower() in names
                        else None
                    )
                    if found is None:
                        break
                    branches.append(found)
                else:
                    self.by_name[key] = LineageNode(
                        name=type(query).__name__.upper(), source=query, expression=query, downstream=branches
                    )
                self.by_name.setdefault(key, None)
            return self.by_name[key]
        except (SqlglotError, ValueError, KeyError, IndexError, AttributeError):
            return None

    def conditions(
        self, root: Scope, schema: MappingSchema, scopes: _Scopes, made: Mapping[int, Sequence[exp.Expr]]
    ) -> list[str]:
        """The statement's joins, filters, grouping, DISTINCT, LIMIT and OFFSET, and the ORDER BY
        a LIMIT or DISTINCT ON picks rows by, each labelled with where it applies (see
        :func:`in_context`)."""
        found: set[str] = set()
        folded = {id(s) for s in scopes.folded.values()}
        self.sources = _Sources(root)
        self.scopes = {id(inner.expression): inner for inner in root.traverse()}
        for scope in root.traverse():
            query = scope.expression
            if not isinstance(query, exp.Query):
                continue
            side, before = scopes.sides.get(id(scope)), scopes.before.get(id(scope), [])
            commuting = _inner_joins(query)
            holds = _ons_hold(scope)
            inner_on: list[str] = []  # what the ONs of those joins say
            subqueries = {id(inner.expression): inner for inner in scope.subquery_scopes}

            for clause in _row_clauses(query, scope, made, folded):
                if clause.label is None:
                    continue
                origin = id(clause.join) if clause.join is not None else clause.label
                terms = [self._term(term, scope, schema, clause.union) for term in clause.terms]
                inner = scopes.folded.get(id(clause.join)) if clause.join is not None else None
                if inner is not None:
                    where = self.expression(inner.expression.args['where'].this, inner, schema)
                    terms = [
                        ' AND '.join(
                            f'({t})' if re.search(r'\bOR\b', t, re.I) else t for t in (*terms, where)
                        )
                    ]
                if inner is None:
                    terms = [t for term in terms for t in self.star_lists.get(term, [term])]
                text = ', '.join(terms if clause.ordered else sorted(terms))
                steps = _steps_after(query, clause.label.split(' JOIN ')[-1])
                condition = in_context(f'{clause.label}: {text}', side, steps + before)
                if not clause.ordered and len(terms) > 1 and '__kreading' in text:
                    self.term_lists[condition] = terms
                if clause.join is not None and id(clause.join) in commuting:
                    # An inner join's ON filters the rows of every relation the inner joins bring
                    # together, whichever join it is written on; ON TRUE filters none of them.
                    inner_on.append(text)
                    if text.upper() == 'TRUE':
                        continue
                self._add(found, condition, query, origin)
                read = [
                    (subqueries[id(node)], isinstance(node.parent, exp.Exists))
                    for term in clause.terms
                    if subqueries and isinstance(term, exp.Expr)
                    for node in term.find_all(exp.Query)
                    if id(node) in subqueries
                ]
                if read:
                    self._subqueries.setdefault((id(query), condition), []).extend(read)
                if clause.join is not None and id(clause.join) not in commuting:
                    # A join whose ON names no relation or reading it joins, as ``ON TRUE`` does
                    # not, names them in its label too: which they are is which rows it joins.
                    joined = _joined(scope, clause.join)
                    readings = self._readings_in(joined[1], self.segment(joined[0])) if joined else []
                    if not any(_names(text, r) for r in readings):
                        for reading in readings:
                            label = clause.label.replace('JOIN ON', f'JOIN {reading} ON')
                            self._add(
                                found, in_context(f'{label}: {text}', side, steps + before), query, origin
                            )
                filtered = {
                    r
                    for c in _filtered_columns(clause)
                    if c.table in scope.selected_sources
                    for r in self.column_readings(c, scope, schema)
                }
                held = self.condition_scopes.setdefault(condition, {})
                # A filter folded into the join that reads its query is that query's own as well,
                # and in the query that joins it, it filters the rows read through that join.
                if inner is not None and clause.join is not None:
                    through_join = self.reference(scope, _nullable_alias(query, clause.join))
                    filtered |= {
                        r
                        for c in inner.expression.args['where'].find_all(exp.Column)
                        for r in self.column_readings(c, inner, schema, through_join)
                    }
                    held.setdefault(id(inner.expression), []).append(_Where(None, frozenset(), None))
                only, shapes = (
                    holds.get(id(clause.join), (None, None)) if clause.join is not None else (None, None)
                )
                held.setdefault(id(query), []).append(_Where(only, frozenset(filtered), shapes))
            # The relations an inner join brings together are a set, whichever side each is
            # written on: one that none of their ONs names is listed as joined. Across a comma,
            # each side is named by the relation it starts from written as LEFT JOINs.
            joined_together = [
                query.args.get('from_'),
                *(j for j in query.args.get('joins') or [] if id(j) in commuting),
            ]
            groups = _join_groups(query)
            kept = (
                {id(start): _first_relation(start, joins) for start, joins in groups}
                if len(groups) > 1
                else {}
            )
            members = []
            for part in joined_together:
                if part is not None and not isinstance(
                    part.this, (exp.Unnest, exp.Lateral, exp.TableFromRows)
                ):
                    joined = scope.selected_sources.get(kept.get(id(part), part.this.alias_or_name))
                    if joined and (readings := self._readings_in(joined[1], self.segment(joined[0]))):
                        members.append(readings)
            if len(members) > 1:
                said = ' '.join(inner_on)
                steps = _steps_after(query, 'JOIN ON')
                for readings in members:
                    if not any(_names(said, r) for r in readings):
                        for reading in readings:
                            self._add(
                                found,
                                in_context(f'JOIN {reading} ON: TRUE', side, steps + before),
                                query,
                                'JOIN ON',
                            )
        self._wheres = {}
        for text, queries in self.condition_scopes.items():
            for query_id, wheres in queries.items():
                self._wheres.setdefault(query_id, []).extend((text, w) for w in wheres)
        return sorted(found)

    def _add(self, found: set[str], text: str, query: exp.Expr, clause: int | str) -> None:
        """Add the condition ``text`` to ``found``, as given by ``clause`` of ``query`` (see
        ``origins``)."""
        found.add(text)
        self.origins.setdefault(text, set()).add((id(query), clause))

    def _readings_in(self, source: exp.Table | Scope, path: str) -> list[str]:
        """The relations ``source``, read through the CTE references ``path`` names, reads, each
        named as :meth:`relation` names it: a reading of a relation the statement reads more than
        once, and otherwise the relation. The rows of a table function are a condition of their
        own (``ROWS FROM``)."""
        if isinstance(source, exp.Table):
            named = isinstance(source.this, exp.Identifier) or id(source) in self.repeated
            return [self.relation(source, path)] if named else []
        found: list[str] = []
        for branch in source.set_operation_scopes if isinstance(source.expression, exp.SetOperation) else []:
            found += self._readings_in(branch, path)
        for node, inner in source.selected_sources.values():
            found += self._readings_in(inner, path + (self.segment(node) if isinstance(inner, Scope) else ''))
        return found

    def _term(
        self,
        term: exp.Expr | _Printed | str,
        scope: Scope,
        schema: MappingSchema,
        union: exp.SetOperation | None,
    ) -> str:
        if isinstance(term, str):
            return term
        if isinstance(term, _Printed):
            text = term.expression.sql(dialect=self.dialect)
            return _unbracket(text) if term.unbracket else text
        if isinstance(term, (exp.Unnest, exp.Lateral, exp.TableFromRows)):
            return self.made_rows(term, scope, schema)
        if union is not None:
            return self._union_term(union, term, schema)
        return self.expression(term, scope, schema)

    def _union_term(self, query: exp.SetOperation, term: exp.Expr, schema: MappingSchema) -> str:
        """An ORDER BY term of a set operation, with each item it names as the items of every branch
        at its place, in the form of a set operation's column."""
        items = _branch_items(query, term)
        if not items:
            return term.sql(dialect=self.dialect)

        def union(found: list[exp.Expr]) -> exp.Expr:
            texts = []
            for item in found:
                branch = self.scopes.get(id(item.find_ancestor(exp.Select)))
                texts.append(
                    self.expression(item, branch, schema) if branch else item.sql(dialect=self.dialect)
                )
            return exp.Var(this=f'UNION({", ".join(sorted(texts))})')

        key = term.this if isinstance(term, exp.Ordered) else term
        if isinstance(key, exp.Literal):
            replaced: exp.Expr = union(next(iter(items.values())))
        else:

            def replace(node: exp.Expr) -> exp.Expr:
                if isinstance(node, exp.Column) and not node.table and node.name.lower() in items:
                    return union(items[node.name.lower()])
                return node

            replaced = key.transform(replace)
        if isinstance(term, exp.Ordered):
            ordered = exp.Ordered(
                this=replaced, desc=term.args.get('desc'), nulls_first=term.args.get('nulls_first')
            )
            return ordered.sql(dialect=self.dialect)
        return replaced.sql(dialect=self.dialect)

    def made_rows(self, made: exp.Expr, scope: Scope, schema: MappingSchema) -> str:
        """An UNNEST, LATERAL or Snowflake TABLE(...) source in canonical form: without its alias,
        which is what it is called, not what it holds, and with each column named by its relation,
        as :meth:`expression` names them. A LATERAL is written as what it reads."""
        prefix = ''
        if isinstance(made, exp.Lateral):
            prefix = (
                'LATERAL VIEW OUTER '
                if made.args.get('outer')
                else 'LATERAL VIEW '
                if made.args.get('view')
                else 'LATERAL '
            )
            return prefix + self.expression(made.this, scope, schema)
        alias = made.args.get('alias')
        made.set('alias', None)
        try:
            return self.expression(made, scope, schema)
        finally:
            made.set('alias', alias)

    def expression(self, part: exp.Expr, scope: Scope, schema: MappingSchema) -> str:
        """``part``, an expression of the qualified query that ``scope`` belongs to, in canonical
        form; ``part`` itself is left as it was."""
        if _is_star(part):
            # A star it could not expand, as in DISTINCT *: every column of the relations it reads.
            # Through a CTE or subquery, those its own stars pass on.
            tables: dict[str, list[str]] = {}
            for name, (node, source) in scope.selected_sources.items():
                if isinstance(part, exp.Column) and name != part.table:
                    continue
                if isinstance(source, exp.Table):
                    tables.setdefault(self.relation(source), [])
                elif isinstance(source, Scope):
                    _star_reads(source, self.relation, tables, self.segment, self.segment(node))
            items = [f'{table}.*' for table in sorted(tables)]
            text = ', '.join(items) or '*'
            if len(items) > 1:
                self.star_lists[text] = items
            return text
        # A bare name in a query that reads one relation is that relation's: qualify leaves it
        # bare when the relation's columns are unknown, and then the filters of a union's
        # branches, each over its own relation, would read the same.
        only = list(scope.selected_sources.values())
        single = only[0][1] if len(only) == 1 else None

        def replace(item: exp.Expr) -> exp.Expr:
            if not isinstance(item, exp.Column):
                return item
            resolver = self.sources or _Sources(scope)
            source = resolver.of(item, scope) if item.table else single
            if isinstance(source, exp.Table):
                return exp.Var(this=self.column(source, item.name.lower()))
            if isinstance(source, Scope):
                traced = self.trace(item.name, source, schema)
                if traced is None:
                    return item
                found = resolver.found(item, scope)
                return _inline(self.node(traced, self.through(found[0], item) if found is not None else ''))
            return item

        # In place, not on a copy: a column's own node says which scope it is in.
        if isinstance(part, exp.Column):
            return replace(part).sql(dialect=self.dialect)
        swapped: list[tuple[exp.Expr, exp.Expr]] = []
        # A table a subquery in it reads is named, and its columns are, by the relation, so its
        # alias, which is what it is called and not what it is, is left out.
        # A reading of a relation the statement reads more than once is named as its columns are.
        aliased = [(t, t.args['alias']) for t in part.find_all(exp.Table) if t.args.get('alias')]
        try:
            for column in list(part.find_all(exp.Column)):
                new = replace(column)
                if new is not column:
                    column.replace(new)
                    swapped.append((new, column))
            for table, _ in aliased:
                table.set('alias', None)
            for table in list(part.find_all(exp.Table)):
                if id(table) in self.repeated or '#' in table.name:
                    named = exp.Var(this=self.relation(table))
                    table.replace(named)
                    swapped.append((named, table))
            return part.sql(dialect=self.dialect, copy=False)
        finally:
            for table, alias in aliased:
                table.set('alias', alias)
            for new, old in reversed(swapped):
                new.replace(old)


class _Tracer:
    """Lineage of the columns a statement's conditions and references read, with each step shared
    between them: a chain of CTEs is otherwise walked again for every column that reaches it."""

    def __init__(self, dialect: DialectType) -> None:
        self.dialect = dialect
        self.cache: dict[tuple[Any, ...], LineageNode] = {}
        self.meta: dict[int, Any] = {}

    def trace(self, name: str, scope: Scope, schema: MappingSchema) -> LineageNode:
        # trim_selects only tidies node labels, at the cost of copying the query for every node.
        return to_node(
            name,
            scope=scope,
            dialect=self.dialect,
            schema=schema,
            trim_selects=False,
            _cache=self.cache,
            _scope_meta=self.meta,
        )


def _references(
    root: Scope,
    sources: _Sources,
    tracer: _Tracer,
    dialect: DialectType,
    schema: MappingSchema,
    default_catalog: str | None,
    default_db: str | None,
    made: Mapping[int, Sequence[exp.Expr]],
) -> list[tuple[str, str]]:
    """Physical columns that decide which rows a query returns (see :func:`_row_clauses`)."""
    found: list[tuple[str, str]] = []

    def add(relation: str, column: str) -> None:
        item = (relation, column.lower())
        if item not in found:
            found.append(item)

    for scope in root.traverse():
        if not isinstance(scope.expression, exp.Query):
            continue
        columns = [
            c
            for clause in _row_clauses(scope.expression, scope, made)
            for part in clause.parts
            for c in part.find_all(exp.Column)
        ]
        for column in columns:
            source = sources.of(column, scope)
            fields = _fields_read(column)
            if isinstance(source, exp.Table):
                if source.name:  # a table function's rows are of no relation
                    add(table_key(source, default_catalog, default_db), '.'.join((column.name, *fields)))
            elif isinstance(source, Scope):
                try:
                    traced = tracer.trace(column.name, source, schema)
                except (SqlglotError, ValueError, KeyError, IndexError, AttributeError):
                    continue
                for leaf, _, asked_for, path in _leaves(traced):
                    leaf_source = _leaf_source(
                        leaf, asked_for, 'direct', default_catalog, default_db, path + fields
                    )
                    if leaf_source:
                        add(leaf_source.relation, leaf_source.column)
    return found


def _columns_read(
    root: Scope, sources: _Sources, default_catalog: str | None, default_db: str | None
) -> list[tuple[str, str]]:
    """Every physical column a query of the statement names from its relation, with the fields it
    reads of it; not those a star selects, which are whatever the relation has."""
    found: set[tuple[str, str]] = set()
    for scope in root.traverse():
        for column in scope.columns:
            if not column.meta.get(_WRITTEN):
                continue
            source = sources.of(column, scope)
            if isinstance(source, exp.Table) and source.name:  # a table function's rows are of no relation
                key = table_key(source, default_catalog, default_db)
                found.add((key, '.'.join((column.name, *_fields_read(column))).lower()))
    return sorted(found)


def _spared(
    root: Scope,
    spared: list[tuple[exp.Select, str | None, list[str]]],
    tracer: _Tracer,
    schema: MappingSchema,
    default_catalog: str | None,
    default_db: str | None,
) -> set[tuple[str, str]]:
    """The physical columns that the stars of ``spared`` (each with its SELECT, the source it
    qualifies or None, and the names it leaves out, renames or replaces) name: of each source that
    has or may have the name."""
    scopes = {id(s.expression): s for s in root.traverse()}
    found: set[tuple[str, str]] = set()
    for select, qualifier, names in spared:
        scope = scopes.get(id(select))
        if scope is None:
            continue
        sources = (
            [scope.sources.get(qualifier) or scope.sources.get(qualifier.lower())]
            if qualifier
            else [source for _, source in scope.selected_sources.values()]
        )
        for source, name in ((s, n) for s in sources for n in names):
            if isinstance(source, exp.Table) and source.name:
                try:
                    listed = {c.lower() for c in schema.column_names(source)}
                except (SqlglotError, ValueError, KeyError):
                    listed = set()
                if not listed or name.lower() in listed:
                    found.add((table_key(source, default_catalog, default_db), name.lower()))
            elif isinstance(source, Scope):
                try:
                    traced = tracer.trace(name, source, schema)
                except (SqlglotError, ValueError, KeyError, IndexError, AttributeError):
                    continue
                for leaf, _, asked_for, path in _leaves(traced):
                    leaf_source = _leaf_source(leaf, asked_for, 'direct', default_catalog, default_db, path)
                    if leaf_source:
                        found.add((leaf_source.relation, leaf_source.column.lower()))
    return found


# Filters in one form, so that two written differently compare equal

_DATE_LITERAL = re.compile(r'(\d{4}-\d{2}-\d{2})(?:[ T]00:00(?::00(?:\.0+)?)?)?')


def split_conjuncts(tree: exp.Expr, *, between: bool = False) -> list[exp.Expr]:
    """The conjuncts of a condition; with ``between``, ``x BETWEEN a AND b`` as the two new
    conjuncts ``x >= a`` and ``x <= b``."""
    parts: list[exp.Expr] = []
    stack = [tree]
    while stack:
        node = stack.pop()
        while isinstance(node, exp.Paren):
            node = node.this
        if isinstance(node, exp.And):
            stack += [node.expression, node.this]
        elif between and isinstance(node, exp.Between) and not node.args.get('symmetric'):
            parts += [
                exp.GTE(this=node.this.copy(), expression=node.args['low'].copy()),
                exp.LTE(this=node.this.copy(), expression=node.args['high'].copy()),
            ]
        else:
            parts.append(node)
    return parts


_FLIPPED: dict[type[exp.Expr], type[exp.Expr]] = {
    exp.GT: exp.LT,
    exp.LT: exp.GT,
    exp.GTE: exp.LTE,
    exp.LTE: exp.GTE,
    exp.EQ: exp.EQ,
    exp.NEQ: exp.NEQ,
}
_NEGATED: dict[type[exp.Expr], type[exp.Expr]] = {
    exp.EQ: exp.NEQ,
    exp.NEQ: exp.EQ,
    exp.GT: exp.LTE,
    exp.LTE: exp.GT,
    exp.LT: exp.GTE,
    exp.GTE: exp.LT,
}


def _listed(node: exp.Expr) -> exp.Expr:
    """A list or pattern written another way, as ``IN`` or ``=``: ``IN UNNEST(['a'])``, ``IN (VALUES
    ('a'))`` and ``= ANY(['a'])`` as ``IN ('a')``, ``<> ALL(['a'])`` as ``NOT IN ('a')``, and
    ``LIKE 'a'`` with no wildcard as ``= 'a'``."""
    if isinstance(node, exp.In):
        unnest = node.args.get('unnest')
        found: list[exp.Expr] | None = None
        if isinstance(unnest, exp.Unnest) and len(unnest.expressions) == 1:
            array = unnest.expressions[0]
            found = list(array.expressions) if isinstance(array, exp.Array) else None
        elif len(node.expressions) == 1 and isinstance(node.expressions[0], exp.Values):
            rows = node.expressions[0].expressions
            if all(isinstance(r, exp.Tuple) and len(r.expressions) == 1 for r in rows):
                found = [r.expressions[0] for r in rows]
        if found and all(isinstance(f, exp.Literal) for f in found):
            return exp.In(this=node.this, expressions=[f.copy() for f in found])
    if isinstance(node, (exp.EQ, exp.NEQ)):
        quantified = node.expression
        listed = None
        if isinstance(node, exp.EQ) and isinstance(quantified, exp.Any):
            listed = quantified.this
        elif isinstance(node, exp.NEQ) and isinstance(quantified, (exp.All, exp.Anonymous)):
            named = quantified.name.upper() if isinstance(quantified, exp.Anonymous) else 'ALL'
            listed = (
                quantified.expressions[0] if named == 'ALL' and quantified.expressions else quantified.this
            )
        while isinstance(listed, exp.Paren):
            listed = listed.this
        if isinstance(listed, exp.Array) and all(isinstance(e, exp.Literal) for e in listed.expressions):
            found_in = exp.In(this=node.this, expressions=[e.copy() for e in listed.expressions])
            return found_in if isinstance(node, exp.EQ) else exp.Not(this=found_in)
    escape = None
    if isinstance(node, exp.Escape) and isinstance(node.expression, exp.Literal):
        escape = node.expression.name
        node = node.this
    if (
        type(node) is exp.Like
        and isinstance(node.expression, exp.Literal)
        and node.expression.is_string
        and not any(c in node.expression.name for c in ['%', '_', '\\', *([escape] if escape else [])])
    ):
        compare = exp.NEQ if node.args.get('negate') else exp.EQ
        return compare(this=node.this, expression=node.expression.copy())
    return node


def _constant(node: exp.Expr) -> bool:
    """Whether a value is written out: a literal, a typed literal or a date built from literals."""
    if isinstance(node, exp.Cast):
        node = node.this
    if isinstance(node, exp.DateFromParts):
        return all(isinstance(node.args.get(k), exp.Literal) for k in ('year', 'month', 'day'))
    return isinstance(node, exp.Literal)


def normal_condition(
    tree: exp.Expr,
    dialect: DialectType,
    dated: Collection[str] = (),
    timed: Collection[str] = (),
    untimed: Collection[str] = (),
) -> exp.Expr:
    """One form for a conjunct, however it is written, so that equal filters compare equal:
    operands of ``=`` and ``<>`` in order, a literal on the right of a comparison, a one-item ``IN``
    as ``=``, a list or a pattern without wildcards written another way as ``IN`` or ``=``, and
    ``NOT`` folded into the comparison it negates. ``dated`` and ``timed`` hold the operands (by
    their SQL) whose type is a date or a timestamp, and ``untimed`` those of another known type.
    Compared with an operand not in ``untimed``, a typed date or time literal (``DATE '...'``,
    ``CAST('...' AS TIMESTAMP)``, ``MAKE_DATE(2020, 1, 1)``) is the plain string, a midnight one
    its day; against a date or timestamp, a midnight timestamp string is its day too; and on a date
    ``x > d`` is ``x >= d + 1`` and ``x < d`` is ``x <= d - 1``. ``tree`` is changed in place."""
    while isinstance(tree, exp.Paren):
        tree = tree.this

    def day(text: str) -> str:
        match = _DATE_LITERAL.fullmatch(text)
        return match.group(1) if match else text

    def value(node: exp.Expr, operand: str) -> exp.Expr:
        temporal = operand not in untimed
        if (
            temporal
            and isinstance(node, exp.Cast)
            and isinstance(node.this, exp.Literal)
            and node.this.is_string
            and node.to.is_type(*exp.DataType.TEMPORAL_TYPES)
        ):
            return exp.Literal.string(day(node.this.name))
        if temporal and isinstance(node, exp.DateFromParts) and _constant(node):
            parts = [int(node.args[k].name) for k in ('year', 'month', 'day')]
            try:
                return exp.Literal.string(str(datetime.date(*parts)))
            except ValueError:
                return node
        if isinstance(node, exp.Literal) and node.is_string and (operand in dated or operand in timed):
            return exp.Literal.string(day(node.name))
        return node

    tree = tree.transform(_listed, copy=False)
    listed = tree.this if isinstance(tree, exp.Not) else tree
    while isinstance(listed, exp.Paren):
        listed = listed.this
    if isinstance(listed, exp.In) and not listed.args.get('query'):
        operand = listed.this.sql(dialect=dialect)
        # A list is a set: its order and repeats change nothing.
        values = {(v := value(e, operand)).sql(dialect=dialect): v for e in listed.expressions}
        listed.set('expressions', [values[k] for k in sorted(values)])
    if isinstance(tree, exp.Not):
        inner = tree.this
        while isinstance(inner, exp.Paren):
            inner = inner.this
        if type(inner) in _NEGATED:
            tree = _NEGATED[type(inner)](this=inner.this, expression=inner.expression)
        elif isinstance(inner, exp.In) and len(inner.expressions) == 1 and not inner.args.get('query'):
            tree = exp.NEQ(this=inner.this, expression=inner.expressions[0])
    if isinstance(tree, exp.In) and len(tree.expressions) == 1 and not tree.args.get('query'):
        tree = exp.EQ(this=tree.this, expression=tree.expressions[0])
    if type(tree) in _FLIPPED:
        left, right = tree.this, tree.expression
        if _constant(left) and not _constant(right):
            tree = _FLIPPED[type(tree)](this=right, expression=left)
        operand = tree.this.sql(dialect=dialect)
        tree.set('expression', value(tree.expression, operand))
        if isinstance(tree, (exp.EQ, exp.NEQ)) and (
            tree.this.sql(dialect=dialect) > tree.expression.sql(dialect=dialect)
        ):
            tree = type(tree)(this=tree.expression, expression=tree.this)
        if (
            isinstance(tree, (exp.GT, exp.LT))
            and operand in dated
            and isinstance(tree.expression, exp.Literal)
        ):
            try:
                first = datetime.date.fromisoformat(tree.expression.name)
            except ValueError:
                return tree
            if isinstance(tree, exp.GT):
                return exp.GTE(
                    this=tree.this, expression=exp.Literal.string(str(first + datetime.timedelta(1)))
                )
            return exp.LTE(this=tree.this, expression=exp.Literal.string(str(first - datetime.timedelta(1))))
    return tree


def condition_key(condition: str, dialect: DialectType) -> str:
    """A condition from the graph (``WHERE: ...``), its conjuncts each in one form and sorted, so
    that two conditions that filter alike compare equal however they are written."""
    label, sep, text = condition.partition(': ')
    if not sep:
        return condition
    try:
        tree = sqlglot.parse_one(text, dialect=dialect)
    except PARSE_ERRORS:
        return condition
    parts = sorted(
        normal_condition(p, dialect).sql(dialect=dialect) for p in split_conjuncts(tree, between=True)
    )
    return f'{label}: {" AND ".join(parts)}'

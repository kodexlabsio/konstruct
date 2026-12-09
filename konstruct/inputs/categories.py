"""The category values of low-cardinality text columns, profiled from the warehouse.

A column of labels (an invoice's status, a customer's tier) is read best by the labels it holds,
spelt as the warehouse spells them. A build that is told which columns (``[categories] columns``)
and already reads a DuckDB or Postgres warehouse asks it for the distinct values of each such column
and how often each occurs, and of no other. The questions are bounded in rows and in time, run
through the engines of ``konstruct verify`` (a DuckDB file attached read-only in a locked sandbox, a
Postgres transaction that only reads), and put to base tables alone: a view or a materialised view
is computed on every read, and a foreign table reads from outside the database. A listed column that
is sensitive is still not read, because the values are copied into the graph."""

from __future__ import annotations

import fnmatch
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from konstruct.inputs.warehouse import DuckDBConnector, PostgresConnector, RelationMeta

TEXT = re.compile(r'^(?:var)?char|^character|^text$|^string$|^bpchar|^citext$', re.IGNORECASE)
"""The types of the columns that hold labels."""

LONGEST_VALUE = 80
"""Characters kept of a value; a longer one is cut."""


@dataclass
class CategorySettings:
    columns: tuple[str, ...] = ()
    """The columns to read, as ``relation.column`` patterns (``orders.status``, ``orders.*_type``,
    ``main.customers.segment``), in the shell's style and any case. None are read unless the project
    lists them: the values are copied into the graph, which people share."""
    max_values: int = 20
    """The most distinct values a column may have and still be a category."""
    max_rows: int = 100_000
    """The rows of a table that are read for each column; the counts of a larger table are those
    of its first rows, and say so."""
    seconds: float = 30.0
    """The time the whole build is given for these reads; a statement is stopped when it is spent."""

    @property
    def enabled(self) -> bool:
        return bool(self.columns)


Key = tuple[str, str]
"""A relation's key and a column's name."""


@dataclass
class Profile:
    """What a build learnt from the warehouses, and what it could not."""

    found: dict[Key, dict[str, Any]] = field(default_factory=dict)
    """The categories, by relation key and column name."""
    notes: list[str] = field(default_factory=list)
    """What could not be read, and why: a note for the reader of the graph, not a warning."""
    unprofiled: list[str] = field(default_factory=list)
    """The relations (by key) the time ran out before, or the warehouse could not be reached
    for, so that two builds of the same input differ only by what a limit cut."""


def profile(
    connector: Any,
    relations: list[RelationMeta],
    settings: CategorySettings,
    skip: frozenset[Key] = frozenset(),
    deadline: float | None = None,
) -> Profile:
    """The categories of the text columns of ``relations``, in the order of their keys. ``skip``
    holds the columns already known to be sensitive and ``deadline`` is when the build's time for
    these reads is spent (``time.monotonic()``; ``settings.seconds`` from now when None). Only a
    DuckDB or a Postgres connector is profiled; any other gives nothing."""
    from konstruct.analysis.verify import DuckDBEngine, Engine, PostgresEngine

    if not isinstance(connector, DuckDBConnector | PostgresConnector) or not settings.columns:
        return Profile()
    if deadline is None:
        deadline = time.monotonic() + settings.seconds
    wanted = [
        (meta, columns)
        for meta in sorted(relations, key=lambda m: m.key)
        if (columns := _candidates(meta, skip, settings))
    ]
    result = Profile()
    engine: Engine
    try:
        engine = (
            DuckDBEngine(connector.path)
            if isinstance(connector, DuckDBConnector)
            else PostgresEngine(connector.dsn)
        )
    except Exception as error:  # the file or the server cannot be reached: the build goes on without values
        result.notes.append(f'categories: could not read {_where(connector)}: {_first_line(error)}')
        result.unprofiled = [meta.key for meta, _ in wanted]
        return result
    spent = False
    try:
        for meta, columns in wanted:
            if not spent and deadline - time.monotonic() <= 0:
                spent = True
                result.notes.append(f'categories: stopped at the time limit of {settings.seconds:g} seconds')
            if spent:
                result.unprofiled.append(meta.key)
                continue
            try:
                table = engine.table(f'{meta.parts[0].lower()}.{".".join(meta.parts[1:])}')
            except LookupError:
                continue
            for column in columns:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    spent = True
                    result.notes.append(
                        f'categories: stopped at the time limit of {settings.seconds:g} seconds'
                    )
                    result.unprofiled.append(meta.key)
                    break
                try:
                    rows = _ask(engine, table, column, settings, remaining)
                except Exception as error:  # a permission or a timeout: this column has no categories
                    result.notes.append(f'categories: {meta.name}.{column}: {_first_line(error)}')
                    continue
                found = _categories(rows, settings)
                if found is not None:
                    result.found[(meta.key, column)] = found
    finally:
        engine.close()
    return result


def _first_line(error: Exception) -> str:
    text = str(error).strip()
    return text.splitlines()[0] if text else type(error).__name__


def _where(connector: Any) -> str:
    return str(connector.path) if isinstance(connector, DuckDBConnector) else 'the Postgres database'


def catch_all(patterns: tuple[str, ...]) -> list[str]:
    """The patterns that name every column of every relation (``*``, ``*.*``): only the name check
    then stands between a column and the graph."""
    return [p for p in patterns if re.fullmatch(r'[*.]*\*[*.]*', p)]


def listed(meta: RelationMeta, column: str, patterns: tuple[str, ...]) -> bool:
    """Whether a pattern of ``[categories] columns`` names ``column`` of the relation: by the
    relation's name, its schema and name, or its whole key."""
    names = {meta.name, '.'.join(meta.parts[-2:]), meta.key}
    return any(fnmatch.fnmatchcase(f'{n}.{column}'.lower(), p.lower()) for n in names for p in patterns)


def _candidates(meta: RelationMeta, skip: frozenset[Key], settings: CategorySettings) -> list[str]:
    """The listed text columns of a base table that nothing marks as guarded: not a view, a
    materialised view or a foreign table (which reads from outside the database), not an array or a
    nested field, not tagged, masked or sensitive, and, as a last net, not named like personal data
    or a secret."""
    from konstruct.analysis.sensitivity import looks_sensitive

    if meta.kind != 'table' or meta.attrs.get('materialized_view') or meta.attrs.get('foreign_table'):
        return []
    return [
        c.name
        for c in meta.columns
        if c.data_type
        and TEXT.match(c.data_type)
        and '[' not in c.data_type
        and '.' not in c.name
        and not (c.attrs.get('masking_policy') or c.attrs.get('warehouse_tags'))
        and (meta.key, c.name) not in skip
        and listed(meta, c.name, settings.columns)
        and not looks_sensitive(c.name)
    ]


def _ask(
    engine: Any, table: str, column: str, settings: CategorySettings, seconds: float
) -> list[tuple[Any, ...]]:
    """The most frequent values of ``column`` in the first rows of ``table``, each with its count
    and, on every row, how many rows were read and how many distinct values there are: one more
    value than a category may have is enough to tell it is not one."""
    from konstruct.analysis.verify import DuckDBEngine, PostgresEngine, quote

    sql = (
        f'WITH s AS (SELECT {quote(column)} AS v FROM {table} LIMIT {int(settings.max_rows)}) '
        'SELECT v, count(*) AS n, sum(count(*)) OVER () AS total, count(*) OVER () AS groups '
        f'FROM s GROUP BY v ORDER BY n DESC, v LIMIT {int(settings.max_values) + 1}'
    )
    if isinstance(engine, PostgresEngine):
        engine.con.execute(f'SET statement_timeout = {max(1, int(seconds * 1000))}')
        return engine.read(sql)[1]
    assert isinstance(engine, DuckDBEngine)
    # DuckDB runs in this process, so a statement that outlasts the time left is interrupted.
    timer = threading.Timer(seconds, engine.con.interrupt)
    timer.start()
    try:
        return engine.read(sql)[1]
    finally:
        timer.cancel()


def _categories(rows: list[tuple[Any, ...]], settings: CategorySettings) -> dict[str, Any] | None:
    """The category values the rows of :func:`_ask` show, or None when the column is no category:
    it has more distinct values than allowed, none at all, or hardly repeats any (identifiers,
    names and notes)."""
    if not rows:
        return None
    total, groups = int(rows[0][2]), int(rows[0][3])
    if groups > settings.max_values + 1:
        return None
    values = [(str(v)[:LONGEST_VALUE], int(n)) for v, n, _, _ in rows if v is not None]
    nulls = sum(int(n) for v, n, _, _ in rows if v is None)
    if not values or len(values) > settings.max_values or total - nulls < 2 * len(values):
        return None
    result: dict[str, Any] = {'values': [{'value': v, 'count': n} for v, n in values], 'rows': total}
    if nulls:
        result['nulls'] = nulls
    if total >= settings.max_rows:
        result['sampled'] = True
    return result

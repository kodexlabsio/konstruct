"""What ``konstruct twin --like-warehouse`` reads from a real warehouse, and nothing more.

Only aggregates leave the warehouse: the row count of each source table, the count of rows with a
value in each column, the sum and the sum of squares of each number, and the rows each value of a
category column has. No row is selected, and no minimum or maximum. A column that is sensitive is
not read at all, so not even its category values are copied; the twin draws a placeholder for it.

Without ``epsilon`` the aggregates are exact, so an aggregate over one row is that row, and a
category value held by fewer than ``MIN_GROUP`` rows is not used.

With ``epsilon`` each aggregate is released with Laplace noise, under differential privacy where a
neighbouring table has one row more or fewer, and the budget is spent equally on all of them (basic
composition). The noise is drawn from the operating system's randomness and is never recorded, so
it cannot be taken out again. A count changes by at most one when a row does. A number is clipped to
``[-C, C]`` in the query itself, ``C`` being the largest value a two-sided range test declares or
``clips`` gives, so its sum changes by at most ``C`` and its sum of squares by at most ``C`` squared;
a number with no such bound is not read. A category is released for the values the project's source
files declare only (never a compiled manifest), a domain that does not depend on the data, with a
noisy count for each, kept when it is above ``CATEGORY_NOISES`` noise scales, so which values the
warehouse holds is not revealed. Each run spends its ``epsilon`` again."""

from __future__ import annotations

import math
import secrets
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from konstruct import _core
from konstruct.analysis.query import QueryError
from konstruct.analysis.twin_plan import MIN_GROUP, Schema, SourceColumn, SourceTable, within

MAX_CATEGORIES = 25
"""The most values a column may have and still be read as a category."""


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


@dataclass
class _Release:
    """The numbers one query releases, each with the sensitivity that sets its noise."""

    values: list[float]
    sensitivities: list[float]


@dataclass
class Aggregates:
    """What was read, as a report of what the twin was told."""

    queries: int = 0
    numbers: int = 0
    skipped: list[str] = field(default_factory=list)
    tables: list[str] = field(default_factory=list)


CATEGORY_NOISES = 3.0
"""A declared category value is kept under ``--epsilon`` when its noisy count is above this many
times the noise scale, so that a value no row holds survives about one time in forty."""


def _read(engine: Any, sql: str, what: str) -> tuple[list[str], list[tuple[Any, ...]]]:
    """Run an aggregate query on ``engine``, stopped when it runs too long, which is an error that
    names ``what`` it was reading."""
    con = getattr(engine, 'con', None)
    if con is None:
        result: tuple[list[str], list[tuple[Any, ...]]] = engine.read(sql)
        return result
    with within(con, f'reading {what}'):
        result = engine.read(sql)
    return result


def _pg(engine: Any) -> str:
    """The schema Postgres's own aggregate functions are named in, so that a function of the same
    name in a schema of the warehouse's is never the one that runs."""
    from konstruct.analysis.verify import PostgresEngine

    return 'pg_catalog.' if isinstance(engine, PostgresEngine) else ''


def _clip(column: SourceColumn, table: SourceTable, clips: Mapping[str, float]) -> float | None:
    for key in (
        f'{table.name}.{column.name}',
        f'{table.key}.{column.name}',
        f'{table.key.split(".")[-1]}.{column.name}',
    ):
        if key in clips:
            return abs(clips[key])
    # A range with one end gives no bound on a row's size, so it is not taken for a symmetric one.
    low, high = column.spec.get('hard_min'), column.spec.get('hard_max')
    return max(abs(low), abs(high)) if low is not None and high is not None else None


def read_aggregates(
    schema: Schema,
    engine: Any,
    *,
    epsilon: float | None,
    clips: Mapping[str, float],
    fixed_rows: frozenset[str] = frozenset(),
) -> tuple[Aggregates, list[str]]:
    """Read the aggregates of each source table and set the schema's counts, shares, means and
    null rates from them; returns what was read and the notes on what was not."""
    notes: list[str] = []
    report = Aggregates()
    plans: list[tuple[SourceTable, str, list[tuple[str, str, SourceColumn | None, float]], list[Any]]] = []
    # Each plan holds a table, its SQL name, the numbers its main query releases, and its category queries.
    for table in schema.tables:
        try:
            name = engine.table(table.key)
        except LookupError as error:
            report.skipped.append(f'{table.name}: {error}')
            continue
        items: list[tuple[str, str, SourceColumn | None, float]] = []
        pg = _pg(engine)
        select = [f'{pg}count(*)']
        items.append(('rows', 'count', None, 1.0))
        for column in table.columns:
            if column.sensitive:
                continue
            quoted = _quote(column.name)
            if column.spec.get('kind') in ('key', 'foreign_key'):
                continue
            select.append(f'{pg}count({quoted})')
            items.append(('present', column.name, column, 1.0))
            if column.spec.get('kind') == 'measure':
                bound = _clip(column, table, clips) if epsilon is not None else 1.0
                if bound is None or bound == 0:
                    report.skipped.append(
                        f'{table.name}.{column.name}: a sum needs a bound to add noise to; '
                        'declare an accepted_range or give --clip'
                    )
                    select.pop()
                    items.pop()
                    continue
                # Under epsilon the clip is part of the query, so the warehouse never gives a sum a
                # row outside the bound moved, whatever the data holds.
                expression = f'CAST({quoted} AS DOUBLE PRECISION)'
                if epsilon is not None:
                    expression = f'LEAST(GREATEST({expression}, {-bound!r}), {bound!r})'
                select += [f'{pg}sum({expression})', f'{pg}sum({expression} * {expression})']
                items += [
                    ('sum', column.name, column, bound),
                    ('squares', column.name, column, bound * bound),
                ]
        plans.append((table, name, items, select))
    released: list[float] = []
    sens: list[float] = []
    queried: list[
        tuple[
            SourceTable,
            list[tuple[str, str, SourceColumn | None, float]],
            list[float],
            list[tuple[SourceColumn, list[tuple[str, float]]]],
        ]
    ] = []
    for table, name, items, select in plans:
        report.queries += 1
        _, rows = _read(engine, f'SELECT {", ".join(select)} FROM {name}', table.name)
        numbers = [float(v or 0) for v in rows[0]]
        counted: list[tuple[SourceColumn, list[tuple[str, float]]]] = []
        for column in table.columns:
            if column.sensitive or column.spec.get('kind') != 'category':
                continue
            quoted = _quote(column.name)
            domain = [str(v['value']) for v in column.spec.get('values', [])]
            if epsilon is not None and (not domain or len(domain) > MAX_CATEGORIES):
                report.skipped.append(
                    f'{table.name}.{column.name}: no declared values to release counts for under --epsilon'
                )
                continue
            report.queries += 1
            if epsilon is not None:
                listed = ', '.join("'" + v.replace("'", "''") + "'" for v in domain)
                _, hits = _read(
                    engine,
                    f'SELECT CAST({quoted} AS VARCHAR), {_pg(engine)}count(*) FROM {name} '
                    f'WHERE CAST({quoted} AS VARCHAR) IN ({listed}) GROUP BY 1',
                    f'{table.name}.{column.name}',
                )
                seen = {str(v): float(c) for v, c in hits}
                groups = [(v, seen.get(v, 0.0)) for v in domain]
            else:
                pg = _pg(engine)
                _, groups = _read(
                    engine,
                    f'SELECT CAST({quoted} AS VARCHAR), {pg}count(*) FROM {name} WHERE {quoted} IS NOT NULL '
                    f'GROUP BY 1 HAVING {pg}count(*) >= {MIN_GROUP} ORDER BY 2 DESC LIMIT {MAX_CATEGORIES + 1}',
                    f'{table.name}.{column.name}',
                )
            if len(groups) > MAX_CATEGORIES:
                report.skipped.append(
                    f'{table.name}.{column.name}: more than {MAX_CATEGORIES} values, not a category'
                )
                continue
            counted.append((column, [(str(v), float(c)) for v, c in groups]))
        queried.append((table, items, numbers, counted))
        released += numbers + [c for _, g in counted for _, c in g]
        sens += [i[3] for i in items] + [1.0 for _, g in counted for _ in g]
    report.numbers = len(released)
    floor = 0.0
    if epsilon is not None and released:
        each = epsilon / len(released)
        floor = CATEGORY_NOISES / each
        scales = [s / each for s in sens]
        released = _core.twin_noise(released, scales, secrets.randbits(63))
    cursor = 0
    for table, items, numbers, counted in queried:
        width = len(numbers)
        values = released[cursor : cursor + width]
        cursor += width
        total = max(1.0, values[0])
        if table.key.split('.')[-1] not in fixed_rows and table.name not in fixed_rows:
            table.rows = max(1, round(total))
        sums: dict[str, dict[str, float]] = {}
        for (kind, label, target_column, _), value in zip(items, values, strict=True):
            if target_column is None:
                continue
            sums.setdefault(label, {})[kind] = value
        for column in table.columns:
            found = sums.get(column.name)
            if not found:
                continue
            present = max(0.0, min(total, found.get('present', total)))
            if 'null_rate' in column.spec:
                column.spec['null_rate'] = round(min(0.9, max(0.0, 1.0 - present / total)), 4)
            if column.spec.get('kind') == 'measure' and 'sum' in found and present >= 1:
                mean = found['sum'] / present
                if mean > 0 and column.spec.get('dist') != 'uniform':
                    variance = max(0.0, found.get('squares', 0.0) / present - mean * mean)
                    column.spec['mean'] = mean
                    column.spec['sigma'] = round(
                        min(2.0, math.sqrt(math.log(1.0 + variance / (mean * mean)))), 4
                    )
                    column.note = 'its mean and spread from the warehouse'
        for column, groups in counted:
            counts = [max(0.0, c) for c in released[cursor : cursor + len(groups)]]
            kept = [(v, c) for (v, _), c in zip(groups, counts, strict=True) if c > floor]
            cursor += len(groups)
            if kept:
                column.spec['values'] = [{'value': v, 'weight': c} for v, c in kept]
                column.spec['tunable'] = len(kept) > 1
                column.note = "the warehouse's values and shares"
        report.tables.append(table.name)
    return report, notes


def real_value(engine: Any, relation: str, column: str | None, aggregate: str) -> float:
    """The value of a target in the real warehouse: an aggregate of one relation it holds."""
    try:
        name = engine.table(relation)
    except LookupError as error:
        raise QueryError(f'the warehouse has no {relation} to read the target from: {error}') from error
    pg = _pg(engine)
    if column is None:
        sql = f'SELECT {pg}count(*) FROM {name}'
    else:
        quoted = _quote(column)
        sql = {
            'avg': f'SELECT {pg}avg({quoted}) FROM {name}',
            'count': f'SELECT {pg}count({quoted}) FROM {name}',
            'distinct': f'SELECT {pg}count(DISTINCT {quoted}) FROM {name}',
        }.get(aggregate, f'SELECT {pg}sum({quoted}) FROM {name}')
    what = f'{relation}.{column}' if column else relation
    try:
        _, rows = _read(engine, sql, what)
    except QueryError:
        raise
    except Exception as error:
        if column is None or aggregate not in ('auto', 'sum'):
            raise QueryError(f'the warehouse could not give the target: {error}') from error
        _, rows = _read(engine, f'SELECT {pg}count(DISTINCT {_quote(column)}) FROM {name}', what)
    value = rows[0][0] if rows else None
    if value is None or float(value) <= 0:
        raise QueryError(f'the warehouse gives {value} for the target on {relation}, and a target is above 0')
    return float(value)

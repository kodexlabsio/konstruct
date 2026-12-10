"""`konstruct whymoved`: why a metric moved between two periods, through the code.

A metric is a column whose value over a period is a function of sums over rows (a ``SUM``, a
``COUNT``, an average or a ratio of them). Its composed formula says which source rows it adds up,
and the lineage says which models, files and tasks those rows pass through. This module uses both to
split a movement exactly, instead of slicing one table by hand:

1. The column's SQL is composed down to source tables, as :mod:`konstruct.analysis.why` composes it,
   and each source is copied into the sandbox of :mod:`konstruct.analysis.verify` (the warehouse
   attached read-only; nothing is written to it). The aggregate that computes the metric is turned
   back into rows: where a model's own ``GROUP BY`` computes it, the step is read ungrouped, with each
   aggregate replaced by the row's share of it, so a row of a source table is a row of the metric.
2. Every row carries the values of the source columns the lineage says reach the metric (those that
   filters, joins and group-bys read) and of the low-cardinality category columns beside them. One
   query sums each factor of the formula over each combination of those values (a *cell*), for each
   period. The cells go to the Rust core as columns.
3. The core splits the change of the formula's value over the cells (additive for one aggregate;
   Shapley values over the aggregates where the formula multiplies or divides; for a ratio, the rate
   within each cell and the mix between cells), so the shares add up to the change, and searches
   the lattice of segments for the fewest that explain most of it (``src/whymoved/``).
4. Each segment is given its path: the loader of its source table, the models, files and tasks on the
   way to the metric, the filters that read its columns, and facts of the data (rows that stopped
   arriving, nulls that appeared, a join that fans out).

With ``base``, two definitions of the metric's model (at a commit and now) are run on today's data
and the change between them is split the same way, as :mod:`konstruct.analysis.effect` separates a
definition change from a data change.

Sources read through a grouped step that is not the metric's own are not dimensions: their rows come
out of an aggregate, so no row of theirs is a row of the metric. The result says which.
"""

from __future__ import annotations

import datetime as dt
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.qualify import qualify

from konstruct._core import why_moved as _why_moved
from konstruct.analysis.explain import Explainer, recorded
from konstruct.analysis.query import QueryError, resolve_one
from konstruct.analysis.sensitivity import Settings, sensitive_columns
from konstruct.analysis.verify import Candidate, Engine, candidates, engine_for, not_rerun, quote
from konstruct.analysis.why import (
    _aggregates,
    _column,
    _columns,
    _Composer,
    _grouped,
    _has_window,
    _inline_ctes,
    _item,
    _ItemOut,
    _mark_models,
    _normalise,
    _projection,
    _Rewriter,
    _Rewritten,
    _row_id,
    _select,
    _share,
    _Unsupported,
    show_value,
)
from konstruct.core.graph import Graph, Node

if TYPE_CHECKING:
    from konstruct.interfaces.layout import Style

FORMAT_VERSION = 1
"""The version of the ``--json`` document; it changes only with a breaking change to its shape."""

MAX_CARDINALITY = 64
"""The most distinct values a column may have to be a dimension, 128 where the lineage reads it."""

MAX_INTEGER_CARDINALITY = 16
"""The most distinct values an integer column may have to be a dimension (32 where the lineage reads
it): a code or a flag, not an amount or a count."""

# The start of the note that two definitions read different columns, which the text puts first.
CHANGED_READS = 'the two definitions differ in what they read'
MAX_DEPTH_OF_LINEAGE = 25

MAX_SEGMENTS = 50
MAX_DEPTH = 6
MAX_BUDGET = 600.0
MAX_ROWS = 100_000_000

MAX_DIMENSIONS = 8
MAX_CELLS = 400_000
"""The most cells (combinations of dimension values) handed to the search: dimensions of the highest
cardinality are dropped until the cells fit."""

_TIME_NAME = re.compile(r'(^|_)(date|day|dt|time|timestamp|ts|at|month|week|period)($|_)')


# Results


@dataclass
class Factor:
    """One sum the formula is made of."""

    sql: str
    """The aggregate as written, or the row expression summed."""
    value_a: float
    value_b: float
    effect: float
    """Its Shapley value: the part of the change that moving this sum alone, averaged over every
    order the sums move in, causes."""

    def to_dict(self) -> dict[str, Any]:
        return {'sql': self.sql, 'a': self.value_a, 'b': self.value_b, 'effect': self.effect}


@dataclass
class Contributor:
    """One segment of the source rows and the part of the change it carries."""

    where: list[tuple[str, str | None]]
    """The source columns fixed and their values (``None`` is a null)."""
    contribution: float
    """The part of the change, in the metric's own unit."""
    percent: float | None
    """The same as a percentage of the first period's value."""
    share: float | None
    """The same as a share of the change, None where the change is zero. Where segments move both
    ways it can pass 100%: use :attr:`WhyMoved.explained_share` to judge the whole."""
    value_a: float
    value_b: float
    """What the segment's rows add up to in each period (the first factor's sum)."""
    rows_a: int
    rows_b: int
    purity: float
    paths: list[list[str]]
    """One path through the code for each source column the segment fixes."""
    filters: list[str]
    facts: list[str]
    rate_a: float | None = None
    rate_b: float | None = None
    weight_a: float | None = None
    weight_b: float | None = None
    """For a ratio: the segment's rate (numerator over denominator, scaled) and its weight (its share
    of the denominator) in each period."""

    def label(self) -> str:
        return ' and '.join(f'{c} = {_quote(v)}' for c, v in self.where) or 'all rows'

    def to_dict(self) -> dict[str, Any]:
        return {
            'label': self.label(),
            'where': [{'column': c, 'value': v} for c, v in self.where],
            'contribution': self.contribution,
            'percent_of_first': self.percent,
            'share': self.share,
            'value_a': self.value_a,
            'value_b': self.value_b,
            'rows_a': self.rows_a,
            'rows_b': self.rows_b,
            'purity': self.purity,
            'paths': self.paths,
            'filters': self.filters,
            'facts': self.facts,
            'rate_a': self.rate_a,
            'rate_b': self.rate_b,
            'weight_a': self.weight_a,
            'weight_b': self.weight_b,
        }


def _quote(value: str | None) -> str:
    return 'NULL' if value is None else "'" + value.replace("'", "''") + "'"


@dataclass
class WhyMoved:
    """The exact decomposition of one metric's movement."""

    FORMAT_VERSION = FORMAT_VERSION

    column: str
    label: str
    warehouse: str
    period_a: str
    period_b: str
    time: str | None
    """The column of the metric's model the periods are on."""
    expression: str | None = None
    composed: str | None = None
    value_a: float = 0.0
    value_b: float = 0.0
    change: float = 0.0
    method: str = 'additive'
    method_text: str = ''
    factors: list[Factor] = field(default_factory=list)
    rate_effect: float | None = None
    mix_effect: float | None = None
    contributors: list[Contributor] = field(default_factory=list)
    explained: float = 0.0
    """The sum of the contributors' contributions."""
    residual: float = 0.0
    """The change less :attr:`explained`: what the other segments add up to."""
    gross: float = 0.0
    """How much the cells moved whichever way: the sum of their absolute shares of the change."""
    explained_share: float | None = None
    """The share of :attr:`gross` the contributors carry, counting each by its absolute
    contribution; between 0 and 1 even where the change itself is near zero."""
    residual_up: float = 0.0
    residual_down: float = 0.0
    """What the cells outside the contributors moved up and down, which a small net residual can hide."""
    closure_error: float = 0.0
    dimensions: list[str] = field(default_factory=list)
    """The source columns the segments were searched over."""
    cells: int = 0
    rows_a: int = 0
    rows_b: int = 0
    scored: int = 0
    cut_short: bool = False
    base: str | None = None
    """With ``base``, the commit the first period's definition is read at."""
    notes: list[str] = field(default_factory=list)
    facts: list[str] = field(default_factory=list)
    seconds: float = 0.0

    @property
    def relative(self) -> float | None:
        """The change as a fraction of the first value, or None when that is zero."""
        return self.change / abs(self.value_a) if self.value_a else None

    def to_dict(self) -> dict[str, Any]:
        return {
            'column': self.column,
            'label': self.label,
            'warehouse': self.warehouse,
            'period_a': self.period_a,
            'period_b': self.period_b,
            'time': self.time,
            'base': self.base,
            'expression': self.expression,
            'composed': self.composed,
            'value_a': self.value_a,
            'value_b': self.value_b,
            'change': self.change,
            'relative': self.relative,
            'method': self.method,
            'method_text': self.method_text,
            'factors': [f.to_dict() for f in self.factors],
            'rate_effect': self.rate_effect,
            'mix_effect': self.mix_effect,
            'contributors': [c.to_dict() for c in self.contributors],
            'explained': self.explained,
            'explained_share': self.explained_share,
            'gross': self.gross,
            'residual': self.residual,
            'residual_up': self.residual_up,
            'residual_down': self.residual_down,
            'closure_error': self.closure_error,
            'dimensions': self.dimensions,
            'cells': self.cells,
            'rows_a': self.rows_a,
            'rows_b': self.rows_b,
            'segments_scored': self.scored,
            'cut_short': self.cut_short,
            'facts': self.facts,
            'notes': self.notes,
            'seconds': round(self.seconds, 3),
        }

    def text(self, style: Style | None = None) -> str:
        """The result as the CLI prints it: plain text, as ``str()`` gives, or drawn for a terminal."""
        from konstruct.interfaces.render import show, whymoved_lines

        return show(whymoved_lines, self, style)

    def __str__(self) -> str:
        return self.text()


# Periods


@dataclass(frozen=True)
class Period:
    """A day or a range of days, both ends included."""

    start: dt.date
    end: dt.date

    def __str__(self) -> str:
        return self.start.isoformat() if self.start == self.end else f'{self.start}..{self.end}'


def parse_period(text: str) -> Period:
    """``2026-01-05`` or ``2026-01-05..2026-01-11`` as a :class:`Period`.

    Raises:
        QueryError: The text is neither, or the range ends before it starts."""
    first, sep, last = text.strip().partition('..')
    try:
        start = dt.date.fromisoformat(first.strip())
        end = dt.date.fromisoformat(last.strip()) if sep else start
    except ValueError as error:
        raise QueryError(
            f'a period is a date (2026-01-05) or a range (2026-01-05..2026-01-11), not {text!r}'
        ) from error
    if end < start:
        raise QueryError(f'the period {text!r} ends before it starts')
    return Period(start, end)


def _overlap(a: Period, b: Period) -> bool:
    return a.start <= b.end and b.start <= a.end


# The measure: what is summed over rows


@dataclass
class _Measure:
    """The rows the metric adds up: a query over the composed step with one column per factor and
    the time column, and the formula over the factors' sums."""

    select: exp.Select
    factors: list[str]
    """The SQL text of each factor, for the result."""
    formula: list[tuple[str, float]]
    time: str | None
    null_flag: exp.Expr
    """1 for a row whose measured value is itself null (see :func:`_null_flag`), else 0."""
    flattened: bool = False
    opaque: list[str] = field(default_factory=list)


_LINEAR = (exp.Column, exp.Paren, exp.Cast, exp.Coalesce)


def _is_number(node: exp.Expr) -> bool:
    return isinstance(node, exp.Literal) and not node.is_string


def _linear(expression: exp.Expr) -> bool:
    """Whether ``expression`` changes by the same amount as the one column it reads (a plain
    reference, a ``COALESCE`` with a constant, a cast, a product with a constant)."""
    if isinstance(expression, exp.Column):
        return True
    if isinstance(expression, (exp.Paren, exp.Cast)):
        return _linear(expression.this)
    if isinstance(expression, exp.Coalesce):
        return _linear(expression.this) and all(_is_number(e) for e in expression.expressions)
    if isinstance(expression, exp.Mul):
        left, right = expression.this, expression.expression
        return (_linear(left) and _is_number(right)) or (_is_number(left) and _linear(right))
    return False


def _plain_column(expression: exp.Expr | None) -> exp.Column | None:
    """The one column ``expression`` is, through a cast, brackets, a ``COALESCE`` and a constant factor."""
    while expression is not None:
        if isinstance(expression, exp.Column):
            return expression
        if isinstance(expression, (exp.Paren, exp.Cast, exp.Coalesce)):
            expression = expression.this
        elif isinstance(expression, exp.Mul):
            left, right = expression.this, expression.expression
            expression = left if _is_number(right) else right if _is_number(left) else None
        else:
            return None
    return None


def _null_flag(argument: exp.Expr | None, condition: exp.Expr | None = None) -> exp.Expr:
    """1 where the value a sum adds up is null in the source column itself, among the rows that pass
    the aggregate's own filter, else 0. A row a ``FILTER`` or a ``CASE`` leaves out has no value
    because it was left out, not because the source lost it, so it is never a null; nor is a value
    computed by anything but a column."""
    column = _plain_column(argument)
    if column is None:
        return exp.Literal.number(0)
    test: exp.Expr = exp.Is(this=column.copy(), expression=exp.null())
    if condition is not None:
        test = exp.And(this=exp.Paren(this=condition.copy()), expression=test)
    return exp.Case(ifs=[exp.If(this=test, true=exp.Literal.number(1))], default=exp.Literal.number(0))


def _present(expression: exp.Expr) -> exp.Expr:
    """1 where ``expression`` is not null, else 0: the count of a value."""
    return exp.Case(
        ifs=[exp.If(this=exp.Is(this=expression.copy(), expression=exp.null()), true=exp.Literal.number(0))],
        default=exp.Literal.number(1),
    )


def _formula(expression: exp.Expr, aggregates: dict[int, list[int]]) -> list[tuple[str, float]]:
    """``expression`` in reverse Polish notation over the factors, each aggregate (by the identity of
    its node) a variable, or for an average the quotient of two."""
    out: list[tuple[str, float]] = []

    def walk(node: exp.Expr) -> None:
        if isinstance(node, exp.AggFunc) or (
            isinstance(node, exp.Filter) and isinstance(node.this, exp.AggFunc)
        ):
            mine = aggregates[id(node.this if isinstance(node, exp.Filter) else node)]
            out.append(('var', float(mine[0])))
            if len(mine) == 2:
                out.append(('var', float(mine[1])))
                out.append(('/', 0.0))
        elif isinstance(node, (exp.Paren, exp.Cast)):
            walk(node.this)
        elif isinstance(node, exp.Neg):
            out.append(('const', 0.0))
            walk(node.this)
            out.append(('-', 0.0))
        elif isinstance(node, (exp.Add, exp.Sub, exp.Mul, exp.Div)):
            walk(node.this)
            walk(node.expression)
            out.append(({exp.Add: '+', exp.Sub: '-', exp.Mul: '*', exp.Div: '/'}[type(node)], 0.0))
        elif (
            isinstance(node, exp.Coalesce)
            and all(_is_number(e) and float(e.name) == 0 for e in node.expressions)
        ) or (
            isinstance(node, exp.Nullif) and _is_number(node.expression) and float(node.expression.name) == 0
        ):
            walk(node.this)
        elif _is_number(node):
            out.append(('const', float(node.name)))
        else:
            raise _Unsupported(
                f'{node.sql()} in the formula, which is not a sum, a count or arithmetic on them'
            )

    walk(expression)
    return out


def _measure(top: exp.Select, column: str, agg: str, time_name: str | None, dialect: str) -> _Measure:
    """The rows behind ``column`` of ``top``, the composed query of its model.

    A model that groups computes the metric as aggregates over its input rows, so the step is read
    ungrouped. One that does not computes it per row, and the metric is the sum of that column over
    the rows (or their average or count, with ``agg``); where that column is itself an aggregate of a
    step below, which a join repeats once per input row, the step is read ungrouped and each of its
    rows carries its share, so the sum over the repeated rows is the metric."""
    expression = _projection(top, column)
    if expression is None:
        raise QueryError(f'the composed query has no column {column}')
    when: exp.Expr | None = exp.null()
    if time_name is not None:
        when = _projection(top, time_name)
        if when is None:
            raise QueryError(f"{time_name} is not a column of the metric's model")
        if _aggregates(when) or _has_window(when):
            raise QueryError(f'{time_name} is computed by an aggregate or window, so it cannot date the rows')
    assert when is not None
    factors: list[exp.Expr] = []
    formula: list[tuple[str, float]]
    texts: list[str] = []
    flattened = False
    if _grouped(top):
        if top.args.get('having') or top.args.get('qualify') or top.args.get('distinct'):
            raise _Unsupported(
                "HAVING, QUALIFY or DISTINCT on the metric's step, which keep groups, not rows"
            )
        found = _aggregates(expression)
        if not found:
            raise QueryError(
                f'{column} is a group key of its model, not an aggregate: there is nothing to add up'
            )
        formula, factors, texts, flag = _aggregate_factors(expression, found, dialect)
        select = top.copy()
        for arg in ('group', 'having', 'order', 'limit', 'offset', 'distinct', 'qualify'):
            select.set(arg, None)
        select.meta.update(top.meta)
    else:
        select, formula, factors, texts, flattened = _row_measure(top, column, expression, agg)
        flag = exp.Literal.number(0) if flattened else _null_flag(expression)
    if time_name is not None:
        when = _projection(select, time_name) or when
    projections = [exp.alias_(f.copy(), f'__kp_x{i}', quoted=False) for i, f in enumerate(factors)]
    projections.append(exp.alias_(flag.copy(), '__kp_n', quoted=False))
    projections.append(exp.alias_(when.copy(), '__kp_t', quoted=False))
    select.set('expressions', projections)
    return _Measure(select, texts, formula, time_name, flag, flattened)


def _aggregate_factors(
    expression: exp.Expr, found: list[exp.AggFunc], dialect: str
) -> tuple[list[tuple[str, float]], list[exp.Expr], list[str], exp.Expr]:
    factors: list[exp.Expr] = []
    texts: list[str] = []
    mapping: dict[int, list[int]] = {}
    flag: exp.Expr = exp.Literal.number(0)
    for aggregate in found:
        share, described = _share(aggregate, dialect)
        if not described.decomposable or described.function not in ('SUM', 'COUNT', 'AVG'):
            raise _Unsupported(f'{described.sql}, which cannot be split into a share per row')
        mine = [len(factors)]
        if not factors:
            parent = aggregate.parent
            argument = aggregate.this
            if isinstance(argument, exp.Distinct):
                argument = argument.expressions[0] if argument.expressions else None
            flag = _null_flag(
                argument,
                parent.expression.this
                if isinstance(parent, exp.Filter) and parent.this is aggregate
                else None,
            )
        factors.append(share)
        texts.append(described.sql if described.function != 'AVG' else f'SUM({share.sql(dialect=dialect)})')
        if described.function == 'AVG':
            mine.append(len(factors))
            factors.append(_present(share))
            texts.append(f'COUNT({share.sql(dialect=dialect)})')
        mapping[id(aggregate)] = mine
    return _formula(expression, mapping), factors, texts, flag


def _row_measure(
    top: exp.Select, column: str, expression: exp.Expr, agg: str
) -> tuple[exp.Select, list[tuple[str, float]], list[exp.Expr], list[str], bool]:
    """The metric of a model that does not group: a sum of its rows, possibly through a step below
    that is read ungrouped (see :func:`_measure`)."""
    chain: list[tuple[exp.Select, exp.Expr, str | None]] = []
    block, current = top, expression
    while not _grouped(block) and not _aggregates(current):
        columns = _columns(current)
        if len(columns) != 1:
            break
        item = _item(block, columns[0].table)
        if not isinstance(item, exp.Subquery):
            break
        inner = _select(item.this)
        found = _projection(inner, columns[0].name)
        if found is None:
            break
        chain.append((block, current, columns[0].name.lower()))
        block, current = inner, found
    anchor = block if _grouped(block) and block is not top and _aggregates(current) else None
    if anchor is None:
        value = expression.copy()
        if agg == 'avg':
            return (
                top,
                [('var', 0.0), ('var', 1.0), ('/', 0.0)],
                [value, _present(value)],
                [
                    f'SUM({value.sql()})',
                    f'COUNT({value.sql()})',
                ],
                False,
            )
        if agg == 'count':
            return top, [('var', 0.0)], [_present(value)], [f'COUNT({value.sql()})'], False
        return top, [('var', 0.0)], [value], [f'SUM({value.sql()})'], False
    if agg != 'sum':
        raise _Unsupported(
            f'--agg {agg} over {column}, an aggregate that a join repeats once per input row: the rows of the '
            'model are not the rows the average or the count is over; name a column that is not an aggregate'
        )
    for above, projection, name in chain:
        if not _linear(projection):
            raise _Unsupported(
                f'{projection.sql()} on the way from the aggregate to the metric, which is not linear in it'
            )
        for clause in ('where', 'qualify', 'having'):
            if (
                above.args.get(clause) is not None
                and name
                and re.search(rf'\b{re.escape(name)}\b', above.args[clause].sql().lower())
            ):
                raise _Unsupported(f'a filter on {name} in {_label(above)}, which keeps rows by an aggregate')
        for join in above.args.get('joins') or []:
            condition = join.args.get('on')
            if (
                condition is not None
                and name
                and re.search(rf'\b{re.escape(name)}\b', condition.sql().lower())
            ):
                raise _Unsupported(f'a join on {name} in {_label(above)}, which matches rows by an aggregate')
    if anchor.args.get('having') or anchor.args.get('qualify') or anchor.args.get('distinct'):
        raise _Unsupported('HAVING, QUALIFY or DISTINCT on the step that computes the metric')
    aggregates = _aggregates(current)
    if len(aggregates) != 1 or not (current is aggregates[0] or _linear_over(current, aggregates[0])):
        raise _Unsupported(
            f'{current.sql()} as the aggregate behind the metric, which is not one sum or count'
        )
    share, described = _share(aggregates[0], 'duckdb')
    if not described.decomposable or described.function not in ('SUM', 'COUNT'):
        raise _Unsupported(f'{described.sql}, which cannot be split into a share per row')
    # The step below, read ungrouped: its aggregate is the row's share, its other aggregates nothing.
    for projection in list(anchor.expressions):
        inside = projection.unalias()
        if inside is current:
            aggregates[0].replace(share)
        elif _aggregates(inside):
            projection.replace(exp.alias_(exp.null(), projection.alias_or_name))
    for arg in ('group', 'order', 'limit', 'offset'):
        anchor.set(arg, None)
    anchor.meta['kp_anchor'] = True
    return top, [('var', 0.0)], [expression.copy()], [f'SUM({described.sql})'], True


def _linear_over(expression: exp.Expr, aggregate: exp.Expr) -> bool:
    if expression is aggregate:
        return True
    if isinstance(expression, (exp.Paren, exp.Cast)):
        return _linear_over(expression.this, aggregate)
    if isinstance(expression, exp.Coalesce):
        return _linear_over(expression.this, aggregate) and all(_is_number(e) for e in expression.expressions)
    if isinstance(expression, exp.Filter):
        return expression.this is aggregate
    return False


def _label(select: exp.Select) -> str:
    return str(select.meta.get('kp_model') or 'a model')


# Dimensions


class _FactRewriter(_Rewriter):
    """Provenance rewriting that carries, with each row, the values of chosen source columns.

    A step that groups, and is not the one read ungrouped, is left as it is: its rows come out of an
    aggregate, so none of its sources is a dimension of the metric."""

    def __init__(
        self,
        scratch: dict[str, str],
        row_id: Callable[[str], exp.Expr],
        dialect: str,
        exposed: dict[str, list[str]],
    ) -> None:
        super().__init__(scratch, row_id, dialect)
        self.exposed = exposed
        self.dimension_at: dict[int, tuple[str, str, int]] = {}
        """Column number ``__kp_r<n>`` to the source, the column and which instance of the source in
        the query it is: a table joined to itself carries each of its columns once per instance."""
        self.seen: dict[str, int] = {}
        """How many instances of each source the query reads."""
        self.aliases: dict[tuple[str, int], str] = {}
        """The alias each instance of a source has in the query."""
        self.first: int | None = None
        """The row id of the leftmost table, which the rows of the metric are counted by."""
        self.opaque: list[str] = []

    def item(self, item: exp.Expr, relaxed: bool) -> _ItemOut:
        if not isinstance(item, exp.Table):
            return super().item(item, relaxed)
        alias = item.alias_or_name
        key = self.scratch.get('.'.join(p.name for p in item.parts).lower())
        if key is None:
            raise _Unsupported(f'the table {item.sql(dialect=self.dialect)}')
        instance = len(self.instances)
        self.instances[instance] = key
        occurrence = self.seen.get(key, 0)
        self.seen[key] = occurrence + 1
        self.aliases[(key, occurrence)] = alias
        rid = self.row_id(alias)
        provenance: list[tuple[int, exp.Expr]] = [(instance, rid)]
        if self.first is None:
            self.first = instance
        for name in self.exposed.get(key, []):
            number = len(self.instances)
            self.instances[number] = key
            self.dimension_at[number] = (key, name, occurrence)
            provenance.append((number, exp.column(name, table=alias, quoted=True)))
        return _ItemOut(
            provenance,
            [(f'__kp_r{n}', e) for n, e in provenance],
            exp.Not(this=exp.Is(this=rid, expression=exp.null())),
            None,
            False,
        )

    def grouped(self, select: exp.Select, relaxed: bool) -> _Rewritten:
        self.opaque += sorted({t.name for t in select.find_all(exp.Table)})
        return _Rewritten(select, [], [], False)


@dataclass
class _Source:
    key: str
    scratch: str
    columns: list[tuple[str, str]]
    rows: int = 0
    truncated: bool = False
    """Whether the source had more rows than were read, so what it holds is a sample of the first
    rows, not of the data."""
    where: str | None = None
    """The condition the copy was cut by, where the periods were pushed into it."""


def _kind(dtype: str) -> str:
    upper = dtype.upper()
    if any(w in upper for w in ('TIMESTAMP', 'DATETIME')):
        return 'timestamp'
    if upper.startswith('DATE'):
        return 'date'
    if any(w in upper for w in ('DOUBLE', 'FLOAT', 'REAL', 'DECIMAL', 'NUMERIC', 'NUMBER', 'MONEY')):
        return 'measure'
    if ('INT' in upper and not upper.startswith('INTERVAL')) or upper.startswith(('SERIAL', 'BIGSERIAL')):
        return 'integer'
    return 'category'


# The run


class _Run:
    def __init__(
        self,
        graph: Graph,
        engine: Engine,
        found: dict[str, Candidate],
        max_rows: int,
        sensitive: dict[str, list[str]],
    ) -> None:
        self.graph = graph
        self.engine = engine
        self.found = found
        self.max_rows = max_rows
        self.sensitive = sensitive
        self.dialect = engine.dialect
        self.sources: dict[str, _Source] = {}
        self.notes: list[str] = []
        # Whether the rows of two periods are compared: the first rows of a table are then not a
        # sample of either period, and a source that is cut short is refused.
        self.periods = False
        self.counter = 0
        self.distinct: dict[tuple[str, str], int] = {}
        """The distinct values (a null counts) of each column the profile kept as a dimension."""

    def prepare(
        self,
        candidate: Candidate,
        column: str,
        agg: str,
        time_name: str | None,
        window: tuple[str, str, list[Period]] | None = None,
    ) -> _Measure:
        """Compose the metric's model, copy its sources and return its measure. With ``window`` (the
        source and column the time column is, and the periods), the source that dates the rows is
        copied for the periods alone, so the rows read are the ones that are compared."""
        composer = _Composer(self.graph, self.found, self.engine.read_dialect, self.dialect)
        tree = composer.query(candidate)
        first = not self.sources
        if first:
            self.engine.start()
        schema: dict[str, object] = {}
        for key, index in composer.sources.items():
            have = self.sources.get(key)
            if have is None:
                where = None
                once = sum(1 for t in tree.find_all(exp.Table) if t.name == f'__kp_src{index}') == 1
                if (
                    window is not None
                    and window[0] == key
                    and once
                    and _reads_only_its_period(tree, f'__kp_src{index}', {window[1].lower()})
                ):
                    where = _within(window[1], window[2], self.dialect)
                try:
                    scratch, columns = self.engine.copy(key, self.counter, self.max_rows + 1, where)
                except Exception as error:  # a source missing from the warehouse, or unreadable
                    first_line = (
                        str(error).strip().splitlines()[0][:200]
                        if str(error).strip()
                        else type(error).__name__
                    )
                    raise QueryError(
                        f'cannot read {self._label(key)} from {self.engine.label}: {first_line}'
                    ) from error
                self.counter += 1
                have = self.sources[key] = _Source(key, scratch, columns, where=where)
                _, rows = self.engine.run(f'SELECT count(*) FROM {scratch}')
                have.rows = int(rows[0][0]) if rows else 0
                if have.rows > self.max_rows and self.periods:
                    raise QueryError(
                        f'{self._label(key)} has more than {self.max_rows} rows'
                        f'{" in the periods" if where else ""}, and the first {self.max_rows} of them are not '
                        'the rows of either period: raise --rows, or name shorter periods'
                    )
                if have.rows > self.max_rows:
                    have.truncated = True
                    self.notes.append(
                        f'{self._label(key)} has more than {self.max_rows} rows'
                        f'{" in the periods" if where else ""}; only the first {self.max_rows} were read, so the '
                        'movement is that of the rows read, and what the data says of when its rows stop is not stated'
                    )
            schema[f'__kp_src{index}'] = dict(have.columns)
        qualify(tree, dialect=self.dialect, schema=schema, quote_identifiers=False)
        _inline_ctes(tree)
        _mark_models(tree)
        _normalise(tree)
        for table in list(tree.find_all(exp.Table)):
            name = table.name
            if name.startswith('__kp_src') and not table.db:
                key = next(k for k, i in composer.sources.items() if f'__kp_src{i}' == name)
                replacement = exp.to_table(self.sources[key].scratch)
                replacement.set('alias', table.args.get('alias'))
                table.replace(replacement)
        return _measure(_select(tree), column, agg, time_name, self.dialect)

    def _label(self, key: str) -> str:
        relation = self.graph.node_for_relation(key)
        return self.graph.label(relation) if relation is not None else key

    def profile(
        self, keys: set[str], lineage: set[tuple[str, str]], skip: set[tuple[str, str]]
    ) -> dict[str, list[str]]:
        """The columns of ``keys`` that are dimensions: categories with few distinct values, those
        the lineage reads allowed more. Integers are categories only when few (a count or an amount
        is an integer too), and a column in ``skip`` (one the metric adds up, or a sensitive one) is
        never one."""
        chosen: list[tuple[int, int, str, str]] = []
        for key in sorted(keys):
            source = self.sources[key]
            names = [
                (n, _kind(t))
                for n, t in source.columns
                if _kind(t) in ('category', 'integer') and (key, n.lower()) not in skip
            ]
            if not names or source.rows == 0:
                continue
            # A null is a value of its own: a segment of rows that lack it can hold a movement.
            counts = ', '.join(
                f'COUNT(DISTINCT {quote(n)}) + CASE WHEN COUNT({quote(n)}) < COUNT(*) THEN 1 ELSE 0 END'
                for n, _ in names
            )
            _, rows = self.engine.run(f'SELECT {counts} FROM {source.scratch}')
            for (name, kind), distinct in zip(names, rows[0], strict=True):
                distinct = int(distinct)
                read = (key, name.lower()) in lineage
                if kind == 'integer':
                    limit = MAX_INTEGER_CARDINALITY * (2 if read else 1)
                else:
                    limit = MAX_CARDINALITY * (2 if read else 1)
                if distinct < 2 or distinct > limit:
                    continue
                if distinct > 0.1 * source.rows and source.rows > 50:
                    continue  # nearly a key: it splits the rows, not the movement
                chosen.append((0 if read else 1, distinct, key, name))
        chosen.sort()
        exposed: dict[str, list[str]] = {}
        for _, distinct, key, name in chosen[:MAX_DIMENSIONS]:
            exposed.setdefault(key, []).append(name)
            self.distinct[(key, name)] = distinct
        return exposed


def _within(column: str, periods: Sequence[Period], dialect: str) -> str:
    """The condition that a source's date column falls in one of ``periods``."""
    day = exp.cast(exp.column(column, quoted=True), 'DATE')
    conditions: list[exp.Expr] = [
        exp.Between(
            this=day.copy(),
            low=exp.cast(exp.Literal.string(period.start.isoformat()), 'DATE'),
            high=exp.cast(exp.Literal.string(period.end.isoformat()), 'DATE'),
        )
        for period in periods
    ]
    return exp.or_(*conditions).sql(dialect=dialect)


def _value_columns(node: exp.Expr) -> list[exp.Column]:
    """The columns whose values ``node`` adds up, or that it counts the presence of: not those it
    only tests to choose which value to take."""
    if isinstance(node, exp.Column):
        return [node]
    found: list[exp.Column] = []
    if isinstance(node, (exp.Case, exp.If)):
        branches = node.args.get('ifs') if isinstance(node, exp.Case) else [node]
        for branch in branches or []:
            test = branch.this
            if (
                isinstance(test, exp.Is)
                and isinstance(test.this, exp.Column)
                and isinstance(test.expression, exp.Null)
            ):
                found.append(test.this)
            found += _value_columns(branch.args['true'])
        for key in ('default', 'false'):
            other = node.args.get(key)
            if isinstance(other, exp.Expr):
                found += _value_columns(other)
        return found
    for child in node.iter_expressions():
        found += _value_columns(child)
    return found


def _measured(select: exp.Select, scratch: dict[str, str]) -> set[tuple[str, str]]:
    """The source columns whose values the metric's factors add up: followed down through the steps'
    projections to the copies of the sources (``scratch`` maps a copy's name to its source). A column
    the metric sums is the measurement, not a way to split it, so it is never a dimension."""
    measured: set[tuple[str, str]] = set()

    def walk(block: exp.Select, expression: exp.Expr, depth: int) -> None:
        if depth > 16:
            return
        for column in _value_columns(expression):
            item = _item(block, column.table) if column.table else None
            if isinstance(item, exp.Table):
                key = scratch.get('.'.join(p.name for p in item.parts).lower())
                if key is not None:
                    measured.add((key, column.name.lower()))
            elif isinstance(item, exp.Subquery):
                try:
                    inner = _select(item.this)
                except _Unsupported:
                    continue
                found = _projection(inner, column.name)
                if found is not None:
                    walk(inner, found, depth + 1)

    for projection in select.expressions:
        if projection.alias.startswith('__kp_x'):
            walk(select, projection.unalias(), 0)
    return measured


# Building the cell query


def _marker(entries: Sequence[tuple[int, Period | None]], when: exp.Expr) -> exp.Expr:
    """The period (0 or 1) a row belongs to, by its time: null for neither. With no period, the
    whole data is the one entry."""
    if len(entries) == 1 and entries[0][1] is None:
        return exp.Literal.number(entries[0][0])
    day = exp.cast(when.copy(), 'DATE')
    ifs = [
        exp.If(
            this=exp.Between(
                this=day.copy(),
                low=exp.cast(exp.Literal.string(period.start.isoformat()), 'DATE'),
                high=exp.cast(exp.Literal.string(period.end.isoformat()), 'DATE'),
            ),
            true=exp.Literal.number(side),
        )
        for side, period in entries
        if period is not None
    ]
    return exp.Case(ifs=ifs)


Side = tuple[exp.Select, _FactRewriter, list[tuple[int, Period | None]]]


def _cell_query(
    sides: Sequence[Side],
    dimensions: Sequence[tuple[str, str, int]],
    factors: int,
    dialect: str,
    limit: int | None = None,
) -> str:
    """The query that sums each factor over each cell, for each period. Each side is the rewritten
    rows of one definition of the metric with the periods (0 and 1) its rows are summed into."""
    inner_sqls: list[str] = []
    for select, rewriter, entries in sides:
        carried = {triple: n for n, triple in rewriter.dimension_at.items()}
        projections: list[exp.Expr] = [
            exp.alias_(_column(f'__kp_x{i}', 'q'), f'__kp_x{i}', quoted=False) for i in range(factors)
        ]
        projections.append(exp.alias_(_column('__kp_n', 'q'), '__kp_n', quoted=False))
        for j, triple in enumerate(dimensions):
            number = carried.get(triple)
            value: exp.Expr = (
                exp.cast(_column(f'__kp_r{number}', 'q'), 'TEXT')
                if number is not None
                else exp.cast(exp.null(), 'TEXT')
            )
            projections.append(exp.alias_(value, f'__kp_d{j}', quoted=False))
        when = _column('__kp_t', 'q')
        projections.append(exp.alias_(_marker(entries, when), '__kp_p', quoted=False))
        projections.append(exp.alias_(exp.cast(when.copy(), 'TEXT'), '__kp_t', quoted=False))
        query = exp.select(*projections).from_(
            exp.Subquery(this=select, alias=exp.TableAlias(this=exp.to_identifier('q')))
        )
        inner_sqls.append(query.sql(dialect=dialect))
    p = exp.column('__kp_p')
    out: list[exp.Expr] = [
        exp.alias_(exp.column(f'__kp_d{j}'), f'd{j}', quoted=False) for j in range(len(dimensions))
    ]

    def side(index: int) -> exp.Expr:
        return exp.EQ(this=p.copy(), expression=exp.Literal.number(index))

    def summed(i: int, index: int) -> exp.Expr:
        case = exp.Case(ifs=[exp.If(this=side(index), true=exp.column(f'__kp_x{i}'))])
        return exp.cast(exp.Sum(this=case), 'DOUBLE')

    def counted(index: int, *, nulls: bool = False) -> exp.Expr:
        condition: exp.Expr = side(index)
        if nulls:
            condition = exp.And(
                this=condition, expression=exp.EQ(this=exp.column('__kp_n'), expression=exp.Literal.number(1))
            )
        return exp.cast(
            exp.Count(this=exp.Case(ifs=[exp.If(this=condition, true=exp.Literal.number(1))])), 'DOUBLE'
        )

    for index, name in enumerate('ab'):
        for i in range(factors):
            out.append(exp.alias_(summed(i, index), f'{name}{i}', quoted=False))
    for index, name in enumerate('ab'):
        out.append(exp.alias_(counted(index), f'rows_{name}', quoted=False))
    for index, name in enumerate('ab'):
        out.append(exp.alias_(counted(index, nulls=True), f'nulls_{name}', quoted=False))
    for index, name in enumerate('ab'):
        latest = exp.Max(this=exp.Case(ifs=[exp.If(this=side(index), true=exp.column('__kp_t'))]))
        out.append(exp.alias_(exp.cast(latest, 'TEXT'), f'last_{name}', quoted=False))
    # The rhythm of a cell's rows in the first period, which tells a segment that comes once a week
    # from one that stopped.
    in_a = exp.Case(ifs=[exp.If(this=side(0), true=exp.column('__kp_t'))])
    out.append(exp.alias_(exp.cast(exp.Min(this=in_a), 'TEXT'), 'first_a', quoted=False))
    out.append(
        exp.alias_(
            exp.cast(exp.Count(this=exp.Distinct(expressions=[in_a.copy()])), 'DOUBLE'),
            'days_a',
            quoted=False,
        )
    )

    union = ' UNION ALL '.join(f'({sql})' for sql in inner_sqls)
    select = (
        exp.select(*out)
        .from_(f'({union}) AS u')
        .where(exp.Not(this=exp.Is(this=p.copy(), expression=exp.null())))
    )
    if dimensions:
        select = select.group_by(*(exp.column(f'__kp_d{j}') for j in range(len(dimensions))))
    if limit is not None:
        select = select.limit(limit)
    return select.sql(dialect=dialect)


# The pipeline of each dimension


class _Pipeline:
    """What the graph says about the way from a source column to the metric.

    The rows of a source reach the metric through the relations the metric's own column lineage
    passes through (the columns it is derived from, and those its relations' filters, joins and
    group-bys read). Where a source column is carried or read on its way, the path is the relations
    that carry or read *that column*, so where two models both sit between the source and the metric,
    the one the column goes through is named, not the one that sorts first; where it is not (the
    column is dropped on the way, but its rows are not), the path is the relations the rows pass."""

    def __init__(self, graph: Graph, root: Path, metric: Node, owner: Node) -> None:
        self.graph = graph
        self.root = root
        self.owner = owner
        self.through = self._closure([metric.id], reads=True)
        self.through.add(owner.id)

    def _closure(self, start: list[str], *, reads: bool) -> set[str]:
        """The relations a column's lineage reaches from ``start``: backwards through ``derived_from``
        from the metric (``reads``), or forwards through the columns derived from a source column and
        the relations that read it."""
        relations: set[str] = set()
        seen = set(start)
        queue = list(start)
        while queue:
            column = self.graph.nodes.get(queue.pop())
            if column is None:
                continue
            owner = self.graph.parent_of(column)
            if reads:
                reached = [e.target for e in self.graph.out_edges(column.id, 'derived_from')]
                if owner is not None:
                    relations.add(owner.id)
                    reached += [
                        e.source
                        for e in self.graph.in_edges(owner.id, 'feeds')
                        if (n := self.graph.nodes.get(e.source)) is not None and n.kind == 'column'
                    ]
            else:
                reached = [e.source for e in self.graph.in_edges(column.id, 'derived_from')]
                for edge in self.graph.out_edges(column.id, 'feeds'):
                    target = self.graph.nodes.get(edge.target)
                    if target is not None and target.kind in _RELATIONS:
                        relations.add(target.id)
                if owner is not None:
                    relations.add(owner.id)
            for other in reached:
                if other not in seen:
                    seen.add(other)
                    queue.append(other)
        return relations

    def relations(self) -> set[str]:
        return set(self.through)

    def chain(self, source: Node, allowed: set[str]) -> list[Node]:
        """The relations from ``source`` (not included) to the metric's model (included), the shortest
        chain of ``feeds`` edges within ``allowed``, or an empty one when there is none."""
        parent: dict[str, str] = {}
        queue = [source.id]
        seen = {source.id}
        while queue and self.owner.id not in seen:
            current = queue.pop(0)
            for edge in sorted(self.graph.out_edges(current, 'feeds'), key=lambda e: e.target):
                target = self.graph.nodes.get(edge.target)
                if target is None or target.kind not in _RELATIONS or target.id not in allowed:
                    continue
                if target.id not in seen:
                    seen.add(target.id)
                    parent[target.id] = current
                    queue.append(target.id)
        if self.owner.id not in parent:
            return []
        steps: list[Node] = []
        current = self.owner.id
        while current != source.id:
            node = self.graph.nodes.get(current)
            if node is not None:
                steps.append(node)
            current = parent[current]
        return steps[::-1]

    def tasks(self, relation: Node) -> list[str]:
        out = []
        for edge in self.graph.in_edges(relation.id, 'feeds'):
            node = self.graph.nodes.get(edge.source)
            if node is not None and node.kind not in _RELATIONS and node.kind != 'column':
                out.append(f'{node.attrs.get("operator") or node.kind} {self.graph.label(node)}')
        return sorted(out)

    def step(self, relation: Node) -> str:
        label = self.graph.label(relation)
        file = relation.path if relation.path else None
        if file is None:
            for edge in self.graph.in_edges(relation.id, 'feeds'):
                task = self.graph.nodes.get(edge.source)
                if task is not None and task.attrs.get('sql_path'):
                    file = str(task.attrs['sql_path'])
                    break
        return f'{file} ({label})' if file else label

    def dimension(self, key: str, column: str) -> dict[str, Any]:
        source = self.graph.node_for_relation(key)
        if source is None:
            return {'source': key, 'loader': None, 'steps': [], 'filters': []}
        own = next((c for c in self.graph.columns_of(source.id) if c.name.lower() == column.lower()), None)
        chain: list[Node] = []
        if own is not None:
            followed = self._closure([own.id], reads=False) & self.through
            if self.owner.id in followed:
                chain = self.chain(source, followed)
        if not chain:
            chain = self.chain(source, self.through)
        loader = '; '.join(self.tasks(source)) or None
        steps: list[str] = []
        filters: list[str] = []
        reference = f'{key}.{column}'.lower()
        for relation in chain:
            steps.extend(self.tasks(relation))
            steps.append(self.step(relation))
            for condition in relation.attrs.get('conditions') or []:
                if reference in str(condition).lower():
                    filters.append(f'{self.graph.label(relation)}: {condition}')
        return {'source': self.graph.label(source), 'loader': loader, 'steps': steps, 'filters': filters}


_RELATIONS = ('source', 'table', 'model', 'seed', 'snapshot', 'file')


def _lineage_reads(graph: Graph, relations: set[str]) -> set[tuple[str, str]]:
    """The columns that a filter, join or group-by of a relation upstream of the metric reads: the
    ``feeds`` edges the graph draws from a column to the relation that reads it."""
    reads: set[tuple[str, str]] = set()
    for relation in relations:
        for edge in graph.in_edges(relation, 'feeds'):
            node = graph.nodes.get(edge.source)
            if node is not None and node.kind == 'column':
                parent = graph.parent_of(node)
                if parent is not None and parent.relation:
                    reads.add((parent.relation, node.name.lower()))
    return reads


def _time_candidates(graph: Graph, owner: Node, top: exp.Select | None) -> list[str]:
    names = [c.name for c in graph.columns_of(owner.id)]
    keys: list[str] = []
    if top is not None:
        group = top.args.get('group')
        if group is not None:
            keys = [g.name.lower() for g in group.expressions if isinstance(g, exp.Column)]
            keys += [
                p.alias_or_name.lower() for p in top.expressions if p.unalias() in list(group.expressions)
            ]

    def rank(name: str) -> tuple[int, int, str]:
        lower = name.lower()
        temporal = 0 if _TIME_NAME.search(lower) else 1
        grain = 0 if lower in keys else 1
        suffix = 0 if lower.endswith(('_date', 'date', '_day')) or lower in ('date', 'day') else 1
        return (temporal, suffix, grain, lower)  # type: ignore[return-value]

    return sorted((n for n in names if _TIME_NAME.search(n.lower())), key=rank)


# The entry point


def _check(segments: int, depth: int, budget: float, max_rows: int) -> None:
    """Refuse a limit outside the range the search is built for, before any query runs."""
    if not 1 <= segments <= MAX_SEGMENTS:
        raise QueryError(f'segments is between 1 and {MAX_SEGMENTS}, not {segments}')
    if not 1 <= depth <= MAX_DEPTH:
        raise QueryError(f'depth is between 1 and {MAX_DEPTH}, not {depth}')
    if not 0 < budget <= MAX_BUDGET:
        raise QueryError(f'the time budget is above 0 and at most {MAX_BUDGET:g} seconds, not {budget:g}')
    if not 1 <= max_rows <= MAX_ROWS:
        raise QueryError(f'rows is between 1 and {MAX_ROWS}, not {max_rows}')


def whymoved(
    graph: Graph,
    root: Path,
    warehouse: str | Path | Engine,
    metric: Node | str,
    period_a: str | Period | None,
    period_b: str | Period | None,
    *,
    time_column: str | None = None,
    agg: str = 'sum',
    base_sql: str | None = None,
    base: str | None = None,
    max_rows: int = 10_000_000,
    segments: int = 5,
    depth: int = 3,
    budget: float = 10.0,
    settings: Settings | None = None,
) -> WhyMoved:
    """Why ``metric`` moved from ``period_a`` to ``period_b``, or, with ``base_sql`` (the SQL of the
    metric's model at ``base``), from that definition to the current one on the same data.

    Runs read-only in verify's sandbox. Raises :class:`~konstruct.analysis.query.QueryError` when the
    metric is not built by SQL verify can rerun, is not a sum of rows (a ``MIN``, a median, a
    distinct count), or the periods do not fit the data."""
    started = time.perf_counter()
    _check(segments, depth, budget, max_rows)
    node = resolve_one(graph, metric) if isinstance(metric, str) else metric
    if node.kind != 'column':
        raise QueryError(
            f'{graph.label(node)} is a {node.kind}; whymoved takes a column such as orders.amount'
        )
    if agg not in ('sum', 'avg', 'count'):
        raise QueryError(f'--agg is sum, avg or count, not {agg!r}')
    owner = graph.parent_of(node)
    found = {c.node.relation: c for c in candidates(graph, root) if c.node.relation}
    candidate = found.get(owner.relation) if owner is not None and owner.relation else None
    if candidate is None or owner is None:
        raise QueryError(not_rerun(graph, owner, node))
    first = parse_period(period_a) if isinstance(period_a, str) else period_a
    second = parse_period(period_b) if isinstance(period_b, str) else period_b
    if base_sql is None and (first is None or second is None):
        raise QueryError('give both periods with --from and --to, or a commit with --base')
    if first is not None and second is not None and _overlap(first, second):
        raise QueryError(f'the periods {first} and {second} overlap; a row belongs to one')
    explainer = Explainer(graph)
    explanation = explainer.explain(node)
    engine = engine_for(warehouse)
    result = WhyMoved(
        node.id,
        graph.label(node),
        engine.label,
        'base' if base_sql is not None else str(first),
        'head' if base_sql is not None else str(second),
        None,
        expression=explanation.expression,
        composed=explanation.composed,
        base=base,
    )
    run = _Run(graph, engine, found, max_rows, sensitive_columns(graph, settings))
    try:
        _analyse(
            run,
            graph,
            root,
            candidate,
            owner,
            node,
            result,
            first,
            second,
            time_column,
            agg,
            base_sql,
            segments,
            depth,
            budget,
        )
    except _Unsupported as error:
        raise QueryError(f'the movement of {result.label} cannot be traced: the SQL uses {error}') from error
    except SqlglotError as error:
        raise QueryError(
            f'cannot analyse the SQL behind {result.label}: {str(error).splitlines()[0]}'
        ) from error
    finally:
        engine.close()
    result.notes = [*run.notes, *result.notes]
    result.seconds = time.perf_counter() - started
    return result


def _analyse(
    run: _Run,
    graph: Graph,
    root: Path,
    candidate: Candidate,
    owner: Node,
    node: Node,
    result: WhyMoved,
    first: Period | None,
    second: Period | None,
    time_column: str | None,
    agg: str,
    base_sql: str | None,
    segments: int,
    depth: int,
    budget: float,
) -> None:
    engine = run.engine
    dialect = engine.dialect
    comparing = base_sql is not None
    versions = [candidate]
    if base_sql is not None:
        before = Candidate(candidate.node, base_sql, candidate.default_catalog, candidate.default_schema)
        versions = [before, candidate]
    dated = first is not None or second is not None
    run.periods = dated
    time_name = _pick_time(graph, owner, run, candidate, time_column) if dated else None
    if time_name is None and dated:
        raise QueryError(
            f'cannot tell which column of {graph.label(owner)} dates its rows; name one with --time COLUMN'
        )
    origin = None
    if not comparing and time_name is not None:
        origin = _time_origin(graph, owner, time_name)
    window = (
        (origin[0], origin[1], [p for p in (first, second) if p is not None]) if origin is not None else None
    )
    measures = [run.prepare(version, node.name, agg, time_name, window) for version in versions]
    if comparing and measures[0].formula != measures[1].formula:
        raise QueryError(
            f'the two definitions of {result.label} compute it from their sums differently '
            f'({_infix(measures[0])} then, {_infix(measures[1])} now), so the change cannot be split over '
            'rows: --base compares definitions that add up different rows (a changed filter, join or '
            'source), not a changed formula'
        )
    result.time = time_name
    pipeline = _Pipeline(graph, root, node, owner)
    lineage = _lineage_reads(graph, pipeline.relations())
    keys = set(run.sources)
    scratch = {v.scratch.lower(): k for k, v in run.sources.items()}
    skip = {
        (key, column.name.lower())
        for key in keys
        for column in _columns_of(graph, key)
        if column.id in run.sensitive
    }
    for measure in measures:
        skip |= _measured(measure.select, scratch)
    exposed = run.profile(keys, lineage, skip)
    factors = len(measures[0].factors)
    if comparing:
        # Both definitions over the same rows: the one period given, or all the data.
        period = first or second
        entries: list[list[tuple[int, Period | None]]] = [[(0, period)], [(1, period)]]
        periods: list[Period | None] | None = None
        if period is not None:
            result.notes.append(f'limited to the rows dated {period}')
    else:
        # One definition over two periods, read once: each row is marked by the period it falls in.
        entries = [[(0, first), (1, second)]]
        periods = [first, second]
    for _ in range(MAX_DIMENSIONS + 1):
        rewriters: list[_FactRewriter] = []
        sides: list[Side] = []
        for measure, entry in zip(measures, entries, strict=True):
            rewriter = _FactRewriter(
                {v.scratch.lower(): k for k, v in run.sources.items()}, _row_id(dialect), dialect, exposed
            )
            rewritten = rewriter.rows(measure.select.copy(), relaxed=False)
            rewriters.append(rewriter)
            sides.append((rewritten.query, rewriter, entry))
        carried = [set(r.dimension_at.values()) for r in rewriters]
        # A column only one definition reads has no value in the other's rows: it splits nothing.
        dimensions = sorted(set.intersection(*carried))
        names, rows = engine.run(_cell_query(sides, dimensions, factors, dialect, MAX_CELLS + 1))
        if len(rows) <= MAX_CELLS or not dimensions:
            break
        # Too many cells for the search: drop the dimension of the most distinct values until the
        # columns left could not make more than a few times what can be searched, and again.
        while exposed:
            key, name = max(
                ((k, n) for k, ns in exposed.items() for n in ns),
                key=lambda pair: (run.distinct.get(pair, 0), pair),
            )
            exposed[key].remove(name)
            if not exposed[key]:
                del exposed[key]
            bound = 1
            for pair in ((k, n) for k, ns in exposed.items() for n in ns):
                bound *= max(1, run.distinct.get(pair, 1))
            if bound <= 10 * MAX_CELLS:
                break
    else:
        raise QueryError(f'{len(rows)} cells are more than can be searched; narrow the periods')
    only_one = sorted(set.union(*carried) - set(dimensions))
    if only_one:
        result.notes.append(
            f'{CHANGED_READS}: '
            + ', '.join(_dimension_label(run, t, rewriters) for t in only_one)
            + ' (a filter or join only one of them has). A column only one definition reads splits '
            'nothing in the other, so the segments are correlated with the change, not its cause'
        )
    columns = list(zip(*rows, strict=True)) if rows else [() for _ in names]
    at = {n: i for i, n in enumerate(names)}
    labels = [_dimension_label(run, t, rewriters) for t in dimensions]
    values = [(label, list(columns[at[f'd{j}']])) for j, label in enumerate(labels)]
    a = [list(columns[at[f'a{i}']]) for i in range(factors)]
    b = [list(columns[at[f'b{i}']]) for i in range(factors)]
    counts = [list(columns[at[n]]) for n in ('rows_a', 'rows_b', 'nulls_a', 'nulls_b', 'days_a')]
    last = [list(columns[at[n]]) for n in ('last_a', 'last_b', 'first_a')]
    paths = []
    for (key, column, _), label in zip(dimensions, labels, strict=True):
        info = pipeline.dimension(key, column)
        paths.append((label, info['source'], column, info['loader'], info['steps'], info['filters']))
    # What the rows say about themselves means nothing for two definitions over the same rows, nor for
    # rows that are only the first of a table that had more.
    truncated = any(source.truncated for source in run.sources.values())
    sayable = not comparing and not truncated
    facts: list[tuple[str, str]] = []
    if sayable:
        facts += _source_facts(run, second, origin, result)
        if periods is not None:
            facts += _fan_out(run, sides[0][0].sql(dialect=dialect), rewriters[0], periods, dialect, result)
    try:
        core = _why_moved(
            result.label,
            measures[-1].formula,
            values,
            a,
            b,
            counts,
            last,
            paths,
            facts,
            (segments, depth, 0.9, int(budget * 1000), 2, sayable),
        )
    except ValueError as error:
        raise QueryError(f'{result.label}: {error}') from error
    _fill(result, core, measures[-1], dimensions, len(rows), rewriters, run, labels)
    result.rows_a = round(sum(x or 0 for x in counts[0]))
    result.rows_b = round(sum(x or 0 for x in counts[1]))


def _dimension_label(run: _Run, triple: tuple[str, str, int], rewriters: list[_FactRewriter]) -> str:
    """``source.column``, with the instance of a source that is read more than once."""
    key, column, occurrence = triple
    label = f'{run._label(key)}.{column}'
    many = any(r.seen.get(key, 0) > 1 for r in rewriters)
    if not many:
        return label
    alias = next((r.aliases[(key, occurrence)] for r in rewriters if (key, occurrence) in r.aliases), None)
    return f'{label} (as {alias})' if alias else f'{label} (instance {occurrence + 1})'


def _infix(measure: _Measure) -> str:
    """The formula over the sums as written, for a message."""
    stack: list[str] = []
    for kind, value in measure.formula:
        if kind == 'var':
            stack.append(measure.factors[int(value)])
        elif kind == 'const':
            stack.append(f'{value:g}')
        else:
            right, left = stack.pop(), stack.pop()
            stack.append(f'({left} {kind} {right})')
    return stack[0] if stack else ''


def _fill(
    result: WhyMoved,
    core: dict[str, Any],
    measure: _Measure,
    dimensions: list[tuple[str, str, int]],
    cells: int,
    rewriters: list[_FactRewriter],
    run: _Run,
    labels: list[str],
) -> None:
    result.value_a, result.value_b, result.change = core['value_a'], core['value_b'], core['change']
    result.method = core['method']
    result.method_text = _method_text(core)
    result.factors = [
        Factor(text, core['total_a'][i], core['total_b'][i], core['factor_effects'][i])
        for i, text in enumerate(measure.factors)
    ]
    result.rate_effect, result.mix_effect = core['rate_effect'], core['mix_effect']
    result.explained, result.residual, result.closure_error = (
        core['explained'],
        core['residual'],
        core['closure_error'],
    )
    result.gross = core['gross']
    result.explained_share = core['explained_share'] if core['gross'] > 0 else None
    result.residual_up, result.residual_down = core['residual_up'], core['residual_down']
    result.cells = cells
    result.scored = core['scored']
    result.cut_short = core['cut_short']
    result.dimensions = list(labels)
    base = abs(result.value_a)
    ratio = core['ratio']
    for item in core['segments']:
        contribution = item['contribution']
        rate_a = rate_b = weight_a = weight_b = None
        if ratio is not None:
            numerator, denominator, scale = ratio
            fa, fb = item['factor_a'], item['factor_b']
            rate_a = scale * fa[numerator] / fa[denominator] if fa[denominator] else None
            rate_b = scale * fb[numerator] / fb[denominator] if fb[denominator] else None
            total_a, total_b = core['total_a'][denominator], core['total_b'][denominator]
            weight_a = fa[denominator] / total_a if total_a else None
            weight_b = fb[denominator] / total_b if total_b else None
        result.contributors.append(
            Contributor(
                [(c, v) for c, v in item['fixed']],
                contribution,
                contribution / base * 100 if base else None,
                contribution / result.change if result.change else None,
                item['factor_a'][0],
                item['factor_b'][0],
                round(item['rows_a']),
                round(item['rows_b']),
                item['purity'],
                item['paths'],
                item['filters'],
                item['facts'],
                rate_a,
                rate_b,
                weight_a,
                weight_b,
            )
        )
    if core['note']:
        result.notes.append(core['note'])
    if core['cut_short']:
        result.notes.append(
            'the search ran out of time, so the segments are the best found, not the best there are'
        )
    opaque = sorted({t for r in rewriters for t in r.opaque})
    if opaque:
        result.notes.append(
            "sources read through a step that groups (and is not the metric's own) are not dimensions: "
            + ', '.join(opaque)
        )
    if not result.dimensions:
        result.notes.append(
            'no source column has few enough values to split the rows by; the change is shown whole'
        )


def _method_text(core: dict[str, Any]) -> str:
    method = core['method']
    if method == 'additive':
        return "additive: the change is the sum of the segments' own changes"
    if method == 'rate_mix':
        return (
            'rate and mix: for each segment, its weight (share of the denominator) and its rate (numerator over '
            'denominator) in each period; its part of the change is the change of its rate at the mean weight '
            '(within the segment) plus the change of its weight at its mean rate against the mean ratio '
            '(between segments); the two are Shapley values of the two factors, so the parts add up to the change'
        )
    return (
        'Shapley values over the sums the formula is made of: each sum is credited with the change it causes, '
        'averaged over every order the sums move in, and its credit is shared among the segments by their '
        "share of that sum's own change; the parts add up to the change"
    )


def _columns_of(graph: Graph, key: str) -> list[Node]:
    relation = graph.node_for_relation(key)
    return graph.columns_of(relation.id) if relation is not None else []


def _pick_time(graph: Graph, owner: Node, run: _Run, candidate: Candidate, given: str | None) -> str | None:
    """The column of the metric's model that dates its rows: ``given``, or the one the model's grain
    and names point to (a group key that is a date first)."""
    names = {c.name.lower(): c.name for c in graph.columns_of(owner.id)}
    if given:
        found = names.get(given.split('.')[-1].lower())
        if found is None:
            raise QueryError(
                f'{given} is not a column of {graph.label(owner)}; it has {", ".join(names.values())}'
            )
        return found
    try:
        top = sqlglot.parse_one(candidate.sql, dialect=run.engine.read_dialect)
    except SqlglotError:
        top = None
    ranked = _time_candidates(graph, owner, top if isinstance(top, exp.Select) else None)
    return ranked[0] if ranked else None


def _reads_only_its_period(tree: exp.Expr, source: str, dates: set[str]) -> bool:
    """Whether a row of ``source`` is only ever read with the rows of its own period, so that copying
    the periods alone leaves the metric as it is. A window function (a row number, a LAG), QUALIFY,
    a LIMIT, and an aggregate or DISTINCT (also DISTINCT ON) whose grouping does not hold the date of
    ``source`` look at rows of other periods, or fold them in, and the source is then copied whole.
    ``dates`` are the names of the source's columns that date its rows; a column of that name from
    another table, or one a subquery renames, is not one."""
    if any(tree.find(kind) for kind in (exp.Window, exp.Qualify, exp.Limit, exp.Offset)):
        return False
    ctes = {c.alias_or_name.lower(): c.this for c in tree.find_all(exp.CTE)}
    visiting: set[int] = set()

    def items(select: exp.Select) -> list[exp.Expr]:
        first = select.args.get('from_') or select.args.get('from')
        found = [first.this] if first is not None and first.this is not None else []
        return found + [j.this for j in select.args.get('joins') or []]

    def scope(select: exp.Select) -> dict[str, set[str]]:
        """Each table of the select by its alias, with the names of its columns that date its rows."""
        out: dict[str, set[str]] = {}
        for item in items(select):
            if isinstance(item, exp.Table):
                inner = ctes.get(item.name.lower()) if not item.db else None
                out[item.alias_or_name.lower()] = (
                    set(dates)
                    if item.name == source
                    else carried(inner)
                    if isinstance(inner, exp.Select)
                    else set()
                )
            elif isinstance(item, exp.Subquery):
                inner = item.this
                out[item.alias_or_name.lower()] = carried(inner) if isinstance(inner, exp.Select) else set()
            elif item is not None:
                out[(getattr(item, 'alias_or_name', '') or '').lower()] = set()
        return out

    def is_date(column: exp.Expr, tables: dict[str, set[str]]) -> bool:
        if not isinstance(column, exp.Column):
            return False
        name = column.name.lower()
        if column.table:
            return name in tables.get(column.table.lower(), set())
        # Without a qualifier, only a select of one table says which table the column is of.
        return len(tables) == 1 and name in next(iter(tables.values()))

    def carried(select: exp.Select) -> set[str]:
        """The names of the select's output columns that are the source's date."""
        if id(select) in visiting:
            return set()
        visiting.add(id(select))
        try:
            tables = scope(select)
            names = set()
            for projection in select.expressions:
                inner = projection.this if isinstance(projection, exp.Alias) else projection
                if is_date(inner, tables):
                    names.add(projection.alias_or_name.lower())
            return names
        finally:
            visiting.discard(id(select))

    for select in tree.find_all(exp.Select):
        if not any(t.name == source for t in select.find_all(exp.Table)):
            continue
        group = select.args.get('group')
        distinct = select.args.get('distinct')
        aggregates = any(a.find(exp.AggFunc) for a in select.expressions)
        if group is None and not aggregates and not distinct:
            continue
        keys: list[exp.Expr] = []
        if group is not None:
            keys = list(group.expressions)
        elif distinct:
            on = distinct.args.get('on')
            keys = list(select.expressions) if on is None else list(getattr(on, 'expressions', None) or [on])
        tables = scope(select)
        resolved = []
        for key in keys:
            if isinstance(key, exp.Literal) and key.is_int and 0 < int(key.name) <= len(select.expressions):
                key = select.expressions[int(key.name) - 1]
            resolved.append(key.this if isinstance(key, exp.Alias) else key)
        if not any(is_date(k, tables) for k in resolved):
            return False
    return True


def _time_origin(graph: Graph, owner: Node, time_name: str) -> tuple[str, str] | None:
    """The source column the model's time column is, when each step on the way only passes it on
    (a bare column reference): ``(source, column)``. A date that is computed (cast, truncated,
    aggregated) is not one source column, and so is none."""
    column: Node | None = next(
        (c for c in graph.columns_of(owner.id) if c.name.lower() == time_name.lower()), None
    )
    for _ in range(MAX_DEPTH_OF_LINEAGE):
        if column is None:
            return None
        expression = recorded(column)
        if expression is None:
            relation = graph.parent_of(column)
            return (relation.relation, column.name) if relation is not None and relation.relation else None
        try:
            tree = sqlglot.parse_one(expression)
        except SqlglotError:
            return None
        edges = graph.out_edges(column.id, 'derived_from')
        if not isinstance(tree, exp.Column) or len(edges) != 1:
            return None
        column = graph.nodes.get(edges[0].target)
    return None


def _source_facts(
    run: _Run,
    second: Period | None,
    origin: tuple[str, str] | None,
    result: WhyMoved,
) -> list[tuple[str, str]]:
    """The fact that holds for every segment of a source: its date column, the one the metric's time
    column is, ends before the second period does. Only for a source read whole (or whole for the
    periods), and never for another date column of it (a birth date, the end of a validity)."""
    facts: list[tuple[str, str]] = []
    if second is None or origin is None or origin[0] not in run.sources:
        return facts
    source = run.sources[origin[0]]
    if source.truncated:
        return facts
    _, rows = run.engine.run(f'SELECT CAST(MAX({quote(origin[1])}) AS VARCHAR) FROM {source.scratch}')
    latest = rows[0][0] if rows else None
    if latest is not None and str(latest)[:10] < second.end.isoformat():
        label = run._label(origin[0])
        facts.append((label, f'the latest {origin[1]} in {label} is {latest}, before the end of {second}'))
        result.facts.append(facts[-1][1])
    return facts


def _fan_out(
    run: _Run,
    inner: str,
    rewriter: _FactRewriter,
    periods: Sequence[Period | None],
    dialect: str,
    result: WhyMoved,
) -> list[tuple[str, str]]:
    """Whether a join repeats the rows of the leftmost table more in the second period than in the
    first: the rows of the metric over the distinct rows of that table."""
    if rewriter.first is None or any(p is None for p in periods):
        return []
    marker = _marker([(0, periods[0]), (1, periods[1])], exp.column('__kp_t')).sql(dialect=dialect)
    rid = f'__kp_r{rewriter.first}'
    sql = (
        f'SELECT p, COUNT(*), COUNT(DISTINCT rid) FROM (SELECT {marker} AS p, {rid} AS rid FROM ({inner}) AS q) AS u '
        'WHERE p IS NOT NULL GROUP BY p ORDER BY p'
    )
    try:
        _, rows = run.engine.run(sql)
    except Exception:  # a warehouse that cannot count the distinct row ids this way
        return []
    ratios = {int(p): (int(n) / int(d) if d else 1.0) for p, n, d in rows}
    if 0 in ratios and 1 in ratios and ratios[1] > ratios[0] * 1.02:
        label = run._label(rewriter.instances[rewriter.first])
        text = f'a join repeats each {label} row {ratios[1]:.2f} times, from {ratios[0]:.2f}: keys fan out'
        result.facts.append(text)
        return [(label, text)]
    return []


__all__ = ['Contributor', 'Factor', 'Period', 'WhyMoved', 'parse_period', 'show_value', 'whymoved']

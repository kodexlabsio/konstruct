"""The definition atlas: how a metric is defined here, read as structure so it can be compared with
how other public data projects define the same metric.

A definition is not kept as SQL. It is read into the features that tell one definition of a metric
from another: the aggregation (a sum, a count, a distinct count, a ratio of two aggregates), what
the numerator and the denominator count, the conditions the rows are restricted by (each in a
normalised form, with its column named by its words and its literal values), how a NULL is handled,
the grain and the joins on the route, and the fingerprint of the formula with its source columns
renamed to the words of their names (:mod:`konstruct.analysis.identity`), so two projects that sum
an amount alike share a fingerprint whatever their tables are called.

The two languages divide the work at the SQL parser. This module, in Python because sqlglot is,
reads a definition into features, for the contributor script that gathers the atlas
(``.kodex/scripts/build_atlas.py``) and for a project's own metrics alike, so both are read the same
way. Everything after that, which is matching a name to a concept, clustering definitions into
variants and comparing them, is the Rust core (``src/atlas/``), which :func:`benchmark` asks.
"""

from __future__ import annotations

import functools
import stat
from collections.abc import Iterable, Iterator
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import sqlglot
from sqlglot import exp

from konstruct import _core
from konstruct.analysis.identity import Formulas
from konstruct.core.sql import PARSE_ERRORS

if TYPE_CHECKING:
    from konstruct.analysis.conflicts import Route
    from konstruct.core.graph import Graph
    from konstruct.interfaces.layout import Style
    from konstruct.interfaces.project import Project
    from konstruct.semantics.world import Metric

__all__ = [
    'ATLAS_FILE',
    'FORMAT_VERSION',
    'NOT_DEFINED',
    'AtlasError',
    'Benchmark',
    'Difference',
    'Matched',
    'Nearest',
    'Variant',
    'Yours',
    'benchmark',
    'definitions',
    'features',
    'load',
]

FORMAT_VERSION = 1
"""The version of the JSON ``konstruct benchmark --json`` writes."""

NOT_DEFINED = frozenset({'entity count', 'flag'})
"""The sources of a metric that are Konstruct's own proposals for what every entity or every flag
has, which no project defined: they are neither read into the atlas nor benchmarked."""

ATLAS_FILE = 'atlas.json.gz'
"""The atlas as shipped in the package (:mod:`konstruct.semantics.atlas`)."""

_MAX_OPERANDS = 4
_MAX_PREDICATES = 12
_AGGREGATES: dict[type[exp.Expr], str] = {
    exp.Sum: 'sum',
    exp.Count: 'count',
    exp.Avg: 'avg',
    exp.Min: 'min',
    exp.Max: 'max',
    exp.Median: 'median',
    exp.ApproxDistinct: 'count_distinct',
    exp.CountIf: 'count_if',
}
_COMPARISONS: dict[type[exp.Expr], tuple[str, str]] = {
    exp.EQ: ('=', '='),
    exp.NEQ: ('!=', '!='),
    exp.GT: ('>', '<'),
    exp.GTE: ('>=', '<='),
    exp.LT: ('<', '>'),
    exp.LTE: ('<=', '>='),
}
_NULLING = (exp.Coalesce, exp.Nullif)
_WRAPPERS = (exp.Paren, exp.Cast, exp.TryCast, exp.Round, exp.Abs, exp.Coalesce, exp.Neg)


def words(name: str) -> str:
    """The words of a column or metric name as search by meaning reads them (abbreviations
    expanded, singular), in order of spelling, joined by underscores: ``payment_amt`` and
    ``PaymentAmount`` give ``payment_amount``."""
    found: list[str] = []
    for word in _core.terms(name):
        if word not in found:
            found.append(word)
    return '_'.join(found) or name.lower()


def _column_label(column: exp.Column) -> str:
    return words(column.name)


def _literal(node: exp.Expr) -> str | None:
    """A constant's value, lower case, or None when ``node`` is not one."""
    if isinstance(node, exp.Literal):
        return str(node.this).lower()
    if isinstance(node, exp.Boolean):
        return 'true' if node.this else 'false'
    if isinstance(node, exp.Null):
        return 'null'
    if isinstance(node, exp.Neg) and isinstance(node.this, exp.Literal):
        return f'-{node.this.this}'
    return None


def _subject(node: exp.Expr) -> exp.Column | None:
    """The one column a test is of, looking through a cast and the case of a string."""
    while isinstance(node, (exp.Cast, exp.TryCast, exp.Lower, exp.Upper, exp.Trim, exp.Paren)):
        node = node.this
    return node if isinstance(node, exp.Column) else None


def _conjuncts(node: exp.Expr) -> Iterator[exp.Expr]:
    while isinstance(node, exp.Paren):
        node = node.this
    if isinstance(node, exp.And):
        yield from _conjuncts(node.this)
        yield from _conjuncts(node.expression)
    else:
        yield node


def _values(items: Iterable[exp.Expr]) -> list[str] | None:
    found = [_literal(i) for i in items]
    return sorted(v for v in found if v is not None) if all(v is not None for v in found) else None


def predicate(node: exp.Expr) -> str:
    """One condition in the form that is equal for any that keeps the same rows of a column:
    ``status != canceled``, ``status not in (paused, pending)``, ``deleted_at is null``. A column
    is named by its words, a value by its text in lower case; a condition of another shape is
    ``other(columns)``."""
    negated = False
    while isinstance(node, (exp.Not, exp.Paren)):
        negated ^= isinstance(node, exp.Not)
        node = node.this
    if isinstance(node, exp.Is):
        column, other = _subject(node.this), node.expression
        if column is not None and isinstance(other, exp.Null):
            return f'{_column_label(column)} is {"not " if negated else ""}null'
    if isinstance(node, exp.In) and node.args.get('expressions'):
        column, found = _subject(node.this), _values(node.expressions)
        if column is not None and found is not None:
            return f'{_column_label(column)} {"not in" if negated else "in"} ({", ".join(found)})'
    if isinstance(node, tuple(_COMPARISONS)):
        kind = type(node)
        left, right = node.this, node.expression
        column, value = _subject(left), _literal(right)
        symbol = _COMPARISONS[kind][0]
        if column is None or value is None:
            column, value = _subject(right), _literal(left)
            symbol = _COMPARISONS[kind][1]
        if column is not None and value is not None:
            if negated:
                symbol = {'=': '!=', '!=': '=', '>': '<=', '>=': '<', '<': '>=', '<=': '>'}[symbol]
            return f'{_column_label(column)} {symbol} {value}'
    if isinstance(node, (exp.Like, exp.ILike)):
        column, value = _subject(node.this), _literal(node.expression)
        if column is not None and value is not None:
            return f'{_column_label(column)} {"not like" if negated else "like"} {value}'
    if isinstance(node, exp.Between):
        column = _subject(node.this)
        low, high = _literal(node.args['low']), _literal(node.args['high'])
        if column is not None and low is not None and high is not None:
            return f'{_column_label(column)} {"not between" if negated else "between"} {low} and {high}'
    if isinstance(node, exp.Column):
        return f'{_column_label(node)} = {"false" if negated else "true"}'
    columns = sorted({_column_label(c) for c in node.find_all(exp.Column)})
    return f'{"not " if negated else ""}other({", ".join(columns)})'


def predicates(condition: exp.Expr, prefix: str = '') -> list[str]:
    """The conjuncts of ``condition`` as :func:`predicate` words them, each after ``prefix``."""
    return [f'{prefix}{predicate(part)}' for part in _conjuncts(condition)]


def _aggregates(tree: exp.Expr) -> list[exp.AggFunc]:
    """The outermost aggregates of ``tree``, in the order they are written."""
    found: list[exp.AggFunc] = []

    def walk(node: exp.Expr) -> None:
        if isinstance(node, exp.AggFunc):
            found.append(node)
            return
        for child in node.iter_expressions():
            walk(child)

    walk(tree)
    return found


def _shape(node: exp.AggFunc) -> tuple[str, bool]:
    """An aggregate's name, with ``count_distinct`` for a count of distinct values, and whether it
    reads distinct values."""
    name = next((v for k, v in _AGGREGATES.items() if isinstance(node, k)), 'other')
    inner = node.this
    if isinstance(inner, exp.Distinct):
        return (f'{name}_distinct' if name != 'count' else 'count_distinct'), True
    if name == 'count_distinct':
        return name, True
    return name, False


def _operands(node: exp.AggFunc) -> str:
    """The words of the columns an aggregate reads, outside its conditions."""
    skip: set[int] = set()
    for case in node.find_all(exp.Case):
        for item in case.args.get('ifs') or []:
            skip.update(id(c) for c in item.this.find_all(exp.Column))
    for part in node.find_all(exp.If):
        skip.update(id(c) for c in part.this.find_all(exp.Column))
    found = sorted({_column_label(c) for c in node.find_all(exp.Column) if id(c) not in skip})
    if not found:
        return '*'
    return '+'.join(found[:_MAX_OPERANDS])


def _inside(node: exp.AggFunc, prefix: str) -> list[str]:
    """The conditions inside an aggregate that keep a value for some rows only: ``CASE WHEN``,
    ``IF``, ``COUNT_IF`` and ``FILTER (WHERE ...)``."""
    found: list[str] = []
    for case in node.find_all(exp.Case):
        found += [p for item in case.args.get('ifs') or [] for p in predicates(item.this, prefix)]
    for part in node.find_all(exp.If):
        found += predicates(part.this, prefix)
    if isinstance(node, exp.CountIf):
        found += predicates(node.this, prefix)
    outer = node.parent
    if isinstance(outer, exp.Filter) and isinstance(outer.expression, exp.Where):
        found += predicates(outer.expression.this, prefix)
    return found


def _ratio(tree: exp.Expr) -> tuple[exp.Expr, exp.Expr] | None:
    """The numerator and the denominator of the first division of one aggregate by another."""
    for node in tree.find_all(exp.Div, exp.SafeDivide):
        if _aggregates(node.this) and _aggregates(node.expression):
            return node.this, node.expression
    return None


def _nulls(tree: exp.Expr, ratio: tuple[exp.Expr, exp.Expr] | None) -> list[str]:
    """How NULL is handled: a ``COALESCE`` or ``IFNULL`` somewhere, a ``NULLIF`` of the divisor
    or elsewhere, and a division that guards its divisor."""
    found: set[str] = set()
    if tree.find(exp.Coalesce):
        found.add('coalesce')
    if tree.find(exp.Nullif):
        found.add('nullif')
    if tree.find(exp.SafeDivide):
        found.add('safe_divide')
    if ratio is not None and (ratio[1].find(exp.Nullif) or isinstance(ratio[1], (exp.If, exp.Case))):
        found.add('safe_divide')
    return sorted(found)


def _abstract(tree: exp.Expr) -> exp.Expr:
    """``tree`` with each column named by its words alone, so a formula is the same wherever its
    source tables are called something else."""

    def rename(node: exp.Expr) -> exp.Expr:
        if isinstance(node, exp.Column):
            return exp.column(_column_label(node))
        return node

    return tree.transform(rename)


def _grain(entity: str | None) -> list[str] | None:
    """The grain Konstruct infers for a metric, as the words of the entity it is one row per, or
    None when it infers none: an unknown grain is not the grain of nothing."""
    if not entity:
        return None
    drop = {'id', 'key', 'uuid', 'pk', 'sk'}
    return sorted({w for w in words(entity).split('_') if w not in drop}) or None


def features(
    formula: str | None,
    *,
    name: str,
    source: str = '',
    filters: Iterable[tuple[str, exp.Expr]] = (),
    joins: Iterable[str] = (),
    grain: list[str] | None = None,
    dialect: str | None = None,
    formulas: Formulas | None = None,
) -> dict[str, Any] | None:
    """The features of one definition: ``formula`` over source columns, with the conditions on its
    route (each a clause and a syntax tree, as :class:`konstruct.analysis.conflicts.Route` has
    them), the kinds of its joins and its grain (None when unknown). None when the formula does not
    parse.

    ``a`` is the aggregation (``sum``, ``count``, ``count_distinct``, ``avg``, ``ratio``, ``none``
    for a value of no aggregate, ``compound`` for several that are not a ratio), ``num`` and
    ``den`` those of a ratio's parts (``num`` alone otherwise) with ``no`` and ``do`` the words of
    the columns each reads, ``x`` whether it counts distinct values, ``f`` its conditions (a
    ratio's own are marked ``num:`` and ``den:``), ``z`` how NULL is handled, ``g`` its grain (null
    when unknown), ``j`` its joins, ``i`` the fingerprint of its formula under its filters and ``v`` of the formula
    alone."""
    if not formula:
        return None
    try:
        tree = sqlglot.parse_one(formula, read=dialect)
    except PARSE_ERRORS:
        return None
    route = sorted(
        {
            p
            for clause, tree in filters
            for p in predicates(tree, '' if clause == 'WHERE' else f'{clause.lower()} ')
        }
    )[:_MAX_PREDICATES]
    ratio = _ratio(tree)
    record: dict[str, Any] = {'n': name, 's': source}
    conditions = list(route)
    distinct = False
    if ratio is not None:
        top, bottom = _aggregates(ratio[0]), _aggregates(ratio[1])
        (num, d1), (den, d2) = _shape(top[0]), _shape(bottom[0])
        distinct = d1 or d2
        record.update(a='ratio', num=num, den=den, no=_operands(top[0]), do=_operands(bottom[0]))
        conditions += [p for a in top for p in _inside(a, 'num: ')]
        conditions += [p for a in bottom for p in _inside(a, 'den: ')]
    else:
        found = _aggregates(tree)
        if not found:
            record.update(a='none')
        else:
            shapes = [_shape(a) for a in found]
            distinct = any(d for _, d in shapes)
            if len(found) == 1:
                record.update(a=shapes[0][0], num=shapes[0][0], no=_operands(found[0]))
            else:
                record.update(a='compound', num='+'.join(sorted({s for s, _ in shapes})))
                record['no'] = '+'.join(sorted({_operands(a) for a in found}))[:80]
            conditions += [p for a in found for p in _inside(a, '')]
    record['x'] = distinct
    record['f'] = sorted(set(conditions))[:_MAX_PREDICATES]
    record['z'] = _nulls(tree, ratio)
    record['g'] = grain
    record['j'] = sorted(joins)[:_MAX_PREDICATES]
    formulas = formulas or Formulas(dialect=dialect, fixed_key=True)
    try:
        abstract = _abstract(tree)
        value = formulas.add(abstract)
        kept = formulas.add(abstract, context=route)
        record['v'], record['i'] = (f[:16] for f in formulas.fingerprints([value, kept]))
    except ValueError:
        record['v'] = record['i'] = ''
    return record


def _roots(graph: Graph, ids: list[str]) -> list[str]:
    """The columns of ``ids`` that no other of them lies upstream of: where the metric is defined,
    not the copies of it that later models take. Reading the copies instead compares a filter that
    only a downstream report adds."""
    held = set(ids)
    roots = []
    for one in ids:
        seen, stack, below = {one}, [one], False
        while stack and not below:
            for edge in graph.out_edges(stack.pop(), 'derived_from'):
                if edge.target in held and edge.target != one:
                    below = True
                    break
                if edge.target not in seen:
                    seen.add(edge.target)
                    stack.append(edge.target)
        if not below:
            roots.append(one)
    return roots


def definitions(graph: Graph, metrics: Iterable[Metric], *, per_metric: int = 3) -> Iterator[dict[str, Any]]:
    """The features of each of ``metrics`` defined in ``graph``: one for each distinct definition
    among its root columns (at most ``per_metric``), as :func:`features` reads them, with ``col``
    the label of the column it was read from. A dimension, a row-level column or a metric that
    nothing defines is left out: the atlas holds aggregated measures."""
    from konstruct.analysis.conflicts import routes

    dialect = graph.meta.get('dialect')
    dialect = dialect if isinstance(dialect, str) else None
    route = routes(graph)
    formulas = Formulas(dialect=dialect, fixed_key=True)
    for metric in metrics:
        if metric.source in NOT_DEFINED:
            continue
        ids = [c.id for c in metric.columns if c.id and c.id in graph.nodes]
        labels = {c.id: c.column for c in metric.columns}
        grain = _grain(metric.entity)
        seen: set[tuple[Any, ...]] = set()
        sources: list[tuple[str | None, str | None, Route | None]] = []
        for one in _roots(graph, ids)[:per_metric]:
            reached = route(graph.nodes[one])
            sources.append((reached.side.composed, labels.get(one), reached))
        if not sources:
            sources.append((metric.formula, None, None))
        for formula, label, path in sources:
            found = features(
                formula,
                name=metric.name,
                source=metric.source,
                filters=path.filters if path else (),
                joins=path.joins if path else (),
                grain=grain,
                dialect=dialect,
                formulas=formulas,
            )
            if found is None or found['a'] == 'none':
                continue
            key = (found['i'], tuple(found['f']), found['a'])
            if key not in seen:
                seen.add(key)
                if label:
                    found['col'] = label
                yield found


PACKAGED = Path(__file__).resolve().parents[1] / 'semantics' / 'atlas' / ATLAS_FILE


MAX_BYTES = 4 << 20
"""The largest atlas file read: the shipped one is under a megabyte."""


class AtlasError(Exception):
    """The atlas cannot be read: it is missing, is not a file of the atlas's shape, or is of a
    later format than this Konstruct reads."""


@functools.cache
def _packaged() -> bytes:
    try:
        return PACKAGED.read_bytes()
    except OSError as error:
        raise AtlasError(f'the definition atlas is missing from this installation ({PACKAGED})') from error


def load(atlas: str | Path | bytes | None = None) -> bytes:
    """The atlas as the core reads it: the one shipped in the package, or the file ``atlas`` names
    (JSON, gzipped or not), or ``atlas`` itself when it is bytes."""
    if atlas is None:
        return _packaged()
    if isinstance(atlas, bytes):
        return atlas
    try:
        # A device or a pipe has no end, and opening a FIFO waits for a writer: look before opening.
        if not stat.S_ISREG(Path(atlas).stat().st_mode):
            raise AtlasError(f'the atlas {atlas} is not a regular file')
        with Path(atlas).open('rb') as handle:
            data = handle.read(MAX_BYTES + 1)
    except OSError as error:
        raise AtlasError(f'cannot read the atlas {atlas}: {error.strerror or error}') from error
    if len(data) > MAX_BYTES:
        raise AtlasError(f'the atlas {atlas} is larger than {MAX_BYTES >> 20} MiB')
    return data


@dataclass
class Difference:
    """One way a definition differs from the most common one, in the words conflicts use."""

    kind: str
    """``filter``, ``join``, ``aggregation``, ``formula`` or ``grain``."""
    detail: str
    """What differs."""
    side: str
    """``yours`` when only your definition has it, ``common`` when only the most common does."""
    facet: str | None = None
    """For a ``formula`` difference, ``denominator``, ``numerator``, ``distinct`` or ``nulls``."""
    condition: str | None = None
    """For a filter, the condition."""
    projects_with: int | None = None
    """For a filter, how many of the projects that define the metric have the condition."""
    projects_of: int | None = None
    """How many projects define the metric."""


@dataclass
class Variant:
    """One way the projects define a metric."""

    id: int
    projects: int
    """How many projects define it so."""
    share: float
    """That, of the projects that define the metric."""
    summary: str
    aggregation: str
    filters: list[str]
    examples: list[str]
    """Some of the projects, by URL."""


@dataclass
class Nearest:
    """A public project whose definition of the metric is near yours."""

    url: str
    licence: str
    commit: str
    directory: str
    name: str
    """What the project calls the metric."""
    summary: str
    similarity: float
    same_formula: bool
    """Whether the identity test finds its formula the same as yours."""

    @property
    def link(self) -> str:
        """The project's directory at the commit the atlas read."""
        inside = f'/{self.directory}' if self.directory else ''
        return f'{self.url}/tree/{self.commit}{inside}'


@dataclass
class Yours:
    """Where your definition stands."""

    summary: str
    variant: int | None
    """The variant it belongs to, or None when no project defines it so."""
    projects: int
    share: float
    identical_formula: bool
    """Whether a project's formula is the same as yours under the identity test."""
    unique_filters: list[str] = field(default_factory=list)
    """The conditions of yours that no project has."""


@dataclass
class Matched:
    """A metric of the project, matched to a concept of the atlas."""

    name: str
    concept: str
    matched_by: str
    """``exact``, ``head`` (the concept ends in the same word and its words are in the name) or
    ``similar`` (the same words in another order)."""
    projects: int
    """How many projects define the concept."""
    definitions: int
    variant_count: int
    yours: Yours
    variants: list[Variant]
    differences: list[Difference]
    nearest: list[Nearest]
    column: str | None = None
    """The column of the project that holds this definition, when the metric has several."""
    no_common: bool = False
    """True when no variant is the definition of at least 40% of the projects: there is no common
    definition to differ from, and none is told."""

    @property
    def common(self) -> Variant:
        """The most common variant."""
        return self.variants[0]

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data['differences'] = [{k: v for k, v in d.items() if v is not None} for d in data['differences']]
        for item, near in zip(data['nearest'], self.nearest, strict=True):
            item['link'] = near.link
        return data


@dataclass
class Benchmark:
    """The metrics of a project set against how the public projects in the atlas define them."""

    query: str | None
    """The metric asked for, or None for every one."""
    atlas: dict[str, Any]
    """What the atlas holds: when it was built, and its projects, concepts and definitions."""
    metrics: list[Matched] = field(default_factory=list)
    """The metrics the atlas has a concept for, in the project's order."""
    unmatched: list[str] = field(default_factory=list)
    """The metrics it has none for."""

    def text(self, style: Style | None = None) -> str:
        """The result as the CLI prints it: plain text, as ``str()`` gives, or drawn for a
        terminal with ``style``."""
        from konstruct.interfaces.render import benchmark_lines, show

        return show(benchmark_lines, self, style)

    def __str__(self) -> str:
        return self.text()

    def to_dict(self) -> dict[str, Any]:
        return {
            'format_version': FORMAT_VERSION,
            'query': self.query,
            'atlas': self.atlas,
            'metrics': [m.to_dict() for m in self.metrics],
            'unmatched': self.unmatched,
        }


def _matched(item: dict[str, Any]) -> Matched:
    return Matched(
        name=item['name'],
        concept=item['concept'],
        column=item.get('column'),
        no_common=item['no_common'],
        matched_by=item['matched_by'],
        projects=item['projects'],
        definitions=item['definitions'],
        variant_count=item['variant_count'],
        yours=Yours(**item['yours']),
        variants=[Variant(**v) for v in item['variants']],
        differences=[Difference(**d) for d in item['differences']],
        nearest=[Nearest(**n) for n in item['nearest']],
    )


def benchmark(
    project: Project, name: str | None = None, *, atlas: str | Path | bytes | None = None
) -> Benchmark:
    """The project's metrics (or the one ``name`` finds) against the atlas: for each that is a
    concept the atlas holds, the variants the public projects define it as, which one yours is,
    how it differs from the most common one and the nearest projects.

    Raises:
        AtlasError: The atlas cannot be read.
        konstruct.QueryError: ``name`` finds no metric.
    """
    import json

    found = project.metric(name).metrics
    graph = project.graph
    items: list[dict[str, Any]] = []
    defined: set[str] = set()
    for record in definitions(graph, found):
        metric = next(m for m in found if m.name == record['n'])
        defined.add(metric.name)
        items.append(
            {
                'name': metric.name,
                'names': [metric.name, *metric.synonyms],
                'column': record.pop('col', None),
                'definitions': [record],
            }
        )
    # A column is told apart only where a metric has several definitions.
    several = {n for n in defined if sum(i['name'] == n for i in items) > 1}
    for item in items:
        if item['name'] not in several:
            item['column'] = None
    data = load(atlas)
    try:
        answer = json.loads(_core.atlas_benchmark(data, json.dumps({'metrics': items})))
    except ValueError as error:
        raise AtlasError(str(error)) from error
    result = Benchmark(name, answer['atlas'])
    seen: set[tuple[str, str | None]] = set()
    for item in answer['metrics']:
        which = (item['name'], item.get('column'))
        if which in seen:
            continue
        seen.add(which)
        if item['matched']:
            result.metrics.append(_matched(item))
        elif item['name'] not in result.unmatched:
            result.unmatched.append(item['name'])
    matched = {m.name for m in result.metrics}
    result.unmatched = [n for n in result.unmatched if n not in matched]
    result.unmatched += [m.name for m in found if m.name not in defined and m.name not in result.unmatched]
    return result

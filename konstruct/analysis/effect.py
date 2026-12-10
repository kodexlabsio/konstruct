"""`konstruct verify --effect`: what each change in the release notes does on today's data.

A number moves when its definition changes or when its data does. For each formula or row change
in :mod:`konstruct.analysis.release_notes`, this module separates the first: it runs the changed
model's SQL as it was before the commit and as it was after, both on the same data, the warehouse
as it is now, so any difference is the definition's alone. dbt refs and macros are rendered as they
are now for both versions, so both read today's tables.

It runs the way :mod:`konstruct.analysis.verify` reruns models, through the same engines and
sandbox: each version must be a single query that only reads, the tables either version reads are
copied (up to a number of rows each) and both versions run on the copies. Nothing is written to
the warehouse. For each change it reports the rows each version returns, for a column the sum of
its values in each when they are numbers, and, where the relation has a key (a unique test, a
primary key), how many rows of the same key changed value and how many keys appeared or
disappeared.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from typing import TYPE_CHECKING, Any

from konstruct.analysis.diff import Context, file_at, run_git
from konstruct.analysis.release_notes import Change, ReleaseNotes
from konstruct.analysis.verify import Engine, defaults, engine_for, query_for, rewrite
from konstruct.core.graph import Graph, Node
from konstruct.core.sql import PLACEHOLDER
from konstruct.semantics.ontology import derive

if TYPE_CHECKING:
    from konstruct.semantics.ontology import Ontology

Output = tuple[list[str], list[tuple[Any, ...]]]


@dataclass
class ColumnEffect:
    """What one change does to one column of the model on today's data."""

    column: str
    """The column."""
    total_before: float | None = None
    """The sum of its values before the commit, when they are numbers."""
    total_after: float | None = None
    """The sum after."""
    matched: int | None = None
    """Rows of the same key in both versions, when the relation has a key."""
    changed: int | None = None
    """Of those, the rows whose value of the column differs."""
    only_before: int | None = None
    """For a formula change with no key to match rows by, the column's values only the version
    before the commit gives, counted with repeats."""
    only_after: int | None = None
    """The values only the version after the commit gives."""

    @property
    def moved(self) -> bool:
        """Whether the column's sum or any of its values changed."""
        return (
            bool(self.changed)
            or bool(self.only_before or self.only_after)
            or not _same(self.total_before, self.total_after)
        )

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)

    def text(self, key: list[str]) -> str | None:
        parts = []
        if self.total_before is not None and self.total_after is not None:
            parts.append(f'the sum of {self.column} {_move(self.total_before, self.total_after)}')
        if self.matched is not None:
            parts.append(
                f'{self.changed} of {_count(self.matched, "row")} with the same {", ".join(key)} change '
                f'{self.column}'
            )
        if self.only_before is not None and self.only_after is not None:
            if self.only_before or self.only_after:
                parts.append(
                    f'{_count(self.only_before, "value")} of {self.column} only before and '
                    f'{self.only_after} only after'
                )
            else:
                parts.append(f'the same values of {self.column} in both')
        return '; '.join(parts) or None


@dataclass
class Effect:
    """What one change does on today's data: the changed model's SQL before and after the commit,
    run on the same rows."""

    rows_before: int | None = None
    """Rows the model returns as it was before the commit."""
    rows_after: int | None = None
    """Rows it returns as it was after."""
    columns: list[ColumnEffect] = field(default_factory=list)
    """For a formula change, the changed column; for a change to the relation's joins, filters or
    grouping, every column in both versions other than the key."""
    every_column: bool = False
    """Whether every column was compared, for a change to the relation's joins, filters or
    grouping; then only the columns that moved are named in the summary."""
    key: list[str] = field(default_factory=list)
    """The key rows are matched by, when the relation has one."""
    gained: int | None = None
    """Keys only after the commit."""
    only_before: int | None = None
    """For a change to the rows of a relation with no key, the rows (over the columns both versions
    return) only the version before the commit gives, counted with repeats."""
    only_after: int | None = None
    """The rows only the version after the commit gives."""
    lost: int | None = None
    """Keys only before it."""
    sampled: bool = False
    """Whether a copy reached the row limit, so the result may be for a sample."""
    example: dict[str, Any] | None = None
    """One row the change moves: with a key, ``key`` (the key's values), the ``column`` compared
    and its value ``before`` and ``after`` (None on the side the key is missing from); with none,
    the ``row`` only one version returns and the ``side`` (``before`` or ``after``) it is on."""
    skipped: str | None = None
    """Why the effect could not be worked out, when it could not."""

    def to_dict(self) -> dict[str, Any]:
        return {**self.__dict__, 'columns': [c.to_dict() for c in self.columns]}

    def summary(self, data: str = "today's data") -> str:
        """The effect as one sentence, every number in it from the two runs. For a change to the
        rows, only the columns that moved are named. ``data`` says what the runs read."""
        if self.skipped:
            return f'effect on {data} not worked out: {self.skipped}'
        where = f'on what may be a sample of {data}' if self.sampled else f'on {data}'
        parts = []
        if self.rows_before != self.rows_after:
            parts.append(f'{_count(self.rows_before or 0, "row")} before and {self.rows_after} after')
        else:
            parts.append(f'{_count(self.rows_before or 0, "row")} in both')
        shown = [c for c in self.columns if c.moved] if self.every_column else self.columns
        parts += [t for t in (c.text(self.key) for c in shown) if t]
        if self.only_before is not None and self.only_after is not None:
            # With no key, rows cannot be matched: values that moved between rows leave every sum
            # as it was, so the rows themselves are compared.
            if self.only_before or self.only_after:
                parts.append(
                    f'{_count(self.only_before, "row")} only before and {self.only_after} only after'
                )
            else:
                parts.append('the same rows in both')
        elif self.every_column and not shown:
            parts.append('no column changes value')
        if self.gained or self.lost:
            parts.append(f'{self.gained} {", ".join(self.key)} appear and {self.lost} disappear')
        return f'{where}: ' + '; '.join(parts)


def _count(value: int, noun: str) -> str:
    return f'{value} {noun}' + ('' if value == 1 else 's')


def _move(before: float, after: float) -> str:
    if _same(before, after):
        return f'is {_number(before)} in both'
    if math.isnan(before) or math.isnan(after):
        return f'changes from {_number(before)} to {_number(after)}'
    if math.isinf(before) or math.isinf(after):
        # A change to or from infinity has a direction but no proportion.
        direction = 'rises' if after > before else 'falls'
        return f'{direction} from {_number(before)} to {_number(after)}'
    direction = 'rises' if after > before else 'falls'
    text = f'{direction} from {_number(before)} to {_number(after)}'
    if before:
        text += f' ({(after - before) / abs(before) * 100:+.1f}%)'
    return text


def _number(value: float) -> str:
    if math.isnan(value):
        return 'not a number (NaN)'
    if math.isinf(value):
        return 'infinity' if value > 0 else 'minus infinity'
    return f'{value:,.2f}' if not float(value).is_integer() else f'{int(value):,}'


def runnable(notes: ReleaseNotes) -> bool:
    """Whether ``notes`` hold a formula or row change, which :func:`effects` runs."""
    return any(c.kind in ('formula', 'rows') for c in notes.changes)


def effects(
    graph: Graph,
    root: Path,
    notes: ReleaseNotes,
    warehouse: str | Path | Engine,
    *,
    max_rows: int = 1_000_000,
    ontology: Ontology | None = None,
    between: tuple[str, str | None] | None = None,
) -> ReleaseNotes:
    """``notes`` with the effect of each formula and row change on today's data filled in. With
    no such change, no engine is opened. With ``between``, a base and a head commit (None for the
    working tree), each change is run as its file is at the two, as a pull request changes it,
    rather than either side of its own commit."""
    groups: dict[tuple[str, str, str], list[Change]] = {}
    for change in notes.changes:
        if change.kind in ('formula', 'rows'):
            groups.setdefault((change.commit.sha, change.path, change.relation or ''), []).append(change)
    if not groups:
        return notes
    top = Path(run_git(root, 'rev-parse', '--show-toplevel').strip())
    prefix = Path(root).resolve().relative_to(top.resolve())
    engine: Engine | None = None
    try:
        engine = engine_for(warehouse)
        notes.warehouse = engine.label
        runner = _Runner(graph, root, top, prefix, engine, max_rows, ontology or derive(graph))
        for group in groups.values():
            runner.run(group, between)
    finally:
        if engine is not None:
            engine.close()
    return notes


class _Runner:
    def __init__(
        self,
        graph: Graph,
        root: Path,
        top: Path,
        prefix: Path,
        engine: Engine,
        max_rows: int,
        ontology: Ontology,
    ) -> None:
        self.graph = graph
        self.top = top
        self.prefix = prefix
        self.engine = engine
        self.max_rows = max_rows
        self.context = Context(graph, root)
        self.keys: dict[str, list[str]] = {}
        for entity in ontology.entities:
            for key in entity.keys:
                relation, _, column = key.rpartition('.')
                self.keys.setdefault(relation, []).append(column)

    def _path(self, path: str) -> str:
        return (self.prefix / path).as_posix() if str(self.prefix) != '.' else path

    def run(self, changes: list[Change], between: tuple[str, str | None] | None = None) -> None:
        first = changes[0]
        relation = self._relation(first)
        before_ref, after_ref = between or (f'{first.commit.sha}^', first.commit.sha)
        try:
            if relation is None:
                raise LookupError(f'{first.relation} is not in the graph now')
            texts = [
                file_at(self.top, before_ref, self._path(first.previous_path or first.path)),
                file_at(self.top, after_ref, self._path(first.path)),
            ]
            before, after, sampled = self._outputs(relation, texts)
        except Exception as error:  # a version that will not run is reported, not fatal
            reason = (
                f'{type(error).__name__}: {str(error).strip().splitlines()[0][:160]}'
                if str(error)
                else type(error).__name__
            )
            for change in changes:
                change.effect = Effect(skipped=reason)
            return
        key = [k for k in self.keys.get(self.graph.label(relation), []) if k in before[0] and k in after[0]]
        for change in changes:
            change.effect = compare(change, before, after, key, sampled)

    def _relation(self, change: Change) -> Node | None:
        node = self.graph.nodes.get(change.node_id or '')
        if node is not None and node.kind == 'column':
            return self.graph.parent_of(node)
        if node is not None:
            return node
        return next(
            (n for n in self.graph.relations() if self.graph.label(n) == change.relation),
            None,
        )

    def _query(self, relation: Node, text: str | None) -> tuple[str, str | None, str | None]:
        return definition_query(self.context, relation, text)

    def _outputs(self, relation: Node, texts: Sequence[str | None]) -> tuple[Output, Output, bool]:
        engine = self.engine
        dialect, write = engine.read_dialect, engine.dialect
        queries = [self._query(relation, t) for t in texts]
        inputs: set[str] = set()
        for sql, catalog, schema in queries:
            inputs |= rewrite(sql, {}, catalog, schema, dialect, write)[1]
        engine.start()
        mapping: dict[str, str] = {}
        sampled = False
        for index, key in enumerate(sorted(inputs)):
            mapping[key], _ = engine.copy(key, index, self.max_rows)
            _, counted = engine.run(f'SELECT count(*) FROM {mapping[key]}')
            # A copy that reached the limit may have left rows behind: counted as a sample, so a
            # remote warehouse is read once rather than again to count.
            sampled = sampled or counted[0][0] >= self.max_rows
        outputs = []
        for sql, catalog, schema in queries:
            query, _ = rewrite(sql, mapping, catalog, schema, dialect, write)
            outputs.append(engine.run(query))
        return outputs[0], outputs[1], sampled


def definition_query(
    context: Context, relation: Node, text: str | None
) -> tuple[str, str | None, str | None]:
    """The query that builds ``relation`` in one version of its file, refused where templating
    could not be rendered as it would be run: a guess at the SQL is not run."""
    graph = context.graph
    if text is None:
        raise LookupError('the file does not exist on this side of the commit')
    if relation.kind in ('model', 'snapshot') and 'dbt' in relation.origins:
        renderer = context.renderers.get(relation.id)
        if renderer is None and any(mark in text for mark in ('{%', '{#')):
            raise LookupError('the model has Jinja that renders only with the dbt artefacts (target/)')
        if renderer is not None:
            try:
                renderer.render(text)
            except Exception as error:
                raise LookupError(f'the model does not render as dbt would: {error}') from error
        sql, catalog, schema = context.model_sql(relation, text)
    else:
        if not relation.relation:
            raise LookupError(f'{graph.label(relation)} has no relation name')
        if any(mark in text for mark in ('{%', '{#')):
            raise LookupError('the SQL file has Jinja blocks, which are not rendered')
        found = query_for(text, relation.relation, graph)
        if found is None:
            raise LookupError(f'no query that builds {graph.label(relation)} in this version')
        sql, (catalog, schema) = found, defaults(graph)
    if PLACEHOLDER in sql:
        raise LookupError(
            f'the SQL is templated where it shows {PLACEHOLDER!r}, which only its own runner fills in'
        )
    return sql, catalog, schema


def definition_at(graph: Graph, root: Path, relation: Node, ref: str) -> str:
    """The query that builds ``relation`` as its file is at the commit ``ref``, by the same rules
    :func:`effects` runs a change's two versions.

    Raises:
        LookupError: The file does not exist there, or its SQL cannot be rendered as it would run."""
    from konstruct.analysis.verify import defining_sql_file

    top = Path(run_git(root, 'rev-parse', '--show-toplevel').strip())
    prefix = Path(root).resolve().relative_to(top.resolve())
    file = Path(relation.path) if relation.path else None
    if file is None or file.suffix != '.sql':
        found = defining_sql_file(graph, relation, root)
        file = found.relative_to(root) if found is not None else None
    if file is None:
        raise LookupError(f'no file builds {graph.label(relation)}')
    path = (prefix / file).as_posix() if str(prefix) != '.' else file.as_posix()
    return definition_query(Context(graph, root), relation, file_at(top, ref, path))[0]


def _numeric(values: list[Any]) -> float | None:
    present = [v for v in values if v is not None]
    if not present or not all(
        isinstance(v, (int, float, Decimal)) and not isinstance(v, bool) for v in present
    ):
        return None
    total = math.fsum(float(v) for v in present)
    return round(total, 6)


def compare(change: Change, before: Output, after: Output, key: list[str], sampled: bool) -> Effect:
    """The effect of ``change`` from the model's output before and after the commit: for a formula
    change its column, and for a change to the rows every column both versions return but the
    key."""
    effect = Effect(rows_before=len(before[1]), rows_after=len(after[1]), sampled=sampled)
    by_key: tuple[dict[tuple[Any, ...], tuple[Any, ...]], dict[tuple[Any, ...], tuple[Any, ...]]] | None = (
        None
    )
    if key:
        rows_before = {tuple(r[before[0].index(k)] for k in key): r for r in before[1]}
        rows_after = {tuple(r[after[0].index(k)] for k in key): r for r in after[1]}
        if len(rows_before) == len(before[1]) and len(rows_after) == len(after[1]):
            effect.key = key
            effect.gained = len(rows_after.keys() - rows_before.keys())
            effect.lost = len(rows_before.keys() - rows_after.keys())
            by_key = rows_before, rows_after
    if change.column:
        names = [change.column.rsplit('.', 1)[-1].lower()]
    else:
        effect.every_column = True
        names = [n for n in after[0] if n in before[0] and n not in effect.key]
        if by_key is None:
            old_rows = Counter(tuple(_value(r[before[0].index(n)]) for n in names) for r in before[1])
            new_rows = Counter(tuple(_value(r[after[0].index(n)]) for n in names) for r in after[1])
            effect.only_before = sum((old_rows - new_rows).values())
            effect.only_after = sum((new_rows - old_rows).values())
    if by_key is not None:
        effect.example = _keyed_example(key, names, before, after, by_key)
    else:
        effect.example = _unkeyed_example(before, after)
    for name in names:
        column = ColumnEffect(name)
        effect.columns.append(column)
        if name not in before[0] or name not in after[0]:
            continue
        old, new = before[0].index(name), after[0].index(name)
        column.total_before = _numeric([r[old] for r in before[1]])
        column.total_after = _numeric([r[new] for r in after[1]])
        if by_key is not None:
            shared = by_key[0].keys() & by_key[1].keys()
            column.matched = len(shared)
            column.changed = sum(1 for k in shared if not _same(by_key[0][k][old], by_key[1][k][new]))
        elif not effect.every_column:
            # No key to match rows by: the column's values are compared as a whole, text included.
            old_values = Counter(_value(r[old]) for r in before[1])
            new_values = Counter(_value(r[new]) for r in after[1])
            column.only_before = sum((old_values - new_values).values())
            column.only_after = sum((new_values - old_values).values())
    return effect


def _keyed_example(
    key: list[str],
    names: list[str],
    before: Output,
    after: Output,
    by_key: tuple[dict[tuple[Any, ...], tuple[Any, ...]], dict[tuple[Any, ...], tuple[Any, ...]]],
) -> dict[str, Any] | None:
    """The first row, in the order of its key, whose value of one of ``names`` differs between the
    versions, or failing that whose key only one version has."""
    old_rows, new_rows = by_key
    compared = [n for n in names if n in before[0] and n in after[0]]

    def ordered(keys: Iterable[tuple[Any, ...]]) -> list[tuple[Any, ...]]:
        return sorted(keys, key=lambda k: tuple(_order(v) for v in k))

    def shown(found: tuple[Any, ...]) -> dict[str, Any]:
        return {k: _plain(v) for k, v in zip(key, found, strict=True)}

    for found in ordered(old_rows.keys() & new_rows.keys()):
        for name in compared:
            was, now = old_rows[found][before[0].index(name)], new_rows[found][after[0].index(name)]
            if not _same(was, now):
                return {'key': shown(found), 'column': name, 'before': _plain(was), 'after': _plain(now)}
    column = compared[0] if compared else None
    for found in ordered(new_rows.keys() - old_rows.keys()):
        now = new_rows[found][after[0].index(column)] if column else None
        return {'key': shown(found), 'column': column, 'before': None, 'after': _plain(now)}
    for found in ordered(old_rows.keys() - new_rows.keys()):
        was = old_rows[found][before[0].index(column)] if column else None
        return {'key': shown(found), 'column': column, 'before': _plain(was), 'after': None}
    return None


def _order(value: Any) -> tuple[int, Any]:
    """A sort key that puts numbers in their order, before every other value in that of its text."""
    found = _value(value)
    if (
        isinstance(found, tuple)
        and len(found) == 2
        and found[0] == 'number'
        and isinstance(found[1], Fraction)
    ):
        return (0, found[1])
    return (1, repr(found))


def _unkeyed_example(before: Output, after: Output) -> dict[str, Any] | None:
    """A row, over the columns both versions return, that only one of them gives: the first in
    sorted order of those only after the change, else of those only before it."""
    shared = [n for n in after[0] if n in before[0]]
    if not shared:
        return None

    def rows(output: Output) -> Counter[tuple[Any, ...]]:
        return Counter(tuple(_value(r[output[0].index(n)]) for n in shared) for r in output[1])

    def first(output: Output, extra: Counter[tuple[Any, ...]]) -> dict[str, Any] | None:
        for row in sorted(output[1], key=lambda r: tuple(_order(r[output[0].index(n)]) for n in shared)):
            if tuple(_value(row[output[0].index(n)]) for n in shared) in extra:
                return {n: _plain(row[output[0].index(n)]) for n in shared}
        return None

    old, new = rows(before), rows(after)
    for side, output, extra in (('after', after, new - old), ('before', before, old - new)):
        found = first(output, extra)
        if found is not None:
            return {'row': found, 'side': side}
    return None


def _plain(value: Any) -> Any:
    """``value`` as JSON can hold it, for an example row: a decimal as a number, a date or time in
    ISO 8601, a list item by item, and anything else that is not text, a number, a boolean or
    null as its text."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    isoformat = getattr(value, 'isoformat', None)
    return isoformat() if callable(isoformat) else str(value)


def _value(value: Any) -> Any:
    """``value`` as a key equal for the values that are the same, by which both comparisons count
    a value as changed: 1, 1.0 and Decimal('1.00') are one number, a boolean is not a number (so
    rewriting 1 as TRUE is a change), every NaN is one value, and lists and maps compare by their
    items. Anything else that cannot be a key is compared by its text."""
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float, Decimal)):
        if value != value:
            return ('number', 'NaN')
        try:
            # A double by the shortest decimal that reads back as it, so 44.1 as a DOUBLE and
            # 44.10 as a DECIMAL are one number, as they print.
            return ('number', Fraction(repr(value)) if isinstance(value, float) else Fraction(value))
        except (OverflowError, ValueError):  # an infinity, which no fraction holds
            return ('number', 'infinity', value > 0)
    if isinstance(value, (list, tuple)):
        return ('sequence', tuple(_value(v) for v in value))
    if isinstance(value, dict):
        return ('map', tuple(sorted((repr(k), _value(v)) for k, v in value.items())))
    try:
        hash(value)
    except TypeError:
        return ('text', repr(value))
    return value


def _same(a: Any, b: Any) -> bool:
    """Whether ``a`` and ``b`` are the same value, by the one rule both the comparison by key and
    the comparison without one use (:func:`_value`): a number is not a boolean, so ``1`` and
    ``TRUE`` differ, and NaN equals NaN; a double is the same number as a value within the
    rounding of its last digits."""
    found, other = _value(a), _value(b)
    if found == other:
        return True
    # Arithmetic in doubles rounds in the last place (0.1 + 0.2 is 0.30000000000000004): a double
    # that differs from the other value by no more than that is the same number.
    if isinstance(a, float) or isinstance(b, float):
        numbers = (found, other)
        if all(isinstance(n, tuple) and len(n) == 2 and isinstance(n[1], Fraction) for n in numbers):
            x, y = found[1], other[1]
            return bool(abs(x - y) <= Fraction(1, 10**12) * max(abs(x), abs(y), 1))
    return False

"""``konstruct simulate``: a business decision stated as a change to the raw data, run through the
project's own models.

The decision is written in a small grammar (``raw.orders.amount *= 1.05 where status = 'completed'``,
``drop 10% of raw.customers where segment = 'smb'``) that the Rust core reads
(:func:`konstruct._core.simulate_parse`) and applies to the drawn columns of a synthetic twin
(:mod:`konstruct.analysis.twin`) exactly, or refuses. The twin's own SQL does the rest: the
project's models, composed down to the raw tables, run in a locked DuckDB over the baseline twin
and over the same twin after the change, for several independent twins that share their seeds
between the two sides. The Rust core compares each metric across the runs, with an interval.

What the graph says is then held against what the runs showed. Each metric is classified by how the
changed column can reach it (its values flow into the formula, or a filter, join or group reads it,
or only the rows it selects flow in), and a metric that moved with no path, or a formula that reads
the column through nothing that could hide the change and did not move, is reported as a finding
about the lineage.

Nothing is written outside the simulation's own directory, no SQL runs outside a DuckDB that can
read nothing but the twin, and no user code runs."""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import tempfile
import time
from collections import deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from konstruct import _core
from konstruct.analysis import twin as tw
from konstruct.analysis.query import QueryError, resolve_one
from konstruct.analysis.twin_plan import (
    STATEMENT_SECONDS,
    Schema,
    SourceTable,
    measure_columns,
    plan_schema,
    within,
)
from konstruct.core.graph import RELATION_KINDS, Graph, Node

FORMAT_VERSION = 1
"""The version of the ``--json`` document."""

MAX_RUNS = 50
"""The most independent twins one simulation may be run on."""
MAX_METRICS = 200
"""The most metrics measured when none are named."""
MAX_ROWS = 20_000_000
"""The most rows, in all, a twin may have for a simulation: each run holds the twin, a changed copy and
both loaded into DuckDB."""
MAX_CELLS = 200_000_000
"""The most values (a row is one for each column of its table) a twin may have for a simulation, after the
change as well as before it."""
MAX_SECONDS = 1800.0
"""The longest a simulation may take, in all: the twin, every run and every model."""
MAX_RECORD = 16 * 1024 * 1024
"""The longest plan, in bytes, that a twin file may hold for a simulation to read back."""
MAX_THETA = 100_000
"""The most parameters a twin file may hold."""
MAX_TEXT = 4096
"""The longest text of an intervention, in bytes (the grammar's own bound, checked before it is read)."""

_KEYLIKE = re.compile(r'(^|_)(id|key|sk|pk|uuid|guid)$', re.IGNORECASE)
_NUMERIC = tw._NUMERIC


@dataclass
class Metric:
    """One number the project computes, on the baseline twins and after the change."""

    label: str
    relation: str
    """The relation's key, as the project's SQL resolves it."""
    column: str | None
    """The column, or None for the rows of the relation."""
    aggregate: str
    """``sum``, ``avg``, ``count`` or ``distinct``; ``count`` of a relation is its rows."""
    tiles: list[str] = field(default_factory=list)
    """The dashboards or exposures that show it."""
    runs: int = 0
    baseline: float | None = 0.0
    """None when the metric had no value on the baseline twins (an average of no rows)."""
    simulated: float | None = 0.0
    change: float | None = 0.0
    """None when no run had a value on both sides."""
    relative: float | None = None
    baseline_low: float | None = None
    baseline_high: float | None = None
    simulated_low: float | None = None
    simulated_high: float | None = None
    change_low: float | None = None
    change_high: float | None = None
    relative_low: float | None = None
    relative_high: float | None = None
    moved: bool = False
    significant: bool = False
    via: str = 'none'
    """How the changed column reaches it: ``value`` (its values flow into the formula), ``filter``
    (a filter, join or group reads them), ``rows`` (only the rows that are taken out or added flow
    in), ``both`` (value and one of the others) or ``none`` (no lineage path)."""
    path: list[str] = field(default_factory=list)
    """The models, filters and joins the change flowed through, from the raw column."""
    reason: str | None = None
    """Why it did not move, or what its movement means."""
    measured: bool = True
    """False when the project's SQL could not be run to measure it."""
    pure: bool = field(default=False, repr=False, compare=False)
    """Whether the path from the changed column to it holds nothing that could hide a change."""

    def to_dict(self) -> dict[str, Any]:
        def pair(low: float | None, high: float | None) -> list[float] | None:
            return None if low is None or high is None else [low, high]

        return {
            'label': self.label,
            'relation': self.relation,
            'column': self.column,
            'aggregate': self.aggregate,
            'tiles': list(self.tiles),
            'runs': self.runs,
            'baseline': self.baseline,
            'simulated': self.simulated,
            'change': self.change,
            'relative': self.relative,
            'baseline_interval': pair(self.baseline_low, self.baseline_high),
            'simulated_interval': pair(self.simulated_low, self.simulated_high),
            'change_interval': pair(self.change_low, self.change_high),
            'relative_interval': pair(self.relative_low, self.relative_high),
            'moved': self.moved,
            'significant': self.significant,
            'via': self.via,
            'path': list(self.path),
            'reason': self.reason,
        }


@dataclass
class Finding:
    """Where the run and the graph's lineage disagree."""

    kind: str
    """``moved_without_path`` or ``value_without_move``."""
    label: str
    message: str

    def to_dict(self) -> dict[str, str]:
        return {'kind': self.kind, 'label': self.label, 'message': self.message}


@dataclass
class Simulation:
    """The result of a simulation."""

    FORMAT_VERSION = FORMAT_VERSION

    intervention: str
    runs: int
    seed: int
    twin: str
    out: str
    steps: list[dict[str, Any]] = field(default_factory=list)
    """What each statement did: the rows it selected and changed, and the rows taken out of each table."""
    tables: list[dict[str, Any]] = field(default_factory=list)
    """The tables whose rows changed, before and after, on the first run."""
    metrics: list[Metric] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    seconds: dict[str, float] = field(default_factory=dict)

    @property
    def moved(self) -> list[Metric]:
        return [m for m in self.metrics if m.moved]

    @property
    def unmoved(self) -> list[Metric]:
        """The metrics that did not move, each with its reason."""
        return [m for m in self.metrics if m.measured and not m.moved]

    @property
    def second_order(self) -> list[Metric]:
        """The metrics that moved through a filter, a join, a group or the rows taken out or added,
        and not through the arithmetic of the changed column, the largest change first."""
        found = [m for m in self.metrics if m.significant and m.via in ('filter', 'rows')]
        return sorted(found, key=lambda m: -(abs(m.relative) if m.relative is not None else float('inf')))

    def path_steps(self) -> list[str]:
        """Every step of every moved metric's path, for a reader that looks for a filter by its text."""
        return [step for m in self.moved for step in m.path]

    def to_dict(self) -> dict[str, Any]:
        return {
            'format_version': FORMAT_VERSION,
            'intervention': self.intervention,
            'runs': self.runs,
            'seed': self.seed,
            'twin': self.twin,
            'out': self.out,
            'steps': self.steps,
            'tables': self.tables,
            'metrics': [m.to_dict() for m in self.metrics],
            'second_order': [m.to_dict() for m in self.second_order],
            'unmoved': [{'label': m.label, 'reason': m.reason} for m in self.unmoved],
            'findings': [f.to_dict() for f in self.findings],
            'totals': {
                'metrics': len(self.metrics),
                'moved': len(self.moved),
                'unmoved': len(self.unmoved),
                'second_order': len(self.second_order),
                'findings': len(self.findings),
            },
            'notes': list(self.notes),
            'seconds': {k: round(v, 3) for k, v in self.seconds.items()},
        }

    def text(self, style: Any = None) -> str:
        from konstruct.interfaces.render import show, simulate_lines

        return show(simulate_lines, self, style)

    def __str__(self) -> str:
        return self.text()


# Reading the intervention


def parse(text: str) -> list[dict[str, Any]]:
    """The statements of an intervention, each as a dictionary, or a :class:`QueryError` that says
    what is not the grammar and where."""
    if len(text.encode('utf-8', 'replace')) > MAX_TEXT:
        raise QueryError(f'an intervention is at most {MAX_TEXT} bytes')
    try:
        statements = json.loads(_core.simulate_parse(text))
    except ValueError as error:
        raise QueryError(str(error)) from None
    return list(statements)


def _upstream_sources(graph: Graph, node: Node, schema: Schema) -> list[str]:
    """The raw columns a computed column reads, for the message that refuses to change it."""
    seen = {node.id}
    queue = deque([node.id])
    found: list[str] = []
    while queue and len(found) < 4:
        for edge in graph.out_edges(queue.popleft(), 'derived_from'):
            if edge.target in seen:
                continue
            seen.add(edge.target)
            upstream = graph.nodes.get(edge.target)
            parent = graph.parent_of(upstream) if upstream is not None else None
            if (
                upstream is not None
                and parent is not None
                and schema.table(parent.relation or '') is not None
            ):
                found.append(f'{parent.relation}.{upstream.name}')
            else:
                queue.append(edge.target)
    return found


def _through_term(graph: Graph, node: Node, ref: str, schema: Schema) -> Node:
    """The one raw column or table a business term holds."""
    held = []
    for edge in graph.out_edges(node.id, 'defines'):
        target = graph.nodes.get(edge.target)
        if target is None:
            continue
        relation = graph.parent_of(target) if target.kind == 'column' else target
        if relation is not None and schema.table(relation.relation or '') is not None:
            held.append(target)
    if len(held) != 1:
        raise QueryError(
            f'{ref} is a business term that holds '
            + (f'{len(held)} raw columns or tables' if held else 'no raw column or table')
            + '; name the one to change, as in raw.orders.amount'
        )
    return held[0]


def resolve_statement(
    graph: Graph, schema: Schema, statement: dict[str, Any]
) -> tuple[SourceTable, str | None]:
    """The twin's table and column a statement names: a raw column (or a term that holds one), or,
    for rows, a raw table."""
    ref = str(statement['subject'])
    needs_column = statement['kind'] in ('scale', 'recode', 'shift')
    node = resolve_one(graph, ref)
    if node.kind == 'term':
        node = _through_term(graph, node, ref, schema)
    if needs_column:
        if node.kind != 'column':
            raise QueryError(f'{ref} is a {node.kind}; name a column to change, as in raw.orders.amount')
        relation = graph.parent_of(node)
        table = schema.table(relation.relation or '') if relation is not None else None
        if table is None:
            hint = _upstream_sources(graph, node, schema)
            raise QueryError(
                f'{ref} is computed by the project, and a decision is stated on the raw data it reads'
                + (f', such as {", ".join(hint)}' if hint else '')
                + '; name a raw column'
            )
        column = table.column(node.name) or next(
            (c for c in table.columns if c.name.lower() == node.name.lower()), None
        )
        if column is None:
            raise QueryError(f'{table.name} has no column {node.name} in the twin')
        return table, column.name
    relation = graph.parent_of(node) if node.kind == 'column' else node
    if node.kind == 'column' or relation is None or relation.kind not in RELATION_KINDS:
        raise QueryError(f'{ref} is not a table; name a raw table, as in raw.customers')
    table = schema.table(relation.relation or '')
    if table is None:
        raise QueryError(
            f'{ref} is computed by the project, and rows are taken out or added in the raw tables it reads'
        )
    return table, None


# What is measured


@dataclass
class _Spec:
    """A metric before it is measured: the relation, the column, the aggregate."""

    node: Node
    key: str
    column: str | None
    aggregate: str
    tiles: list[str] = field(default_factory=list)

    @property
    def label(self) -> str:
        if self.column is None:
            return f'count({self.key})'
        base = f'{self.key}.{self.column}'
        return base if self.aggregate == 'sum' else f'{self.aggregate}({base})'


class _Clock:
    """The time a simulation has left. Each statement of a model has its own deadline, and no statement
    is given longer than the simulation has left, so the runs, the worlds and the models together cost
    at most what was asked."""

    def __init__(self, seconds: float) -> None:
        self.seconds = seconds
        self.end = time.monotonic() + seconds

    def left(self, what: str) -> float:
        remaining = self.end - time.monotonic()
        if remaining <= 0:
            raise QueryError(
                f'the simulation ran longer than {self.seconds:g} s while {what}, and was stopped'
            )
        return remaining

    def statement(self, what: str) -> float:
        return min(STATEMENT_SECONDS, self.left(what))


class _World:
    """One twin, loaded into a locked DuckDB, with the project's relations built over it as tables
    once each, so that every metric reads a table."""

    def __init__(
        self,
        data: Any,
        schema: Schema,
        found: Mapping[str, Any],
        composed: dict[str, Any],
        graph: Graph,
        scratch: Path,
        clock: _Clock,
    ) -> None:
        self.pilot = tw._Pilot(data, schema, scratch)
        self.schema = schema
        self.found = found
        self.composed = composed
        self.graph = graph
        self.clock = clock
        self.tables: dict[str, str | None] = {}
        self.errors: dict[str, str] = {}

    def table(self, key: str) -> str | None:
        """The SQL name of the relation ``key`` in this world, or None when its SQL cannot be run."""
        if key in self.tables:
            return self.tables[key]
        source = self.schema.table(key)
        if source is not None:
            self.tables[key] = self.pilot.names[source.key]
            return self.tables[key]
        name: str | None = None
        seconds = self.clock.statement(f'building {key}')
        try:
            if key not in self.found:
                raise QueryError(f'Konstruct cannot read the SQL that builds {key}')
            if key not in self.composed:
                self.composed[key] = tw._Composed(self.graph, dict(self.found), key)
            name = tw._quote(f'sim_{len(self.tables)}')
            with within(self.pilot.con, f'building {key}', seconds):
                self.pilot.con.execute(f'CREATE TABLE {name} AS {self.composed[key].sql(self.pilot.names)}')
        except Exception as error:
            self.errors[key] = str(error).strip().splitlines()[0][:160] if str(error).strip() else 'failed'
            name = None
        self.tables[key] = name
        return name

    def columns(self, key: str) -> dict[str, tuple[str, str]]:
        """The columns of the relation, by lower-case name: the name the SQL gave and the DuckDB type."""
        name = self.table(key)
        if name is None:
            return {}
        rows = self.pilot.con.execute(f'DESCRIBE {name}').fetchall()
        return {str(r[0]).lower(): (str(r[0]), str(r[1])) for r in rows}

    def value(self, spec: _Spec) -> float | None:
        """The metric: a number, None where the SQL ran and gave no value (an average of no rows), and NaN
        where it could not be run. A sum of no rows is 0, as it is to anyone reading the number."""
        name = self.table(spec.key)
        if name is None:
            return math.nan
        if spec.column is None:
            sql = f'SELECT count(*) FROM {name}'
        else:
            field_ = tw._quote(spec.column)
            sql = {
                'sum': f'SELECT coalesce(sum({field_}), 0) FROM {name}',
                'avg': f'SELECT avg({field_}) FROM {name}',
                'count': f'SELECT count({field_}) FROM {name}',
            }.get(spec.aggregate, f'SELECT count(DISTINCT {field_}) FROM {name}')
        seconds = self.clock.statement(f'measuring {spec.label}')
        try:
            with within(self.pilot.con, f'measuring {spec.label}', seconds):
                row = self.pilot.con.execute(sql).fetchone()
        except Exception as error:
            self.errors[f'{spec.key}:{spec.label}'] = (str(error).strip().splitlines() or ['failed'])[0][:160]
            return math.nan
        found = row[0] if row else None
        return None if found is None else float(found)

    def close(self) -> None:
        self.pilot.close()


def _exposure_fields(graph: Graph) -> list[tuple[Node, Node, str]]:
    """Each dashboard or exposure that shows a column: the exposure, the relation and the column."""
    shown = []
    for exposure in graph.nodes.values():
        if exposure.kind != 'exposure':
            continue
        for edge in graph.in_edges(exposure.id, 'feeds'):
            relation = graph.nodes.get(edge.source)
            if relation is None or relation.kind not in RELATION_KINDS:
                continue
            for name in edge.attrs.get('fields') or []:
                shown.append((exposure, relation, str(name)))
    return shown


def _default_metrics(
    graph: Graph, schema: Schema, found: Mapping[str, Any], world: _World
) -> tuple[list[_Spec], list[str]]:
    """Every number the project makes that a reader would look at: the rows of each table and model,
    the sum of each measure of a raw table, the sum of each numeric column a model computes that is not
    a key, and each column a dashboard or exposure shows."""
    specs: list[_Spec] = []
    notes: list[str] = []
    index: dict[tuple[str, str | None, str], _Spec] = {}

    def add(node: Node, key: str, column: str | None, aggregate: str, tile: str | None = None) -> None:
        marker = (key, column.lower() if column else None, aggregate)
        spec = index.get(marker)
        if spec is None:
            spec = index[marker] = _Spec(node, key, column, aggregate)
            specs.append(spec)
        if tile and tile not in spec.tiles:
            spec.tiles.append(tile)

    for table in schema.tables:
        add(table.node, table.key, None, 'count')
    for table, column in measure_columns(schema):
        add(table.node, table.key, column.name, 'sum')
    for key in sorted(found):
        node = found[key].node
        add(node, key, None, 'count')
        for name, kind in world.columns(key).values():
            if _NUMERIC.match(kind) and not _KEYLIKE.search(name):
                add(node, key, name, 'sum')
    for exposure, relation, name in _exposure_fields(graph):
        key = relation.relation or ''
        held = world.columns(key).get(name.lower())
        if held is not None:
            numeric = bool(_NUMERIC.match(held[1]))
            add(relation, key, held[0], 'sum' if numeric else 'distinct', exposure.name)
    if len(specs) > MAX_METRICS:
        notes.append(
            f'{len(specs)} metrics are known; the first {MAX_METRICS} are measured (name others with --metric)'
        )
        specs = specs[:MAX_METRICS]
    return specs, notes


def _named_metrics(
    graph: Graph, texts: Sequence[str], schema: Schema, found: Mapping[str, Any]
) -> list[_Spec]:
    specs = []
    for text in texts:
        aggregate, ref, value = tw.parse_target(text)
        if value is not None:
            raise QueryError(f'a metric is a name, as in orders.amount or avg(orders.amount); got {text!r}')
        node = resolve_one(graph, ref)
        relation = graph.parent_of(node) if node.kind == 'column' else node
        if relation is None or relation.kind not in RELATION_KINDS or not relation.relation:
            raise QueryError(f'metric {text!r} names {ref}, which is not a table, model or column')
        key = relation.relation
        if schema.table(key) is None and key not in found:
            raise QueryError(
                f'metric {text!r}: Konstruct cannot read the SQL that builds {ref}, so it cannot measure it'
            )
        column = node.name if node.kind == 'column' else None
        if column is None and aggregate not in ('auto', 'count'):
            raise QueryError(f'metric {text!r}: {aggregate} needs a column, as in {aggregate}({ref}.column)')
        specs.append(_Spec(relation, key, column, aggregate if column else 'count'))
    return specs


def _settle(specs: Sequence[_Spec], world: _World) -> None:
    """Fix an ``auto`` aggregate: a number is summed, anything else counted by distinct values."""
    for spec in specs:
        if spec.aggregate != 'auto':
            continue
        held = world.columns(spec.key).get((spec.column or '').lower())
        if held is None:
            raise QueryError(f'{spec.key} has no column {spec.column} to measure')
        spec.column = held[0]
        spec.aggregate = 'sum' if _NUMERIC.match(held[1]) else 'distinct'


# What the graph says


class _Lineage:
    """How the changed columns and rows reach each relation and column, from the graph alone."""

    def __init__(
        self, graph: Graph, columns: set[str], rows: set[str], actual: set[str] | None = None
    ) -> None:
        """``columns`` are the ids of the columns the statements name, ``rows`` the ids of the
        relations that lose or gain rows (every column of which then changes in what it sums), and
        ``actual`` the columns whose values the run really changed (all of ``columns`` when not given)."""
        self.graph = graph
        self.actual = set(columns) if actual is None else set(actual)
        self.starts = set(columns)
        self.parent: dict[str, tuple[str, Any]] = {}
        self.value: set[str] = set(columns)
        queue = deque(columns)
        for table in rows:
            for column in graph.columns_of(table):
                if column.id not in self.value:
                    self.value.add(column.id)
                    self.starts.add(column.id)
                    queue.append(column.id)
        while queue:
            current = queue.popleft()
            for edge in graph.in_edges(current, 'derived_from'):
                if edge.source not in self.value:
                    self.value.add(edge.source)
                    self.parent[edge.source] = (current, edge)
                    queue.append(edge.source)
        # A relation that filters, joins or groups on a column whose values change selects other rows.
        self.filter: dict[str, tuple[str, Any]] = {}
        for column_id in sorted(self.value):
            for edge in graph.out_edges(column_id, 'feeds'):
                if (edge.attrs or {}).get('role') == 'reference' and edge.target not in self.filter:
                    self.filter[edge.target] = (column_id, edge)
        self.down_filter = self._downstream(self.filter)
        self.down_rows = self._downstream({t: (t, None) for t in rows})

    def _downstream(self, starts: Mapping[str, Any]) -> dict[str, str | None]:
        """The relations that read, through a relation to relation edge, a relation in ``starts``."""
        reached: dict[str, str | None] = dict.fromkeys(starts)
        queue = deque(starts)
        while queue:
            current = queue.popleft()
            for edge in self.graph.out_edges(current, 'feeds'):
                target = self.graph.nodes.get(edge.target)
                if (
                    target is not None
                    and target.kind in RELATION_KINDS
                    and (edge.attrs or {}).get('role') != 'reference'
                    and edge.target not in reached
                ):
                    reached[edge.target] = current
                    queue.append(edge.target)
        return reached

    def _label(self, node_id: str) -> str:
        node = self.graph.nodes.get(node_id)
        if node is None:
            return node_id
        if node.kind == 'column':
            parent = self.graph.parent_of(node)
            return f'{parent.relation}.{node.name}' if parent is not None else node.name
        return node.relation or node.name

    def _conditions(self, relation: Node | None, words: Iterable[str] = ()) -> list[str]:
        if relation is None:
            return []
        listed = [str(c).replace(': ', ' ', 1) for c in relation.attrs.get('conditions') or []]
        wanted = [w for w in words if w]
        chosen = [c for c in listed if any(w in c for w in wanted)] if wanted else listed
        return [c if len(c) <= 140 else c[:137] + '...' for c in (chosen or listed)[:3]]

    def value_path(self, column: str) -> list[str]:
        """The columns from the raw column to ``column``, each with the filters of its model."""
        chain = [column]
        while chain[-1] in self.parent:
            chain.append(self.parent[chain[-1]][0])
        steps = []
        for current in reversed(chain):
            node = self.graph.nodes.get(current)
            relation = self.graph.parent_of(node) if node is not None else None
            if current in self.parent:
                edge = self.parent[current][1]
                how = str((edge.attrs or {}).get('transform') or 'derived')
                extra = '; '.join(self._conditions(relation))
                steps.append(f'{self._label(current)} ({how}{"; " + extra if extra else ""})')
            else:
                steps.append(f'{self._label(current)} (changed)')
        return steps

    def filter_path(self, relation: str) -> list[str]:
        """The path to a relation whose rows a filter, join or group on a changed column selects."""
        chain = [relation]
        while self.down_filter.get(chain[-1]) is not None:
            previous = self.down_filter[chain[-1]]
            assert previous is not None
            chain.append(previous)
        head = chain[-1]
        column, _edge = self.filter[head]
        steps = self.value_path(column)
        node = self.graph.nodes.get(head)
        name = self.graph.nodes[column].name
        conditions = self._conditions(node, (f'.{name} ', f'.{name}\n', f'.{name}'))
        steps.append(
            f'{self._label(head)} selects its rows by {"; ".join(conditions) or "a column that changed"}'
        )
        for step in reversed(chain[:-1]):
            steps.append(f'{self._label(step)} reads those rows')
        return steps

    def rows_path(self, relation: str) -> list[str]:
        chain = [relation]
        while self.down_rows.get(chain[-1]) is not None:
            previous = self.down_rows[chain[-1]]
            assert previous is not None
            chain.append(previous)
        steps = [f'{self._label(chain[-1])} (rows taken out or added)']
        for step in reversed(chain[:-1]):
            steps.append(f'{self._label(step)} reads those rows')
        return steps

    def classify(self, relation: Node, column: Node | None) -> tuple[str, list[str], bool]:
        """How the change reaches ``column`` of ``relation`` (its rows when None): ``value``,
        ``filter``, ``rows``, ``both`` or ``none``; the path; and whether the path could not hide a
        change (no filter, join or group on the way)."""
        by_value = column is not None and column.id in self.value
        filtered = relation.id in self.down_filter
        if by_value and column is not None:
            path = self.value_path(column.id)
            if filtered:
                path += self.filter_path(relation.id)[-1:]
                return 'both', path, False
            return 'value', path, self._pure(column.id)
        if filtered:
            return 'filter', self.filter_path(relation.id), False
        if relation.id in self.down_rows:
            return 'rows', self.rows_path(relation.id), False
        return 'none', [], False

    def _pure(self, column: str) -> bool:
        """Whether a change to the column the route starts from must reach ``column`` in a sum or an
        average: the values really changed, each step takes the column over as it is (a direct
        reference, never an expression a change could cancel or a case could hide), and no relation on
        the way filters, joins or groups."""
        route = self._route(column)
        if route[-1] not in self.actual:
            return False
        if any(self._has_reference(c) for c in route[:-1]):
            return False
        return all((self.parent[c][1].attrs or {}).get('transform') == 'direct' for c in route[:-1])

    def _route(self, column: str) -> list[str]:
        chain = [column]
        while chain[-1] in self.parent:
            chain.append(self.parent[chain[-1]][0])
        return chain

    def _has_reference(self, column: str) -> bool:
        node = self.graph.nodes.get(column)
        relation = self.graph.parent_of(node) if node is not None else None
        if relation is None:
            return False
        return any(
            (e.attrs or {}).get('role') == 'reference' for e in self.graph.in_edges(relation.id, 'feeds')
        )


# The directory of a simulation

MARKED = 'simulation.json'
FILES = ('twin.duckdb', 'intervened.duckdb')
"""The twin a simulation made and the twin after the change, which it writes beside its document."""


def _own_directory(out: Path) -> None:
    """Make ``out`` a simulation's own directory: empty or absent, or marked by an earlier one;
    anything else is refused, and nothing is written through a link. The files of an earlier simulation
    are left as they are: a simulation builds in a directory of its own inside ``out`` and replaces
    them only when it is done."""
    tw._guard_directory(out, True)
    out.mkdir(parents=True, exist_ok=True)
    if not tw._marked(out):
        tw._mark(out, {})


def _publish(stage: Path, out: Path, names: Sequence[str]) -> None:
    """Move the files ``names`` of a finished simulation from ``stage`` over those of ``out``, the
    document last. A name that is a link is replaced, and never written through, and a lock keeps two
    simulations from interleaving their files."""
    handle = None
    try:
        import fcntl

        descriptor = os.open(
            out / '.simulate.lock', os.O_WRONLY | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0), 0o600
        )
        handle = os.fdopen(descriptor, 'w')
        fcntl.flock(handle, fcntl.LOCK_EX)
    except ImportError:
        pass
    except OSError as error:
        raise QueryError(
            f'{out / ".simulate.lock"} cannot be used as a file of its own: {error.strerror}'
        ) from error
    try:
        tw._guard_directory(out, True)
        for name in names:
            target = out / name
            if target.is_dir() and not target.is_symlink():
                raise QueryError(
                    f'{target} is not a file a simulation made; remove it, or give another --out'
                )
            (out / f'{name}.wal').unlink(missing_ok=True)
            try:
                (stage / name).replace(target)
            except OSError as error:
                raise QueryError(f'{target} cannot be replaced: {error.strerror}') from error
    finally:
        if handle is not None:
            handle.close()


def _open_twin_file(path: Path) -> Any:
    """A DuckDB twin file attached read-only to a connection that can read nothing else: no files, URLs
    or extensions, a memory limit, and a configuration that cannot be changed back. The file is not
    trusted: a view in it would otherwise run with the reader's rights."""
    import duckdb

    from konstruct.analysis.verify import _lock, _sandbox

    con = duckdb.connect()
    try:
        tw._limit(con)
        _sandbox(con, [path])
        con.execute(f'ATTACH {tw._literal(str(path))} AS held (READ_ONLY)')
        _lock(con)
    except duckdb.Error:
        con.close()
        raise QueryError(f'{path} is not a twin Konstruct made') from None
    return con


def _basis_of_file(path: Path) -> dict[str, str]:
    import duckdb

    con = _open_twin_file(path)
    try:
        with within(con, f'reading {path}', 30.0):
            kind = con.execute(
                'SELECT table_type FROM information_schema.tables '
                'WHERE table_catalog = ? AND table_schema = ? AND table_name = ?',
                ['held', tw.MARK, 'info'],
            ).fetchone()
            if kind is None or kind[0] != 'BASE TABLE':
                raise QueryError(f'{path} is not a twin Konstruct made')
            # What is there is measured before any of it is read: one row of each key, none larger
            # than a record may be. A file of large rows is still scanned, and DuckDB holds what it
            # scans under its own memory limit, so the cost is bounded by that limit and not by the file.
            sizes = con.execute(
                f'SELECT key, count(*), max(length(value)) FROM held.{tw.MARK}.info '
                "WHERE key IN ('plan', 'theta') GROUP BY key"
            ).fetchall()
            for _key, count, longest in sizes:
                if count != 1:
                    raise QueryError(f'{path} is not a twin Konstruct made')
                if longest is not None and longest > MAX_RECORD:
                    raise QueryError(f'{path} holds a record of how it was drawn that is too large to read')
            rows = con.execute(
                f"SELECT key, value FROM held.{tw.MARK}.info WHERE key IN ('plan', 'theta')"
            ).fetchall()
    except duckdb.Error:
        raise QueryError(f'{path} is not a twin Konstruct made') from None
    finally:
        con.close()
    return {str(k): str(v) for k, v in rows if v is not None}


def _basis_of_directory(path: Path) -> dict[str, Any]:
    if not tw._marked(path):
        raise QueryError(f'{path} is not a twin Konstruct made')
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
    try:
        descriptor = os.open(path / tw.MARKER, flags)
        with os.fdopen(descriptor, 'r', encoding='utf-8') as handle:
            text = handle.read(MAX_RECORD + 1)
        if len(text) > MAX_RECORD:
            raise QueryError(f'{path} holds a record of how it was drawn that is too large to read')
        document = json.loads(text)
    except (OSError, ValueError):
        raise QueryError(f'{path} is not a twin Konstruct made') from None
    if not isinstance(document, dict):
        raise QueryError(f'{path} is not a twin Konstruct made')
    return {k: document.get(k) for k in ('plan', 'theta')}


def _read_basis(path: Path) -> tuple[str, list[float]]:
    """The plan and parameters a twin Konstruct made holds, or a :class:`QueryError` for a file that
    is not one, or one the project has since outgrown."""
    tw._refuse_link(path)
    if path.is_dir():
        held: dict[str, Any] = _basis_of_directory(path)
    elif path.is_file():
        held = dict(_basis_of_file(path))
    else:
        raise QueryError(f'{path} does not exist; make a twin with konstruct twin, or leave --twin out')
    plan = held.get('plan')
    theta = held.get('theta')
    if isinstance(theta, str):
        try:
            theta = json.loads(theta)
        except ValueError:
            theta = None
    if not isinstance(plan, str) or not isinstance(theta, list):
        raise QueryError(
            f'{path} was made before twins recorded how they were drawn; make a new one with konstruct twin'
        )
    if len(theta) > MAX_THETA:
        raise QueryError(f'{path} holds more parameters than a twin of Konstruct has')
    try:
        return plan, [float(x) for x in theta]
    except (TypeError, ValueError):
        raise QueryError(f'{path} is not a twin Konstruct made') from None


def _same_tables(schema: Schema, plan: str) -> bool:
    try:
        drawn = {t['name']: [c['name'] for c in t['columns']] for t in json.loads(plan)['tables']}
    except (ValueError, KeyError, TypeError):
        return False
    return drawn == {t.name: [c.name for c in t.columns] for t in schema.tables}


# The simulation


def _validate(runs: int, text: str, seconds: float) -> None:
    if not 1 <= runs <= MAX_RUNS:
        raise QueryError(f'--runs is between 1 and {MAX_RUNS}')
    if not text.strip():
        raise QueryError('the intervention is empty; state a change, such as "raw.orders.amount *= 1.05"')
    if not 0 < seconds <= MAX_SECONDS:
        raise QueryError(f'the time a simulation may take is above 0 and at most {MAX_SECONDS:g} s')


def _with_seed(plan: str, seed: int) -> str:
    document = json.loads(plan)
    document['seed'] = seed
    return json.dumps(document)


def _dropped_tables(reports: Sequence[Mapping[str, Any]]) -> set[str]:
    """Every table a run took rows out of, over all the runs: which tables a cascade reaches depends on
    the rows drawn, so one run's list is not the others'."""
    return {
        str(dropped['table'])
        for report in reports
        for step in report.get('steps', [])
        for dropped in step.get('dropped', [])
    }


def simulate(
    graph: Graph,
    root: Path,
    ontology: Any,
    text: str,
    out: Path,
    *,
    twin: Path | None = None,
    metrics: Sequence[str] = (),
    runs: int = 5,
    seed: int = 1,
    seconds: float = MAX_SECONDS,
    progress: Callable[[str], None] | None = None,
    **twin_options: Any,
) -> Simulation:
    """Run the decision ``text`` on ``runs`` independent twins and report each metric before and after.

    ``twin`` is a twin made earlier (its plan and parameters are read back from it); otherwise one is
    made into ``out`` from ``twin_options``, which are those of :func:`konstruct.analysis.twin.make_twin`.
    The simulation is built in a directory of its own inside ``out`` and put in place when it is done, so
    that a failed one leaves the last as it was. ``seconds`` bounds the whole of it.
    """
    started = time.perf_counter()
    say = progress or (lambda _text: None)
    _validate(runs, text, seconds)
    statements = parse(text)
    out = Path(out)
    clock = _Clock(seconds)
    timings: dict[str, float] = {}
    _own_directory(out)
    stage = Path(tempfile.mkdtemp(prefix='konstruct-simulate-', dir=out))
    scratch = Path(tempfile.mkdtemp(dir=stage))
    try:
        step = time.perf_counter()
        notes: list[str] = []
        if twin is not None:
            say('reading the twin')
            twin = Path(twin)
            plan, theta = _read_basis(twin)
            found = tw.queries_of(graph, root)
            schema = plan_schema(
                graph,
                root,
                ontology,
                sensitive=twin_options.get('sensitive', ()),
                queries=[c.sql for c in found.values()],
                dialect=tw._dialect(graph),
            )
            if not _same_tables(schema, plan):
                raise QueryError(
                    f'{twin} does not hold the tables and columns the project reads now; make a new twin'
                )
            twin_path = twin
            base_seed = int(json.loads(plan).get('seed', seed))
            made_twin = False
        else:
            say('making the twin')
            made = tw.make_twin(
                graph, root, ontology, stage / FILES[0], seed=seed, progress=progress, **twin_options
            )
            if made.basis is None:
                raise QueryError('the twin was made without a record of how it was drawn')
            schema, plan, theta, found = (
                made.basis.schema,
                made.basis.plan,
                made.basis.theta,
                made.basis.found,
            )
            notes += made.notes
            twin_path = out / FILES[0]
            base_seed = seed
            made_twin = True
        try:
            counts = list(_core.TwinPlan(plan).row_counts(theta))
        except ValueError as error:
            raise QueryError(f'the twin cannot be drawn again: {error}') from None
        drawn_rows = sum(counts)
        drawn_cells = sum(n * len(t.columns) for n, t in zip(counts, schema.tables, strict=False))
        if drawn_rows > MAX_ROWS:
            raise QueryError(
                f'the twin has {drawn_rows:,} rows, and a simulation runs on twins of at most {MAX_ROWS:,}'
            )
        if drawn_cells > MAX_CELLS:
            raise QueryError(
                f'the twin has {drawn_cells:,} values, and a simulation runs on twins of at most {MAX_CELLS:,}'
            )
        timings['twin'] = time.perf_counter() - step

        resolved = [resolve_statement(graph, schema, s) for s in statements]
        targets = json.dumps([{'table': t.name, 'column': c} for t, c in resolved])
        composed: dict[str, Any] = {}

        specs: list[_Spec] = []
        values: list[list[list[float | None]]] = [[], []]  # [baseline, simulated][metric][run]
        reports: list[dict[str, Any]] = []
        failed: dict[str, tuple[str, int]] = {}  # what could not be run: the message and in how many runs
        step = time.perf_counter()
        for run in range(runs):
            clock.left(f'starting run {run + 1}')
            say(f'run {run + 1} of {runs}')
            run_seed = base_seed + run
            try:
                drawn = _core.TwinPlan(_with_seed(plan, run_seed)).generate(theta)
                changed, raw = _core.simulate_apply(drawn, text, targets, run_seed, MAX_ROWS, MAX_CELLS)
            except ValueError as error:
                raise QueryError(str(error)) from None
            reports.append(json.loads(raw))
            worlds: list[_World] = []
            try:
                for data in (drawn, changed):
                    worlds.append(_World(data, schema, found, composed, graph, scratch, clock))
                if run == 0:
                    if metrics:
                        specs = _named_metrics(graph, metrics, schema, found)
                    else:
                        specs, more = _default_metrics(graph, schema, found, worlds[0])
                        notes += more
                    _settle(specs, worlds[0])
                    values = [[[] for _ in specs], [[] for _ in specs]]
                    if not specs:
                        raise QueryError('the project makes no number Konstruct can measure over a twin')
                for side, world in enumerate(worlds):
                    for index, spec in enumerate(specs):
                        values[side][index].append(world.value(spec))
                for key, message in {**worlds[0].errors, **worlds[1].errors}.items():
                    failed[key] = (message, failed.get(key, ('', 0))[1] + 1)
                if run == 0:
                    tw._write_duckdb(changed, schema, stage / FILES[1], run_seed, scratch, (plan, theta))
            finally:
                for world in worlds:
                    world.close()
        timings['runs'] = time.perf_counter() - step
        for key, (message, count) in failed.items():
            notes.append(
                f'{key} was not measured: {message}'
                if count == runs
                else f'{key} could not be measured in {count} of {runs} runs, which are left out of its '
                f'statistics: {message}'
            )

        step = time.perf_counter()
        say('comparing')
        compared = json.loads(_core.simulate_compare(values[0], values[1]))
        results = _results(graph, schema, specs, compared, resolved, reports)
        findings = _findings(results)
        timings['compare'] = time.perf_counter() - step
        timings['total'] = time.perf_counter() - started
        report = reports[0]
        outcome = Simulation(
            intervention=text,
            runs=runs,
            seed=base_seed,
            twin=str(twin_path),
            out=str(out),
            steps=report.get('steps', []),
            tables=report.get('tables', []),
            metrics=results,
            findings=findings,
            notes=notes,
            seconds=timings,
        )
        # Created in the stage, which only this run can reach, and moved over the old one at the end.
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0)
        descriptor = os.open(stage / MARKED, flags, 0o600)
        with os.fdopen(descriptor, 'w', encoding='utf-8') as handle:
            handle.write(json.dumps(outcome.to_dict(), indent=2) + '\n')
        _publish(stage, out, [*(FILES if made_twin else FILES[1:]), MARKED])
        return outcome
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def _results(
    graph: Graph,
    schema: Schema,
    specs: Sequence[_Spec],
    compared: Sequence[Any],
    resolved: Sequence[tuple[SourceTable, str | None]],
    reports: Sequence[Mapping[str, Any]],
) -> list[Metric]:
    """Each metric with what the runs showed and what the graph says."""
    columns: set[str] = set()
    actual: set[str] = set()
    rows: set[str] = set()
    names: list[str] = []
    moved_net = {
        (str(n['table']), str(n['column'])) for r in reports for n in r.get('net', []) if int(n['rows']) > 0
    }
    for table, column in resolved:
        if column is not None:
            node = graph.column(table.node.id, column)
            if node is not None:
                columns.add(node.id)
                # What the statements left, not what each did to the last one's result: `*= 2` then
                # `*= 0.5` changes no value.
                if (table.name, column) in moved_net:
                    actual.add(node.id)
            names.append(f'{table.name}.{column}')
        else:
            rows.add(table.node.id)
            names.append(table.name)
    for name in _dropped_tables(reports):
        other = schema_table(schema, name)
        if other is not None:
            rows.add(other.node.id)
    nothing = not moved_net and all(
        int(step.get('changed', 0)) == 0
        for r in reports
        for step in r.get('steps', [])
        if not step.get('column')
    )
    lineage = _Lineage(graph, columns, rows, actual)
    changed = ', '.join(dict.fromkeys(names))
    out: list[Metric] = []
    for spec, result in zip(specs, compared, strict=True):
        held = graph.column(spec.node.id, spec.column) if spec.column else None
        via, path, pure = lineage.classify(spec.node, held)
        metric = Metric(
            spec.label, spec.key, spec.column, spec.aggregate, list(spec.tiles), via=via, path=path, pure=pure
        )
        if result is None:
            metric.measured = False
            metric.reason = "the project's SQL could not be run over the twin to measure it"
            out.append(metric)
            continue
        metric.runs = int(result['runs'])
        metric.baseline, metric.baseline_low, metric.baseline_high = _interval(result['baseline'])
        metric.simulated, metric.simulated_low, metric.simulated_high = _interval(result['simulated'])
        metric.change, metric.change_low, metric.change_high = _interval(result['change'])
        relative = result['relative']
        if relative is not None:
            metric.relative = float(relative['mean'])
            metric.relative_low, metric.relative_high = relative['low'], relative['high']
        metric.moved = bool(result['moved'])
        metric.significant = bool(result['significant'])
        metric.reason = _reason(metric, changed, nothing, int(result['vanished']), int(result['appeared']))
        out.append(metric)
    return sorted(
        out, key=lambda m: (not m.moved, -(abs(m.relative) if m.relative is not None else 0.0), m.label)
    )


def schema_table(schema: Schema, name: str) -> SourceTable | None:
    return next((t for t in schema.tables if t.name == name), None)


def _interval(value: Mapping[str, Any] | None) -> tuple[float | None, float | None, float | None]:
    if value is None:
        return None, None, None
    return float(value['mean']), value['low'], value['high']


def _reason(metric: Metric, changed: str, nothing: bool, vanished: int, appeared: int) -> str | None:
    if vanished:
        return f'it has no value after the change in {vanished} of {metric.runs} runs (an average of no rows)'
    if appeared:
        return (
            f'it had no value before the change in {appeared} of {metric.runs} runs (an average of no rows)'
        )
    if metric.moved:
        return None
    if metric.via == 'none':
        return f'no lineage path from {changed} to it'
    if nothing:
        return 'the intervention changed no value, so nothing could reach it'
    if metric.via == 'value':
        return (
            f'{changed} flows into its formula, and what it measures is the same: the rows changed do not '
            'reach it, or the formula leaves the change out'
        )
    if metric.via == 'rows':
        return 'the rows taken out or added reach it, and its value did not change'
    return f'a filter, join or group reads {changed}, and no row crossed it'


def _findings(results: Sequence[Metric]) -> list[Finding]:
    found = []
    for metric in results:
        if not metric.measured:
            continue
        if metric.moved and metric.via == 'none':
            change = '' if metric.change is None else f' ({metric.change:+,.6g})'
            found.append(
                Finding(
                    'moved_without_path',
                    metric.label,
                    f'{metric.label} moved{change} in the run, and the graph has no lineage path '
                    'from the changed column to it: the lineage is missing a dependency',
                )
            )
        elif (
            not metric.moved and metric.via == 'value' and metric.pure and metric.aggregate in ('sum', 'avg')
        ):
            found.append(
                Finding(
                    'value_without_move',
                    metric.label,
                    f'{metric.label} takes the changed column over as it is, with no filter, join, group or '
                    'expression on the way, and did not move in the run: the lineage claims a dependency '
                    'the SQL does not have',
                )
            )
    return found

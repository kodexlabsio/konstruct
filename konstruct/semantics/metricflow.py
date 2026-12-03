"""dbt's semantic layer (MetricFlow) as the project's business terms.

A team that declares ``revenue`` in dbt's semantic layer has said what revenue is: a measure's
aggregation of an expression over the rows of the dbt model its semantic model reads, with the
filters the metric applies. Each metric becomes a business term of its dbt project, and so does
each measure that no metric shares a name with, beside the terms of ``definitions.yml``:

* its name, label (a label is the term's name, the metric's name a synonym), description and type;
* its formula, composed to the model's columns: a measure's ``agg`` over its ``expr``; a ratio as
  its numerator over its denominator, and a derived metric as its expression over its inputs, each
  input with the filters it applies written into its aggregates. A cumulative or a conversion
  metric, a percentile, a semi-additive measure (one with a ``non_additive_dimension``), and a
  ratio or a derived metric with an input offset in time have no formula SQL can state from the
  model alone, and neither has a metric made of itself, or one whose formula, composed, is larger than
  :data:`MOST_NODES` or nested deeper than :data:`DEEPEST`;
* its filters: each ``filter`` of the metric and of a simple metric's measure input, with
  ``{{ Dimension('order__status') }}``, ``{{ TimeDimension(...) }}`` and ``{{ Entity(...) }}``
  rendered to the column each names, through the entities of the semantic models, and the join to
  each other semantic model a filter reads through an entity. A filter renders in a sandbox that
  has nothing but those functions and ``Metric``: no macro of the project or of a package, none of
  dbt's context (``var``, ``env_var``, ``run_query``, ``adapter``), and a name it does not define
  fails it. A filter that fails, names anything else, or renders to more than
  :data:`LONGEST_FILTER` characters is kept as dbt writes it and is not checked;
* the columns it is bound to. Precision comes first: a metric holds the one column its measure's
  ``expr`` names, when the expression is a column of the model, and only for a simple metric or a
  measure that adds up over every dimension; every other column its formula reads is an input
  (``role: input``), never one that holds it. No other column of the model is bound. The column of
  a primary or unique entity is marked ``semantic_key``: one row of its model per value;
* the dbt project that declares it (``dbt_project``, the project's directory), which is the only
  project its formula is compared in, and the file that declares it.

These are terms the project declares, so they are never approved: they have no status, owner or
approval date, and say where they come from (``declared_in: dbt semantic layer``). Only read, never
run: the manifest gives the YAML, and nothing in it executes but the sandboxed filter templates.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

import sqlglot
from sqlglot import exp
from sqlglot.dialects.dialect import Dialect

from konstruct.core.graph import RELATION_KINDS, Graph, Node
from konstruct.core.sql import PARSE_ERRORS, aggregate_sql

SOURCE = 'dbt semantic layer'
"""What a term of dbt's semantic layer says it comes from."""

MOST_NODES = 4000
"""The most SQL nodes a composed formula may have: a derived metric that reads its input twice,
nested, doubles at each level, and past this has no formula."""
DEEPEST = 120
"""The deepest a composed formula may nest: past this, a chain of metrics made of one another has
no formula, which keeps whatever prints or compares it within Python's recursion limit."""
LONGEST_FILTER = 4000
"""The most characters a filter template, or what it renders to, may have and still be read."""

_REF = re.compile(r'__konstruct_ref_(\d+)__')
_UNRESOLVED = '__konstruct_unresolved__'
_VALUE = '__konstruct_value__'
_HOLDING = frozenset({'sum', 'average', 'min', 'max', 'median'})
_KEYS = frozenset({'primary', 'unique'})
_RELATION = re.compile(r'^__konstruct_rel_(\d+)__$')
# The functions dbt's filter templates call, each a macro of the sandbox that writes the column a
# name gives, or a mark that it names none.
_NAME = re.compile(r'^[a-z0-9_]+$')
_PRELUDE = (
    "{%- macro Dimension(name, entity_path=none) -%}{{ _konstruct_names.get(name|lower, '"
    + _UNRESOLVED
    + "') }}{%- endmacro -%}"
    '{%- macro TimeDimension(name, time_granularity_name=none, entity_path=none, date_part_name=none) -%}'
    "{%- set found = _konstruct_names.get(name|lower, '" + _UNRESOLVED + "') -%}"
    "{%- if time_granularity_name -%}DATE_TRUNC('{{ time_granularity_name|lower }}', {{ found }})"
    '{%- else -%}{{ found }}{%- endif -%}{%- endmacro -%}'
    "{%- macro Entity(name, entity_path=none) -%}{{ _konstruct_entities.get(name|lower, '"
    + _UNRESOLVED
    + "') }}{%- endmacro -%}"
    '{%- macro Metric(name, group_by=none) -%}' + _UNRESOLVED + '{%- endmacro -%}'
)


@dataclass
class LayerTerm:
    """A business term dbt's semantic layer declares: a metric, or a measure no metric is named for."""

    name: str
    """The label, or the name where there is none."""
    metric: str
    """The name dbt gives it."""
    type: str
    """The metric's type (``simple``, ``ratio``, ``derived``, ``cumulative``, ``conversion``), or
    ``measure``."""
    path: str | None
    """The YAML file that declares it."""
    definition: str | None = None
    synonyms: list[str] = field(default_factory=list)
    formula: str | None = None
    """Its formula over the model's columns, by their short names (``SUM(orders.amount)``)."""
    expression: str | None = None
    """The same formula over the warehouse names of the relations, which the graph composes."""
    rows: str | None = None
    """The relation whose rows the formula aggregates, when it reads one."""
    filters: list[str] = field(default_factory=list)
    """The filters it applies, rendered, by the columns' short names."""
    joins: list[str] = field(default_factory=list)
    """The joins its filters read other semantic models through, by the columns' short names
    (``orders.customer_id = customers.customer_id``)."""
    unread: list[str] = field(default_factory=list)
    """Filters that name what no semantic model's columns give, as dbt writes them."""
    note: str | None = None
    """Why it has no formula, when that is something to warn of: a metric made of itself, one too
    large to compose, or a measure of a column its model lacks."""
    lacking: list[str] = field(default_factory=list)
    """The columns its measure reads that the semantic model's relation does not have."""
    holds: list[Node] = field(default_factory=list)
    """The column that holds it."""
    reads: list[Node] = field(default_factory=list)
    """The other columns its formula and filters read."""
    raw: dict[str, Any] = field(default_factory=dict)
    """What dbt declares of it, for showing: its type and the measure, aggregation, expression,
    model and inputs it is made of."""
    package: str | None = None
    """The dbt package that declares it, which is another project's for an installed package."""


@dataclass
class _Composed:
    """A metric's formula over the relations' tokens, the filters of its own and what it reads."""

    tree: exp.Expr | None
    filters: list[exp.Expr] = field(default_factory=list)
    unread: list[str] = field(default_factory=list)
    reads: list[Node] = field(default_factory=list)
    holds: Node | None = None
    rows: Node | None = None
    joins: list[exp.Expr] = field(default_factory=list)
    note: str | None = None
    lacking: list[str] = field(default_factory=list)
    """The columns its measure's expression reads that the semantic model's relation lacks."""
    size: int = 0
    """How many SQL nodes the tree has."""
    depth: int = 0
    """How deep the tree nests."""
    aggregates: int = 0
    """How many aggregates the tree has, outside other aggregates."""
    time: dict[str, str] | None = None
    """The time dimension it aggregates by (``agg_time_dimension``), its column and its
    granularity; for a metric made of others, theirs when they all have one and the same."""


@dataclass
class _Ref:
    """What a placeholder of the filter templates stands for: an expression over one relation's
    columns, the columns it reads, and, for a dimension or an entity, the entity it is reached
    through and that entity's expression in its own semantic model."""

    tree: exp.Expr
    reads: list[Node]
    relation: Node
    entity: str | None = None
    key: str | None = None


def _extent(tree: exp.Expr) -> tuple[int, int, int]:
    """How many nodes ``tree`` has, how deep it nests and how many aggregates it has outside other
    aggregates, read without recursion."""
    size = depth = aggregates = 0
    stack: list[tuple[exp.Expr, int, bool]] = [(tree, 1, False)]
    while stack:
        node, level, inside = stack.pop()
        size += 1
        depth = max(depth, level)
        aggregate = isinstance(node, exp.AggFunc)
        if aggregate and not inside:
            aggregates += 1
        stack += [(child, level + 1, inside or aggregate) for child in node.iter_expressions()]
    return size, depth, aggregates


def _unique(nodes: Iterable[Node]) -> list[Node]:
    return list({n.id: n for n in nodes}.values())


class _Layer:
    """One project's semantic layer read against the graph."""

    def __init__(
        self,
        graph: Graph,
        layer: dict[str, Any],
        dialect: str | None,
        render: Callable[[str], str],
        complete: frozenset[str],
    ) -> None:
        self.graph = graph
        self.complete = complete
        self.layer = layer
        self.dialect = dialect
        self.render_template = render
        self.relations: list[Node] = []
        self.models = {m['name']: m for m in layer['models']}
        self.measures: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
        for model in layer['models']:
            for measure in model['measures']:
                self.measures.setdefault(measure['name'], (model, measure))
        self.metrics = {m['name']: m for m in layer['metrics']}
        self.memo: dict[str, _Composed] = {}
        self.names, self.entities = self._names()
        self._compose_all()

    # Columns

    def relation(self, model: dict[str, Any] | None) -> Node | None:
        node = self.graph.nodes.get(str(model.get('model') or '')) if model is not None else None
        return node if node is not None and node.kind in RELATION_KINDS else None

    def token(self, relation: Node) -> str:
        if relation not in self.relations:
            self.relations.append(relation)
        return f'__konstruct_rel_{self.relations.index(relation)}__'

    def parse(self, text: str) -> exp.Expr | None:
        try:
            tree = sqlglot.parse_one(text, read=self.dialect)
        except PARSE_ERRORS:
            return None
        tree.parent = None
        return tree

    def qualified(self, text: str, relation: Node) -> tuple[exp.Expr, list[Node]] | None:
        """``text``, an expression over ``relation``'s columns, with each column named by the
        relation's token, and the columns it reads; None when it reads a column the relation does
        not have, or does not parse."""
        tree = self.parse(text)
        if tree is None or _extent(tree)[1] > DEEPEST:
            return None
        read: list[Node] = []
        for column in tree.find_all(exp.Column):
            node = self.graph.column(relation.id, column.name)
            if node is None or column.table:
                return None
            if node not in read:
                read.append(node)
        token = self.token(relation)

        def name(item: exp.Expr) -> exp.Expr:
            if isinstance(item, exp.Column):
                node = self.graph.column(relation.id, item.name)
                assert node is not None
                return exp.column(node.name, table=token)
            return item

        return tree.transform(name), read

    def lacking(self, text: str, relation: Node) -> list[str]:
        """The columns ``text`` names that ``relation`` does not have, when the graph holds all the
        relation's columns: none for a relation whose SQL could not be read or selects a star over
        a relation of unknown columns, as the graph then has only the columns its YAML names."""
        tree = self.parse(text)
        if tree is None or relation.relation not in self.complete:
            return []
        names = [c.name for c in tree.find_all(exp.Column) if not c.table]
        return list(dict.fromkeys(n for n in names if self.graph.column(relation.id, n) is None))

    def grains(self, model: dict[str, Any]) -> list[str]:
        """The columns of the model's relation that its entities and dimensions name: the grains a
        metric of it can be asked for at."""
        relation = self.relation(model)
        found: list[str] = []
        for item in [*model['entities'], *model['dimensions']]:
            column = self.graph.column(relation.id, item['expr']) if relation is not None else None
            if column is not None and column.name not in found:
                found.append(column.name)
        return found

    def keys(self) -> list[Node]:
        """The columns of the primary and unique entities of the semantic models: each value one row
        of its model."""
        found: list[Node] = []
        for model in self.layer['models']:
            relation = self.relation(model)
            if relation is None:
                continue
            for entity in model['entities']:
                if (entity['type'] or '').lower() in _KEYS or entity['name'] == model['primary_entity']:
                    column = self.graph.column(relation.id, entity['expr'])
                    if column is not None:
                        found.append(column)
        return found

    def _names(self) -> tuple[dict[str, str], dict[str, str]]:
        """What the filter templates' names give, as placeholders: ``entity__dimension`` the
        dimension's column, through the semantic model where the entity is the primary, unique or
        natural one first and where it is a foreign key after; ``entity`` the entity's column."""
        self.refs: list[_Ref] = []
        dimensions: dict[str, str] = {}
        entities: dict[str, str] = {}
        for own in (True, False):
            for model in self.layer['models']:
                relation = self.relation(model)
                if relation is None:
                    continue
                kinds = {e['name'].lower(): (e['type'] or '').lower() for e in model['entities']}
                for entity in model['entities']:
                    mine = kinds[entity['name'].lower()] in ('primary', 'unique', 'natural') or (
                        entity['name'] == model['primary_entity']
                    )
                    if mine != own:
                        continue
                    key = entity['name'].lower()
                    if key not in entities and (ref := self.placeholder(entity['expr'], relation)):
                        entities[key] = ref
                    for dimension in model['dimensions']:
                        name = f'{key}__{dimension["name"].lower()}'
                        if name not in dimensions and (
                            ref := self.placeholder(dimension['expr'], relation, key, entity['expr'])
                        ):
                            dimensions[name] = ref
                if own and model['primary_entity']:
                    key = model['primary_entity'].lower()
                    for dimension in model['dimensions']:
                        name = f'{key}__{dimension["name"].lower()}'
                        if name not in dimensions and (ref := self.placeholder(dimension['expr'], relation)):
                            dimensions[name] = ref
        return dimensions, entities

    def placeholder(
        self, text: str, relation: Node, entity: str | None = None, key: str | None = None
    ) -> str | None:
        found = self.qualified(text, relation)
        if found is None:
            return None
        self.refs.append(_Ref(found[0], found[1], relation, entity, key))
        return f'__konstruct_ref_{len(self.refs) - 1}__'

    # Filters

    def condition(
        self, template: str, model: dict[str, Any] | None, measure: dict[str, Any] | None = None
    ) -> tuple[exp.Expr, list[Node], list[exp.Expr]] | None:
        """A filter template rendered and parsed, with the columns it reads and the joins to the
        other semantic models it reads through an entity; None for one that names what no semantic
        model gives, does not render or parse, or is too long."""
        if len(template) > LONGEST_FILTER:
            return None
        names = dict(self.names)
        relation = self.relation(model)
        # A measure's own time dimension, else its semantic model's, is what metric_time names.
        time = (measure or {}).get('agg_time_dimension') or (
            model.get('agg_time_dimension') if model is not None else None
        )
        if relation is not None and model is not None and time:
            dimension = next((d for d in model['dimensions'] if d['name'] == time), None)
            ref = self.placeholder(dimension['expr'] if dimension else time, relation)
            if ref is not None:
                names['metric_time'] = ref
        try:
            text = self.render_template(
                _names_set('_konstruct_names', names)
                + _names_set('_konstruct_entities', self.entities)
                + _PRELUDE
                + template
            )
        except ValueError:
            return None
        if len(text) > LONGEST_FILTER or _UNRESOLVED in text or not text.strip():
            return None
        tree = self.parse(text)
        if tree is None or _extent(tree)[1] > DEEPEST:
            return None
        read: list[Node] = []
        used: list[_Ref] = []
        for column in tree.find_all(exp.Column):
            match = _REF.fullmatch(column.name)
            # A column the template writes itself, of no relation it names, or a placeholder no
            # name gave.
            if match is None or column.table or int(match[1]) >= len(self.refs):
                return None
            given = self.refs[int(match[1])]
            used.append(given)
            read += [c for c in given.reads if c not in read]

        def fill(item: exp.Expr) -> exp.Expr:
            match = _REF.fullmatch(item.name) if isinstance(item, exp.Column) else None
            return self.refs[int(match[1])].tree.copy() if match else item

        return tree.transform(fill), read, self.joins(used, model, relation)

    def joins(self, used: list[_Ref], model: dict[str, Any] | None, rows: Node | None) -> list[exp.Expr]:
        """The joins from ``rows``, the relation of the semantic model ``model``, to each other
        relation a filter reads through an entity both semantic models have."""
        found: list[exp.Expr] = []
        if model is None or rows is None:
            return found
        own = {e['name'].lower(): e['expr'] for e in model['entities']}
        for ref in used:
            if ref.relation.id == rows.id or ref.entity is None or ref.key is None or ref.entity not in own:
                continue
            left = self.qualified(own[ref.entity], rows)
            right = self.qualified(ref.key, ref.relation)
            if left is None or right is None:
                continue
            join = exp.EQ(this=left[0], expression=right[0])
            if all(join != j for j in found):
                found.append(join)
        return found

    def filters(
        self,
        templates: list[str],
        model: dict[str, Any] | None,
        into: _Composed,
        measure: dict[str, Any] | None = None,
    ) -> None:
        for template in templates:
            found = self.condition(template, model, measure)
            if found is None:
                into.unread.append(template)
                continue
            into.filters.append(found[0])
            into.reads = _unique([*into.reads, *found[1]])
            into.joins += [j for j in found[2] if all(j != k for k in into.joins)]

    # Metrics

    def measure(self, model: dict[str, Any], measure: dict[str, Any]) -> _Composed:
        relation = self.relation(model)
        agg = measure.get('agg') or ''
        template = aggregate_sql(agg, _VALUE)
        if relation is None:
            return _Composed(None)
        found = self.qualified(measure['expr'], relation)
        if found is None:
            lacking = self.lacking(measure['expr'], relation)
            if not lacking:
                return _Composed(None, rows=relation)
            # Written for another model, or for a column since renamed: dbt parses it, and only a
            # query fails.
            note = (
                f'its expression {measure["expr"]!r} reads {", ".join(lacking)}, which '
                f'{self.graph.label(relation)} does not have'
            )
            return _Composed(None, rows=relation, note=note, lacking=lacking)
        value, read = found
        if measure.get('non_additive'):
            # Semi-additive (a balance at the end of each period): it adds up over every dimension
            # but one, which no formula over the rows states, and no column holds it.
            return _Composed(None, reads=read, rows=relation)
        # A sum, an average or an extreme of a column is that column's value added up; a count of
        # it, or of its true values, is not what the column holds.
        holds = read[0] if isinstance(value, exp.Column) and read and agg in _HOLDING else None
        if template is None:
            return _Composed(None, reads=read, holds=holds, rows=relation)
        tree = self.parse(template)
        assert tree is not None
        for spot in list(tree.find_all(exp.Column)):
            if spot.name == _VALUE:
                spot.replace(value.copy())
        return self.bounded(_Composed(tree, reads=read, holds=holds, rows=relation))

    def bounded(self, composed: _Composed) -> _Composed:
        """``composed`` with the extent of its tree, and no tree when it is too large or deep."""
        if composed.tree is not None:
            composed.size, composed.depth, composed.aggregates = _extent(composed.tree)
            if composed.size > MOST_NODES or composed.depth > DEEPEST:
                composed.note = composed.note or _too_large(composed.size, composed.depth)
                composed.tree = None
        return composed

    def inputs_of(self, metric: dict[str, Any]) -> list[str]:
        """The metrics ``metric`` is made of."""
        names = [metric[k]['name'] for k in ('numerator', 'denominator') if metric[k]]
        names += [i['name'] for i in metric['inputs']]
        source = metric['cumulative'] or (metric['measure'] if metric['type'] != 'simple' else None)
        if source is not None and source['name'] not in self.measures:
            names.append(source['name'])
        return [n for n in names if n in self.metrics]

    def _compose_all(self) -> None:
        """Compose every metric after the metrics it is made of, without recursion: a chain of a
        thousand derived metrics is as deep as one. A metric made of itself, through any chain,
        has no formula, and neither has one made of it."""
        state: dict[str, bool] = {}  # False while its inputs are composed, True once it is
        cyclic: set[str] = set()
        for start in self.metrics:
            if start in state:
                continue
            state[start] = False
            stack = [(start, iter(self.inputs_of(self.metrics[start])))]
            while stack:
                name, pending = stack[-1]
                child = next(pending, None)
                if child is None:
                    stack.pop()
                    state[name] = True
                    self.memo[name] = self.compose(name, cyclic)
                elif child not in state:
                    state[child] = False
                    stack.append((child, iter(self.inputs_of(self.metrics[child]))))
                elif not state[child]:
                    names = [n for n, _ in stack]
                    cyclic.update(names[names.index(child) :])

    def composed(self, name: str) -> _Composed:
        """A metric's composition, once :meth:`_compose_all` has made it; none for a metric not
        yet composed, which is one on a cycle."""
        return self.memo.get(name) or _Composed(None)

    def compose(self, name: str, cyclic: set[str]) -> _Composed:
        metric = self.metrics[name]
        kind = metric['type']
        if name in cyclic:
            result = _Composed(None, note='it is made of itself, through the metrics it reads')
            self.filters(metric['filters'], None, result)
            return result
        result = _Composed(None)
        model: dict[str, Any] | None = None
        measure: dict[str, Any] | None = None
        parts: list[_Composed] = []
        if kind == 'simple' and metric['measure'] is not None and metric['measure']['name'] in self.measures:
            model, measure = self.measures[metric['measure']['name']]
            result = self.measure(model, measure)
            templates = metric['filters'] + metric['measure']['filters']
        elif kind == 'simple' and metric['aggregation'] is not None:
            model = self.models.get(str(metric['aggregation']['semantic_model']))
            aggregation = metric['aggregation']
            measure = {
                'agg': aggregation['agg'],
                'expr': metric['expr'] or name,
                'non_additive': aggregation['non_additive'],
                'agg_time_dimension': aggregation['agg_time_dimension'],
            }
            if model is not None:
                result = self.measure(model, measure)
            templates = metric['filters']
        elif kind == 'ratio' and metric['numerator'] and metric['denominator']:
            parts = [self.input(metric[k]) for k in ('numerator', 'denominator')]
            result = self.combined(parts)
            # An input offset in time (last year's revenue) is not the model's rows as they are.
            offset = any(metric[k]['offset'] for k in ('numerator', 'denominator'))
            if all(p.tree is not None for p in parts) and not offset:
                assert parts[0].tree is not None and parts[1].tree is not None
                if sum(p.size for p in parts) > MOST_NODES:
                    result.note = _too_large(sum(p.size for p in parts), 0)
                else:
                    numerator: exp.Expr = exp.Paren(this=parts[0].tree.copy())
                    if Dialect.get_or_raise(self.dialect).TYPED_DIVISION:
                        # MetricFlow divides as a double: where integers divide to an integer
                        # (Postgres, Redshift), the numerator is cast so the formula does too.
                        numerator = exp.Cast(this=numerator, to=exp.DataType.build('double'))
                    # MetricFlow divides by NULLIF(denominator, 0): a group with none has no ratio,
                    # rather than an infinity or a division error.
                    denominator = exp.Nullif(
                        this=exp.Paren(this=parts[1].tree.copy()), expression=exp.Literal.number(0)
                    )
                    result.tree = exp.Div(this=numerator, expression=denominator)
            templates = metric['filters']
        elif kind == 'derived' and metric['inputs'] and metric['expr']:
            named = {(i['alias'] or i['name']).lower(): (i, self.input(i)) for i in metric['inputs']}
            parts = [p for _, p in named.values()]
            result = self.combined(parts)
            tree = self.parse(metric['expr'])
            if tree is not None and not any(i['offset'] for i, _ in named.values()):
                spots = list(tree.find_all(exp.Column))
                divisions = list(tree.find_all(exp.Div))
                found = [named.get(c.name.lower()) for c in spots]
                if any(p is None or p[1].tree is None for p in found) or any(c.table for c in spots):
                    tree = None
                elif (size := sum(p[1].size for p in found if p is not None)) > MOST_NODES:
                    result.note = _too_large(size, 0)
                    tree = None
                else:
                    for column, part in zip(spots, found, strict=True):
                        assert part is not None and part[1].tree is not None
                        column.replace(exp.Paren(this=part[1].tree.copy()))
                    for division in divisions:
                        _by_nullif(division)
                result.tree = tree
            else:
                result.tree = None
            templates = metric['filters']
        else:
            # A cumulative or a conversion metric: what it reads, and no formula.
            source = metric['cumulative'] or metric['measure']
            if source is not None and source['name'] in self.measures:
                model, measure = self.measures[source['name']]
                base = self.measure(model, measure)
                result = _Composed(None, reads=base.reads, rows=base.rows)
            elif source is not None:
                base = self.composed(source['name'])
                result = _Composed(
                    None, reads=base.reads, rows=base.rows, joins=list(base.joins), time=base.time
                )
            templates = metric['filters']
        if result.tree is not None and result.rows is None and any(_rowless(p) for p in parts):
            # An aggregate of no column (SUM(1), COUNT(*)) over the rows of one of several semantic
            # models: a formula over columns cannot say whose rows it counts.
            result.tree = None
        self.filters(templates, model, result, measure)
        if kind != 'simple' or metric.get('windowed'):
            result.holds = None
        if model is not None:
            result.time = self.time(model, measure)
        elif parts:
            times = [p.time for p in parts]
            result.time = times[0] if all(t == times[0] for t in times) else None
        return self.bounded(result)

    def time(self, model: dict[str, Any], measure: dict[str, Any] | None) -> dict[str, str] | None:
        """The time dimension a measure of ``model`` aggregates by: its own, else its semantic
        model's default; with its column and granularity."""
        name = (measure or {}).get('agg_time_dimension') or model.get('agg_time_dimension')
        dimension = next((d for d in model['dimensions'] if d['name'] == name), None) if name else None
        if dimension is None:
            return None
        found = {'dimension': str(name), 'column': str(dimension['expr'])}
        if dimension.get('granularity'):
            found['granularity'] = str(dimension['granularity'])
        return found

    def combined(self, parts: list[_Composed]) -> _Composed:
        """What a metric made of ``parts`` reads, joins and aggregates the rows of, with no tree
        yet."""
        joins: list[exp.Expr] = []
        for part in parts:
            joins += [j for j in part.joins if all(j != k for k in joins)]
        # An input too large once its filters are written in is this metric's to warn of.
        notes = [p.note for p in parts if p.note]
        return _Composed(
            None,
            reads=_unique(c for p in parts for c in p.reads),
            rows=_same_rows(parts),
            joins=joins,
            note=notes[0] if notes else None,
        )

    def input(self, given: dict[str, Any]) -> _Composed:
        """An input metric with its own filters and those the metric applies to it written into its
        aggregates: ``SUM(CASE WHEN status = 'completed' THEN amount END)``."""
        base = self.composed(given['name'])
        extra = _Composed(None)
        model = measure = None
        metric = self.metrics.get(given['name'])
        if (
            metric is not None
            and metric['measure'] is not None
            and metric['measure']['name'] in self.measures
        ):
            model, measure = self.measures[metric['measure']['name']]
        self.filters(given['filters'], model, extra, measure)
        conditions = base.filters + extra.filters
        reads = _unique([*base.reads, *extra.reads])
        joins = [*base.joins, *(j for j in extra.joins if all(j != k for k in base.joins))]
        if base.tree is None or base.unread or extra.unread:
            return _Composed(None, reads=reads, rows=base.rows, joins=joins, time=base.time)
        written = sum(_extent(c)[0] for c in conditions) + 2 if conditions else 0
        if base.size + base.aggregates * written > MOST_NODES:
            return _Composed(
                None,
                reads=reads,
                rows=base.rows,
                joins=joins,
                note=_too_large(base.size + base.aggregates * written, 0),
                time=base.time,
            )
        return self.bounded(
            _Composed(
                _filtered(base.tree, conditions), reads=reads, rows=base.rows, joins=joins, time=base.time
            )
        )

    # Text

    def text(self, tree: exp.Expr, qualified: bool) -> str | None:
        def name(node: exp.Expr) -> exp.Expr:
            if isinstance(node, exp.Column) and (match := _RELATION.match(node.table)):
                relation = self.relations[int(match[1])]
                if not qualified:
                    return exp.column(node.name, table=self.graph.label(relation))
                if not relation.relation:
                    raise LookupError(relation.id)
                *prefix, table = relation.relation.split('.')
                return exp.column(node.name, table, *reversed(prefix))
            return node

        try:
            return tree.copy().transform(name).sql(dialect=self.dialect)
        except LookupError:
            return None

    def term(self, name: str, entry: dict[str, Any], kind: str, composed: _Composed) -> LayerTerm:
        label = entry.get('label')
        term = LayerTerm(
            name=str(label or name),
            metric=name,
            type=kind,
            path=entry.get('path'),
            definition=entry.get('description'),
            synonyms=[name] if label and label != name else [],
        )
        if composed.tree is not None:
            term.formula = self.text(composed.tree, qualified=False)
            term.expression = self.text(composed.tree, qualified=True)
        term.filters = [t for f in composed.filters if (t := self.text(f, qualified=False))]
        term.joins = [t for j in composed.joins if (t := self.text(j, qualified=False))]
        term.unread = composed.unread
        term.note = composed.note
        term.lacking = composed.lacking
        term.holds = [composed.holds] if composed.holds is not None else []
        term.reads = [c for c in composed.reads if c not in term.holds]
        term.rows = composed.rows.id if composed.rows is not None else None
        return term


def _too_large(size: int, depth: int) -> str:
    if depth > DEEPEST:
        return f'its formula, composed, nests {depth} levels deep, more than the {DEEPEST} Konstruct states'
    return f'its formula, composed, has {size} SQL nodes, more than the {MOST_NODES} Konstruct states'


def _names_set(name: str, values: dict[str, str]) -> str:
    """A Jinja statement that sets ``name`` to ``values``: names dbt allows (letters, digits and
    underscores) to placeholders Konstruct writes, so nothing of the project's is written into the
    template but the filter itself."""
    pairs = ', '.join(
        f"'{k}': '{v}'" for k, v in sorted(values.items()) if _NAME.match(k) and _REF.fullmatch(v)
    )
    return '{%- set ' + name + ' = {' + pairs + '} -%}'


def _filtered(tree: exp.Expr, conditions: list[exp.Expr]) -> exp.Expr:
    """``tree`` with ``conditions`` written into each of its aggregates."""
    if not conditions:
        return tree.copy()
    condition = exp.and_(*(c.copy() for c in conditions)) if len(conditions) > 1 else conditions[0].copy()

    def write(node: exp.Expr) -> exp.Expr:
        if not isinstance(node, exp.AggFunc) or node.find_ancestor(exp.AggFunc) is not None:
            return node
        value = node.this
        if isinstance(value, exp.Distinct) and value.expressions:
            value.set('expressions', [_case(condition, value.expressions[0]), *value.expressions[1:]])
        elif isinstance(value, exp.Star) or value is None:
            node.set('this', _case(condition, exp.Literal.number(1)))
        else:
            node.set('this', _case(condition, value))
        return node

    return tree.copy().transform(write, copy=False)


def _by_nullif(division: exp.Div) -> None:
    """Divide by ``NULLIF(denominator, 0)``, as a ratio metric does: a group with none has no value,
    rather than an infinity or a division error."""
    divisor = division.expression
    if isinstance(divisor, exp.Nullif) or (
        isinstance(divisor, exp.Literal) and divisor.this not in ('0', '0.0')
    ):
        return
    division.set('expression', exp.Nullif(this=divisor, expression=exp.Literal.number(0)))


def _case(condition: exp.Expr, value: exp.Expr) -> exp.Expr:
    return exp.Case(ifs=[exp.If(this=condition.copy(), true=value.copy())])


def _rowless(part: _Composed) -> bool:
    """Whether an input's formula has an aggregate that reads no column, which counts the rows of
    its semantic model's relation without naming it."""
    return part.tree is not None and any(not agg.find(exp.Column) for agg in part.tree.find_all(exp.AggFunc))


def _same_rows(parts: list[_Composed]) -> Node | None:
    rows = {p.rows.id: p.rows for p in parts if p.rows is not None}
    return next(iter(rows.values())) if len(rows) == 1 and all(p.rows is not None for p in parts) else None


def terms(
    graph: Graph, layer: dict[str, Any], dialect: str | None, complete: frozenset[str]
) -> tuple[list[LayerTerm], list[Node]]:
    """The business terms of one project's semantic layer (:func:`konstruct.inputs.dbt.semantic_layer`):
    each metric, then each measure that no metric shares a name with and no simple metric gives
    unfiltered under another name; and the columns of its primary and unique entities. ``complete``
    holds the relations whose every column the graph has."""
    from konstruct.inputs.jinja import Renderer
    from konstruct.semantics.definitions import slug

    # A filter template sees only what the prelude defines: no macro, and nothing of dbt's. Each
    # renders with a budget of its own, so that one that does too much work costs no other its read.
    read = _Layer(graph, layer, dialect, lambda text: Renderer.bare().render(text), complete)
    found: list[LayerTerm] = []
    for metric in layer['metrics']:
        composed = read.composed(metric['name'])
        term = read.term(metric['name'], metric, metric['type'], composed)
        term.raw = _raw(metric, read)
        if composed.time is not None:
            term.raw['time'] = composed.time
        term.package = metric.get('package')
        found.append(term)
    # Two labels of the layer that differ only in punctuation (Food Revenue and Food Revenue %):
    # the metric's own name, which dbt keeps unique, names each but the first.
    labelled: set[str] = set()
    for term in found:
        if slug(term.name) in labelled and term.name != term.metric:
            term.synonyms, term.name = [term.name], term.metric
        labelled.add(slug(term.name))

    taken = {slug(m['name']) for m in layer['metrics']} | {slug(t.name) for t in found}
    # A simple metric over a measure, with no filter, is that measure under another name.
    taken |= {
        slug(m['measure']['name'])
        for m in layer['metrics']
        if m['type'] == 'simple'
        and m['measure'] is not None
        and not m['filters']
        and not m['measure']['filters']
    }
    for model in layer['models']:
        for measure in model['measures']:
            names = {slug(measure['name']), slug(measure.get('label') or measure['name'])}
            if names & taken:
                continue
            taken |= names
            composed = read.bounded(read.measure(model, measure))
            entry = {**measure, 'path': model['path']}
            term = read.term(measure['name'], entry, 'measure', composed)
            term.raw = {
                'type': 'measure',
                'semantic_model': model['name'],
                'model': model['model'],
                'agg': measure['agg'],
                'expr': measure['expr'],
                'dimensions': read.grains(model),
            }
            term.raw = {k: v for k, v in term.raw.items() if v not in (None, '', [])}
            found.append(term)
    return found, read.keys()


def _raw(metric: dict[str, Any], read: _Layer) -> dict[str, Any]:
    """What dbt declares a metric of, for showing."""
    raw: dict[str, Any] = {'type': metric['type']}
    measure = metric['measure']
    if measure is not None:
        raw['measure'] = measure['name']
        pair = read.measures.get(measure['name'])
        if pair is not None:
            owner, found = pair
            raw.update(
                semantic_model=owner['name'],
                model=owner['model'],
                agg=found['agg'],
                expr=found['expr'],
                dimensions=read.grains(owner),
            )
    elif metric['aggregation'] is not None:
        model = read.models.get(str(metric['aggregation']['semantic_model']))
        raw.update(
            semantic_model=metric['aggregation']['semantic_model'],
            model=model['model'] if model else None,
            agg=metric['aggregation']['agg'],
            expr=metric['expr'] or metric['name'],
            dimensions=read.grains(model) if model else None,
        )
    for key in ('numerator', 'denominator'):
        if metric[key] is not None:
            raw[key] = metric[key]['name']
    if metric['inputs']:
        raw['expr'] = metric['expr']
        raw['inputs'] = [i['name'] for i in metric['inputs']]
    if metric['cumulative'] is not None:
        raw['metric'] = metric['cumulative']['name']
    return {k: v for k, v in raw.items() if v not in (None, '', [])}


def attach(
    graph: Graph,
    found: list[LayerTerm],
    keys: list[Node],
    project: str,
    *,
    path: str = '.',
    shared: frozenset[str] = frozenset(),
) -> int:
    """Add ``found``, the terms of the dbt project ``project`` in the directory ``path``, to
    ``graph`` as term nodes with ``defines`` edges, mark ``keys``, the columns of its semantic
    models' primary and unique entities, ``semantic_key``, and return how many terms were added.

    A term of definitions.yml, a vocabulary or Ossie of the same name is the project's own
    definition: the term is left out with a warning, as is each filter that could not be read. A
    name in ``shared``, which another dbt project's semantic layer declares too, is a term of each
    project: its id names the project (``term.revenue.shop``)."""
    from konstruct.semantics.definitions import slug

    for column in keys:
        column.attrs['semantic_key'] = True
    count = 0
    for term in found:
        where = f'dbt: {term.path or project}: {term.type} {term.metric!r}'
        key = slug(term.name)
        if f'term.{key}' in graph.nodes and not graph.nodes[f'term.{key}'].attrs.get('dbt_metric'):
            graph.warn(f'{where} has the name of a term already defined; that term is kept')
            continue
        node_id = f'term.{key}.{slug(path if path != "." else project)}' if key in shared else f'term.{key}'
        if node_id in graph.nodes:
            graph.warn(f'{where} has the name of a term already defined; that term is kept')
            continue
        for text in term.unread:
            graph.warn(f'{where}: filter {text!r} names nothing a semantic model gives; not checked')
        if term.note:
            graph.warn(f'{where}: {term.note}; it has no formula')
        attrs: dict[str, Any] = {
            'kind': 'measure',
            'declared_in': SOURCE,
            'dbt_project': path,
            'synonyms': term.synonyms,
            'formula': term.formula,
            'filters': term.filters,
            'joins': term.joins,
            'unread_filters': term.unread,
            'lacking_columns': term.lacking,
            'metric_expression': term.expression,
            'metric_rows': term.rows,
            'dbt_metric': {'name': term.metric, **term.raw},
        }
        if term.package and term.package != project:
            # An installed package's metric: dbt deps brought it in, not the project's own people.
            attrs['dbt_metric']['package'] = term.package
        graph.add_node(
            Node(
                node_id,
                'term',
                term.name,
                description=term.definition,
                path=term.path,
                origins=['dbt'],
                attrs={k: v for k, v in attrs.items() if v not in (None, [], '')},
            )
        )
        for column in term.holds:
            graph.add_edge(node_id, column.id, 'defines')
        # The other columns a metric reads are its inputs; none of them holds it.
        for column in term.reads:
            graph.add_edge(node_id, column.id, 'defines', role='input')
        count += 1
    return count


def project_of(graph: Graph) -> Callable[[Node], str | None]:
    """The dbt project a relation or column belongs to, as the directory of the project that
    declares it (``dbt_project`` on a term of its semantic layer), or None for one no dbt project
    declares: the innermost project whose directory holds the file that declares it."""
    roots = sorted(
        {
            str(s['path'])
            for s in graph.meta.get('sources') or []
            if isinstance(s, dict) and s.get('input') == 'dbt' and isinstance(s.get('path'), str)
        },
        key=len,
        reverse=True,
    )
    found: dict[str, str | None] = {}

    def of(node: Node) -> str | None:
        owner = graph.parent_of(node) if node.kind == 'column' else node
        if owner is None:
            return None
        if owner.id not in found:
            file = owner.path or ''
            found[owner.id] = next(
                (r for r in roots if r == '.' or (file and (file == r or file.startswith(r + '/')))), None
            )
        return found[owner.id]

    return of

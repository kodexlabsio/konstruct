"""The ontology of a data stack, derived from its graph: what the business objects are, what is
measured about them, how they relate, where each measure comes from, how far to trust it, and the
rules the build holds it to.

Most of it is read from the code rather than declared:

- **Entities** are the business objects (customer, order, payment). An identifier-like column
  (``customer_id``, ``id``, ``order_key``) with a dbt ``unique`` test, or a single-column primary
  key or Iceberg identifier field, is the key of an entity named after the key (``customer_id`` is
  the key of *customer*; a bare ``id`` takes the relation's name); the relations keyed by it hold
  one row per instance. A term of kind ``entity`` in ``definitions.yml`` names one explicitly, and
  a measure's grain (``one row per customer``) finds the key of the entity it names.
- **Measures** are business terms with a formula: a term of kind ``measure``, or one whose bound
  columns are computed. Each bound column carries its formula composed down to source columns,
  the sources it reaches and how many of the edges on the way ``konstruct verify`` confirmed.
- **Relationships** link entities: a dbt ``relationships`` test, or a join that matches one
  entity's column to another entity's key, says that an order belongs to a customer. Cardinality
  is claimed only when the key is known to be unique.
- **Rules** are what the build holds the ontology to; a violation is a build warning, so
  ``konstruct build --strict`` fails on it.

Every entity, measure and relationship carries a confidence, the strongest that its evidence
supports and never more:

- ``verified``: ``konstruct verify`` checked it against the warehouse's data (every key column of
  an entity unique and never null, every value of a relationship's referring column found in the
  key it refers to, every lineage edge of a measure's columns confirmed);
- ``declared``: a person stated it, in a dbt test or constraint, a primary key or identifier
  field, ``definitions.yml``, a vocabulary or an Ossie model;
- ``inferred``: Konstruct read it from the code alone: an identifier's name and a grain, a join
  in SQL, or an ontology pack bound to tables by their names.

``konstruct build`` writes the result to ``ontology.yml`` beside the graph.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import sqlglot
import yaml
from sqlglot import exp

from konstruct.core import jsonio
from konstruct.core.graph import RELATION_KINDS, Graph, Node
from konstruct.core.sql import PARSE_ERRORS

if TYPE_CHECKING:
    from konstruct.analysis.explain import Explainer
    from konstruct.interfaces.layout import Style

ONTOLOGY_VERSION = 1

CONFIDENCES = ('verified', 'declared', 'inferred')
"""The confidences a fact can carry, strongest first."""

# An identifier suffix: ``_id``, ``_key``, ``_pk`` or ``_sk`` in any case, or camelCase ``Id``/``Key``.
# A bare lower-case ``id`` ending a word (``paid``, ``valid``, ``uuid``) is not one.
_ID_SUFFIX = re.compile(
    r'(?:(?i:_(?:id|key|pk|sk|uuid|guid))|(?<=[a-z0-9])(?:Id|ID|Key|Uuid|UUID|Guid|GUID))$'
)
_ID_WORDS = frozenset({'id', 'key', 'pk', 'sk', 'uuid', 'guid', 'oid', 'rowid'})
_LAYER_PREFIX = re.compile(r'^(?:stg|int|dim|fct|fact|raw|base|src|mart|rpt)_', re.IGNORECASE)
_GRAIN = re.compile(r'one row per (?:each )?([a-z][a-z0-9 _-]*)', re.IGNORECASE)
# Words that qualify a grain rather than name its entity: one row per order *per day*.
_GRAIN_END = re.compile(r'\s+(?:per|and|by|for|in|with|on|at)\s.*$', re.IGNORECASE)


@dataclass
class Entity:
    """A business object, such as a customer or an order."""

    name: str
    """The entity's name, singular and lower case (``customer``)."""
    key: str
    """The name of the column that identifies one instance (``customer_id``); when relations name
    it differently, the most common name."""
    keys: list[str] = field(default_factory=list)
    """The key column of each relation, by label (``customers.customer_id``)."""
    relations: list[str] = field(default_factory=list)
    """The relations that hold one row per instance, by label."""
    evidence: list[str] = field(default_factory=list)
    """Why it is an entity: the tests, primary keys, identifier fields, terms and grains that say so."""
    term: str | None = None
    """The business term that names it, if one does."""
    description: str | None = None
    """The term's definition, if one names it."""
    confidence: str = 'inferred'
    """As trusted as its least trusted key: ``verified`` when ``konstruct verify`` found every one
    of its key columns unique and never null; ``declared`` when a test, constraint, primary key,
    identifier field, Ossie model or term of kind entity states every one of them; ``inferred``
    when only names, a grain or an ontology pack show one of them."""
    check: str | None = None
    """``confirmed`` or ``failed``: what ``konstruct verify`` found of its key columns in the
    warehouse, with the detail in ``evidence``; left out when it checked none."""
    key_ids: list[str] = field(default_factory=list, repr=False)
    """The graph ids of the key columns, for tools; not written to ``ontology.yml``."""
    unique_ids: list[str] = field(default_factory=list, repr=False)
    """The graph ids of the key columns known to be unique (by a ``unique`` test, a primary key,
    an identifier field or an Ossie primary key), for tools; not written to ``ontology.yml``. A key
    named only by a term is not among them."""


@dataclass
class MeasureColumn:
    """One column that holds a measure, with its formula and how far to trust it."""

    column: str
    """The column, by label (``customers.customer_lifetime_value``)."""
    formula: str | None
    """The column's formula composed down to source columns, if it could be composed."""
    sources: list[str] = field(default_factory=list)
    """The source columns the formula reaches."""
    complete: bool = True
    """False when some column on the way had no expression, so the formula stops short of source."""
    verified: int = 0
    """Lineage edges on the way to source that ``konstruct verify`` confirmed."""
    edges: int = 0
    """Lineage edges on the way to source."""
    usage: int | None = None
    """The column's usage score from query history (0 to 100), when usage is on."""
    id: str | None = field(default=None, repr=False)
    """The column's graph id, for tools; not written to ``ontology.yml``."""


@dataclass
class Measure:
    """A business term with a formula: what is measured, how, and on whose authority."""

    name: str
    """The term's name."""
    definition: str | None = None
    """The agreed wording."""
    status: str = 'draft'
    """``draft``, ``agreed``, ``approved`` or ``retired``."""
    owner: str | None = None
    """Who owns the definition."""
    approved: str | None = None
    """When it was approved."""
    entity: str | None = None
    """The entity its grain names (``one row per customer`` gives ``customer``)."""
    grain: str | None = None
    """The term's grain as written."""
    unit: str | None = None
    """Its unit, such as ``currency``."""
    currency: str | None = None
    """Its currency, for a monetary measure."""
    filters: list[str] = field(default_factory=list)
    """Filters any answer must apply."""
    columns: list[MeasureColumn] = field(default_factory=list)
    """The columns that hold it, each with its formula."""
    path: str | None = None
    """The file that defines it, with the line."""
    expression: str | None = None
    """For a measure defined as a metric in an Apache Ossie model, the metric's own expression; its
    columns are then the columns the expression reads."""
    confidence: str = 'inferred'
    """``verified`` when ``konstruct verify`` confirmed every lineage edge from its columns to
    source; ``declared`` when ``definitions.yml``, a vocabulary or an Ossie model defines it;
    ``inferred`` when an ontology pack bound it to the project's tables by their names."""
    evidence: list[str] = field(default_factory=list)
    """Where it comes from and what checked it."""


@dataclass
class Relationship:
    """One entity referring to another, such as an order belonging to a customer."""

    source: str
    """The entity that refers (``order``)."""
    target: str
    """The entity referred to (``customer``)."""
    via: str
    """The columns that join them (``orders.customer_id = customers.customer_id``)."""
    cardinality: str | None = None
    """``many-to-one``, or ``one-to-one`` when both columns are unique; left out when the target
    column is not known to be unique, so the relationship is claimed without its cardinality."""
    tested: bool = False
    """Whether a dbt ``relationships`` test vouches for it, rather than only a join."""
    evidence: list[str] = field(default_factory=list)
    """The tests and joins that show it, and what ``konstruct verify`` found."""
    confidence: str = 'inferred'
    """``verified`` when ``konstruct verify`` found every value of the referring column in the
    key it refers to, and that key unique; ``declared`` when a dbt ``relationships`` test or an
    Ossie model states it; ``inferred`` when only a join or an ontology pack shows it."""
    check: str | None = None
    """``confirmed`` or ``failed``: what ``konstruct verify`` found in the warehouse, with the
    detail in ``evidence``; left out when it did not check it."""
    columns: tuple[str, str] | None = field(default=None, repr=False)
    """The graph ids of the joining columns in ``via``, for tools; not written to ``ontology.yml``."""


@dataclass
class Concept:
    """A business term in the concept hierarchy: what it is a kind of, and what are kinds of it."""

    name: str
    """The term's name."""
    broader: list[str] = field(default_factory=list)
    """The wider concepts it is a kind of."""
    narrower: list[str] = field(default_factory=list)
    """The concepts that are kinds of it."""


@dataclass
class Rule:
    """A rule the build holds the ontology to, with what breaks it now."""

    name: str
    """A short identifier (``one-formula-per-measure``)."""
    description: str
    """What the rule requires."""
    violations: list[str] = field(default_factory=list)
    """What breaks it in this build; each is also a build warning."""


@dataclass
class ColumnTests:
    """The dbt tests that vouch for a column on every row, by what they say."""

    unique: dict[str, list[str]] = field(default_factory=dict)
    """The ids of the ``unique`` tests on each column, by column id."""
    not_null: dict[str, list[str]] = field(default_factory=dict)
    """The ids of the ``not_null`` tests on each column."""
    links: dict[tuple[str, str], list[str]] = field(default_factory=dict)
    """The ids of the ``relationships`` tests, by the referring and the referred column id."""


@dataclass
class Ontology:
    """Entities, measures, relationships and rules, derived from one graph."""

    entities: list[Entity] = field(default_factory=list)
    """The business objects."""
    measures: list[Measure] = field(default_factory=list)
    """The business terms with a formula."""
    relationships: list[Relationship] = field(default_factory=list)
    """How the entities refer to each other."""
    rules: list[Rule] = field(default_factory=list)
    """The rules and their violations."""
    concepts: list[Concept] = field(default_factory=list)
    """The concept hierarchy: each term with a broader or narrower term."""
    unique_ids: frozenset[str] = field(default_factory=frozenset, repr=False)
    """The graph ids of the columns a test, a primary key or an identifier field shows unique,
    for tools; not written to ``ontology.yml``."""
    tests: ColumnTests = field(default_factory=ColumnTests, repr=False)
    """The tests that vouch for columns and relationships, with their ids, for tools; not written to
    ``ontology.yml``."""

    @property
    def violations(self) -> list[str]:
        """Every rule violation, each prefixed with its rule."""
        return [f'{rule.name}: {v}' for rule in self.rules for v in rule.violations]

    def text(self, style: Style | None = None) -> str:
        """The result as the CLI prints it: plain text, as ``str()`` gives, or drawn for a
        terminal with ``style``."""
        from konstruct.interfaces.render import ontology_lines, show

        return show(ontology_lines, self, style)

    def __str__(self) -> str:
        return self.text()

    def to_dict(self) -> dict[str, Any]:
        return {
            'version': ONTOLOGY_VERSION,
            'entities': [compact(asdict(e)) for e in self.entities],
            'measures': [
                {
                    **compact({k: v for k, v in asdict(m).items() if k != 'columns'}),
                    'columns': [compact(asdict(c)) for c in m.columns],
                }
                for m in self.measures
            ],
            'relationships': [compact(asdict(r)) for r in self.relationships],
            **({'concepts': [compact(asdict(c)) for c in self.concepts]} if self.concepts else {}),
            'rules': [
                {'name': r.name, 'description': r.description, 'violations': r.violations} for r in self.rules
            ],
        }

    def to_yaml(self) -> str:
        """The ontology as the YAML written to ``ontology.yml``."""
        header = '# Derived by Konstruct from the data stack; regenerated on every build.\n'
        return header + yaml.safe_dump(self.to_dict(), sort_keys=False, allow_unicode=True, width=100)

    def write(self, path: Path) -> Path:
        """Write the ontology to ``path`` as YAML and return ``path``."""
        jsonio.write_text(path, self.to_yaml())
        return path

    def entity(self, name: str) -> Entity | None:
        """The entity called ``name``, or named by the term ``name``; case, spaces, hyphens and
        underscores are not told apart, and a plural finds the singular."""
        return next((e for e in self.entities if name_matches(name, e.name, e.term)), None)

    def measure(self, name: str) -> Measure | None:
        """The measure called ``name``, matched as :meth:`entity` matches."""
        return next((m for m in self.measures if name_matches(name, m.name)), None)

    def entity_of(self, graph: Graph, relation: Node) -> Entity | None:
        """The entity whose instances ``relation`` holds one row each of, as relationships read it
        (see :func:`holder`)."""
        keyed = {e.name: e for e in self.entities for i in e.key_ids if i.startswith(f'{relation.id}#')}
        name = holder(keyed, graph.label(relation))
        return keyed[name] if name is not None else None


INFORMATIONAL_KEYS = frozenset(
    {
        'snowflake',
        'bigquery',
        'redshift',
        'databricks',
        'spark',
        'hive',
        'trino',
        'athena',
        # ClickHouse's PRIMARY KEY is the order rows are sorted in, not a uniqueness constraint.
        'clickhouse',
        # T-SQL, as the project's dialect, is Synapse and Fabric too, whose keys are NOT ENFORCED.
        'tsql',
        'synapse',
        'fabric',
    }
)
"""SQL dialects where a primary key is informational: declared, never checked. A project names one
dialect, so its relations are taken to be in it (keying this by each relation's warehouse is to
come)."""


def enforced_key(graph: Graph, relation: Node) -> list[str]:
    """The columns, lower case, of ``relation``'s primary key when something enforces it: the
    warehouse, which the warehouses of :data:`INFORMATIONAL_KEYS` never do, and for a dbt model only
    an enforced contract (``primary_key_enforced``). Empty when nothing does. An Iceberg table's
    identifier fields are never enforced. A key nothing enforces says a column is unique, and
    nothing makes it so."""
    primary = [str(c).lower() for c in relation.attrs.get('primary_key') or []]
    if not primary or str(graph.meta.get('dialect') or 'duckdb') in INFORMATIONAL_KEYS:
        return []
    if 'dbt' in relation.origins and not relation.attrs.get('primary_key_enforced'):
        return []
    return primary


def fails_on_any_row(test: Node) -> bool:
    """Whether ``test`` fails when a single row breaks it, so that passing guarantees it: not one
    with ``severity: warn``, whose failures only warn, nor one whose ``error_if`` threshold lets
    some rows fail (``>10``). Nor one that is not dbt's own test of its name: another package's
    (``namespace``), or one a macro of the project or a package replaces (``test_macro``), whose
    SQL can pass on any rows; nor one whose ``fail_calc`` counts the failures as something else
    than ``count(*)``, or whose ``limit`` fetches no failing row."""
    severity = str(test.attrs.get('severity') or 'error').strip().lower()
    threshold = str(test.attrs.get('error_if') or '!= 0').replace(' ', '')
    limit = test.attrs.get('limit')
    return (
        severity != 'warn'
        and threshold in ('!=0', '>0', '>=1')
        and not test.attrs.get('namespace')
        and not test.attrs.get('test_macro')
        and not test.attrs.get('fail_calc')
        and (limit is None or (isinstance(limit, int) and not isinstance(limit, bool) and limit >= 1))
    )


def holds_on_every_row(test: Node) -> bool:
    """Whether passing ``test`` says something of every row of its column: it fails when a single
    row breaks it (:func:`fails_on_any_row`), and has no ``where`` config (``is_current``), which
    holds only on the rows it selects."""
    return not test.attrs.get('where') and fails_on_any_row(test)


def unique_tested(graph: Graph, test: Node) -> list[Node]:
    """The columns ``test`` shows unique on every row: those of a ``unique`` test that holds on
    every row (:func:`holds_on_every_row`)."""
    if test.attrs.get('test') != 'unique' or not holds_on_every_row(test):
        return []
    found = []
    for edge in graph.out_edges(test.id, 'tests'):
        column = graph.nodes.get(edge.target)
        if edge.attrs.get('role') is None and column is not None and column.kind == 'column':
            found.append(column)
    return found


def column_tests(graph: Graph) -> ColumnTests:
    """The ``unique``, ``not_null`` and ``relationships`` tests of ``graph`` that hold on every row
    (:func:`holds_on_every_row`), read once for every reader of tests: a test that holds on only
    some rows guarantees nothing, so it is left out. ``unique`` is :func:`unique_tested`."""
    found = ColumnTests()
    for node in graph.nodes.values():
        if node.kind != 'test':
            continue
        for tested in unique_tested(graph, node):
            found.unique.setdefault(tested.id, []).append(node.id)
        kind = node.attrs.get('test')
        if kind not in ('not_null', 'relationships') or not holds_on_every_row(node):
            continue
        sources: list[str] = []
        targets: list[str] = []
        for edge in graph.out_edges(node.id, 'tests'):
            column = graph.nodes.get(edge.target)
            if column is None or column.kind != 'column':
                continue
            role = edge.attrs.get('role')
            if role is None:
                sources.append(column.id)
            elif role == 'relationship target':
                targets.append(column.id)
        if kind == 'not_null':
            for source in sources:
                found.not_null.setdefault(source, []).append(node.id)
        else:
            for source in sources:
                for target in targets:
                    found.links.setdefault((source, target), []).append(node.id)
    return found


def unique_columns(graph: Graph) -> set[str]:
    """The ids of the columns known to be unique, each on its own: a ``unique`` test that fails on
    any row (:func:`unique_tested`), a single-column primary key something enforces
    (:func:`enforced_key`), an Ossie dataset's primary key, or the primary or unique entity of a
    dbt semantic model (``semantic_key``)."""
    found: set[str] = set()
    for node in graph.nodes.values():
        if node.kind == 'test':
            found.update(column.id for column in unique_tested(graph, node))
        elif node.kind == 'column' and (node.attrs.get('ossie_key') or node.attrs.get('semantic_key')):
            found.add(node.id)
        elif node.kind in RELATION_KINDS:
            names = enforced_key(graph, node)
            # One column of a composite key is not unique on its own.
            if len(names) == 1 and (key_column := graph.column(node.id, names[0])) is not None:
                found.add(key_column.id)
    return found


def join_columns(graph: Graph, condition: str) -> list[tuple[Node, Node]]:
    """The pairs of columns a join condition (``LEFT JOIN ON: a.x = b.y``) sets equal."""
    label, sep, text = condition.partition(': ')
    if not sep or 'JOIN' not in label:
        return []
    dialect = graph.meta.get('dialect')
    try:
        tree = sqlglot.parse_one(text, read=dialect if isinstance(dialect, str) else None)
    except PARSE_ERRORS:
        return []
    pairs = []
    for eq in tree.find_all(exp.EQ):
        if isinstance(eq.this, exp.Column) and isinstance(eq.expression, exp.Column):
            left, right = resolve_column(graph, eq.this), resolve_column(graph, eq.expression)
            if left is not None and right is not None:
                pairs.append((left, right))
    return pairs


def resolve_column(graph: Graph, column: exp.Column) -> Node | None:
    """The column node a fully qualified column in a stored condition names."""
    parts = [p.name for p in column.parts]
    for split in range(len(parts) - 1, 0, -1):
        relation = graph.node_for_reading('.'.join(parts[:split]))
        if relation is not None:
            return graph.column(relation.id, '.'.join(parts[split:]))
    return None


def holder(names: Iterable[str], relation: str) -> str | None:
    """Of the entities keyed in the relation labelled ``relation``, the one whose instances it
    holds one row each of: the one named for the relation, else the first by name."""
    found = sorted(set(names))
    if not found:
        return None
    own = entity_name('id', relation)
    return own if own in found else found[0]


def name_matches(wanted: str, *names: str | None) -> bool:
    """Whether ``wanted`` names any of ``names``, ignoring case, the difference between spaces,
    hyphens and underscores, and a plural."""
    return any(n is not None and matcher(wanted)(n) for n in names)


def matcher(wanted: str) -> Callable[[str], bool]:
    """A test of whether a name is the one ``wanted`` names, as :func:`name_matches` decides,
    with ``wanted`` read once for the many names a search tries."""
    target = _normal(wanted)
    targets = {target, _singular(target)}
    return lambda name: _normal(name) in targets


def name_words(name: str) -> tuple[str, ...]:
    """The words of a name, lower case and singular, however they are separated: what
    :func:`name_matches` compares, word by word."""
    return tuple(_singular(w) for w in re.split(r'[^0-9a-z]+', name.lower()) if w)


def _normal(name: str) -> str:
    return re.sub(r'[\s_-]+', ' ', name.strip().lower())


_INTERNAL = frozenset({'key_ids', 'unique_ids', 'id', 'columns'})


def compact(data: dict[str, Any]) -> dict[str, Any]:
    """Leave out empty and default values and graph ids, so the YAML stays readable."""
    return {
        k: v
        for k, v in data.items()
        if k not in _INTERNAL and v not in (None, [], '') and not (k == 'complete' and v)
    }


def id_like(column: str) -> bool:
    """Whether ``column`` is named like an identifier: ``id``, ``uuid``, ``customer_id``,
    ``order_key``, ``CategoryId``."""
    column = column.rsplit('.', 1)[-1]
    return column.lower() in _ID_WORDS or bool(_ID_SUFFIX.search(column))


def entity_name(column: str, relation: str | None = None) -> str:
    """The entity a key column identifies: ``customer_id`` gives ``customer``; a bare identifier
    (``id``, ``uuid``), or a key not named like one, takes the relation's name without its layer
    prefix (``stg_customers.id`` gives ``customer``)."""
    column = column.rsplit('.', 1)[-1]  # a field nested in a struct is named by its own name
    base = '' if column.lower() in _ID_WORDS else _ID_SUFFIX.sub('', column).strip('_')
    if base == column and not id_like(column):
        base = ''
    if not base and relation:
        table = relation.rsplit('.', 1)[-1]
        # stg_stripe__payments: a staging model's source__table name puts the table after the last
        # __; elsewhere (int_orders__pivoted) what follows __ is a variant, not the object.
        if re.match(r'(?:stg|base|src|raw)_', table, re.IGNORECASE) and '__' in table:
            table = table.rsplit('__', 1)[-1]
        base = _LAYER_PREFIX.sub('', table)
    if not base:
        return column.lower()
    snake = re.sub(r'(?<=[a-z0-9])(?=[A-Z])', '_', base).lower().replace('-', '_')
    return _singular(snake)


def _singular(word: str) -> str:
    if word.endswith('ies') and len(word) > 4:
        return word[:-3] + 'y'
    if word.endswith(('sses', 'ches', 'shes', 'xes')):
        return word[:-2]
    if word.endswith('s') and not word.endswith(('ss', 'us', 'is')):
        return word[:-1]
    return word


def derive(graph: Graph) -> Ontology:
    """The ontology of ``graph`` (see the module documentation)."""
    return derivation(graph).ontology


@dataclass
class Derivation:
    """A derived ontology with the facts it rests on, for tools that reason about joins and keys."""

    ontology: Ontology
    keys: dict[str, str]
    """The graph id of each key column, to the entity it identifies."""
    composite: dict[str, list[tuple[str, ...]]]
    """Each relation's graph id, to the column names of the composite keys it declares (a primary
    key or identifier fields of more than one column), which are unique only together."""
    graph: Graph = field(repr=False)
    presumed: dict[str, str] = field(default_factory=dict)
    """The key columns an ontology pack binds as its source system's own identifier (Stripe's
    ``customer.id``), each with the pack. Nothing has tested them, so they are not in ``unique``
    and give no cardinality; a tool looking for rows a join repeats may still take them as unique,
    and says so. A table its loader lands with a row per version or per sync (Fivetran's history
    mode, a loader's raw tables) has none, as its identifier repeats there."""

    @property
    def unique(self) -> frozenset[str]:
        """The graph ids of the columns with a uniqueness guarantee: the ontology's own
        ``unique_ids``, so the two cannot disagree."""
        return self.ontology.unique_ids

    def entity_of(self, relation: Node) -> str | None:
        """The entity whose instances ``relation`` holds one row each of."""
        return _entity_of(self.graph, self.keys, relation)


def derivation(graph: Graph) -> Derivation:
    """The ontology of ``graph`` with the keys and unique columns it was derived from."""
    deriver = _Deriver(graph)
    ontology = deriver.run()
    return Derivation(ontology, dict(deriver.keys), deriver.composite, graph, dict(deriver.presumed))


def _entity_of(graph: Graph, keys: dict[str, str], relation: Node) -> str | None:
    """Of the entities whose keys ``relation`` holds, the one :func:`holder` chooses."""
    return holder({keys[c.id] for c in graph.columns_of(relation.id) if c.id in keys}, graph.label(relation))


class _Deriver:
    """Derives in two passes: every entity first (keys, then the terms that name them, then the
    grains that find more), so that measures and relationships see the final entity names."""

    def __init__(self, graph: Graph) -> None:
        self.graph = graph
        self.tests = column_tests(graph)  # the one reading of the graph's tests
        self.keys: dict[str, str] = {}  # column id of a key -> entity name
        self.entities: dict[str, Entity] = {}
        self.unique: set[str] = set()  # column ids with a uniqueness guarantee
        self.presumed: dict[str, str] = {}  # key a pack binds as its source's own identifier -> pack
        self.composite: dict[str, list[tuple[str, ...]]] = {}  # relation id -> composite keys
        self.terms = sorted(
            (n for n in graph.nodes.values() if n.kind == 'term'), key=lambda n: (n.name.lower(), n.id)
        )
        self.kinds: dict[str, str] = {}
        self.declared: dict[str, str] = {}  # entity name -> the declared term that named it
        self.stated: set[str] = set()  # key column ids a person declared, not Konstruct inferred
        checks = graph.meta.get('integrity')
        self.checks: dict[str, dict[str, dict[str, Any]]] = checks if isinstance(checks, dict) else {}
        self.rules = {
            'one-formula-per-measure': Rule(
                'one-formula-per-measure',
                'Every column bound to a measure computes it the same way.',
            ),
            'entity-keys-are-unique': Rule(
                'entity-keys-are-unique',
                # The text is an answer old graphs give; it is kept, though only a primary key
                # something enforces now counts (see enforced_key).
                'The key of an entity named in definitions.yml has a uniqueness test, a primary key '
                'or is an identifier field.',
            ),
            'entity-names-are-distinct': Rule(
                'entity-names-are-distinct',
                'A term of kind entity does not give its name to an entity whose keys it does not bind.',
            ),
            'bound-columns-exist': Rule(
                'bound-columns-exist',
                'Every column a business term names exists in the data stack.',
            ),
            'approved-terms-are-owned': Rule(
                'approved-terms-are-owned',
                'An approved term has an owner and an approval date.',
            ),
        }

    def run(self) -> Ontology:
        self.find_keys()
        for term in self.terms:
            self.kinds[term.id] = self.term_kind(term)
        for term in self.terms:
            if self.kinds[term.id] == 'entity':
                self.name_entity(term, declared=term.attrs.get('kind') == 'entity')
        for term in self.terms:
            if self.kinds[term.id] == 'measure':
                self.entity_from_grain(term)
        measures = [self.measure(t) for t in self.terms if self.kinds[t.id] == 'measure']
        self.carry_warnings()
        entities = sorted(self.entities.values(), key=lambda e: e.name)
        for entity in entities:
            entity.relations = sorted(set(entity.relations))
            entity.keys = sorted(set(entity.keys))
            entity.key_ids = sorted(set(entity.key_ids))
            entity.unique_ids = [i for i in entity.key_ids if i in self.unique]
            entity.evidence = sorted(set(entity.evidence))
            names = [self.graph.nodes[i].name.lower() for i in entity.key_ids if i in self.graph.nodes]
            names = names or [entity.key]
            entity.key = min(set(names), key=lambda n: (-names.count(n), n))
            self.entity_confidence(entity)
        relationships = self.relationships()
        for rule in self.rules.values():
            rule.violations.sort()
        return Ontology(
            entities=entities,
            measures=measures,
            relationships=relationships,
            rules=list(self.rules.values()),
            concepts=self.concepts(),
            unique_ids=frozenset(self.unique),
            tests=self.tests,
        )

    def entity_confidence(self, entity: Entity) -> None:
        """An entity is as trustworthy as its least trustworthy key: declared when a person states
        every one of its keys, verified when verify confirmed every one, and failed when verify
        found any one repeated or null."""
        ids = entity.key_ids
        if ids and all(i in self.stated for i in ids):
            entity.confidence = 'declared'
        found = {i: self.checks.get('keys', {}).get(i) for i in ids}
        checked = {i: c for i, c in found.items() if isinstance(c, dict)}
        entity.evidence += [f'konstruct verify: {c.get("detail")}' for c in checked.values()]
        unchecked = [
            self.graph.label(self.graph.nodes[i]) for i in ids if i not in checked and i in self.graph.nodes
        ]
        if any(c.get('state') != 'confirmed' for c in checked.values()):
            entity.check = 'failed'
        elif checked and unchecked:
            entity.evidence.append(f'konstruct verify did not check {", ".join(sorted(unchecked))}')
        elif checked:
            entity.check = 'confirmed'
            entity.confidence = 'verified'

    def concepts(self) -> list[Concept]:
        """The concept hierarchy, from the ``broader`` terms each term names."""
        found: dict[str, Concept] = {}
        for term in self.terms:
            for edge in self.graph.out_edges(term.id, 'relates_to'):
                wider = self.graph.nodes.get(edge.target)
                if edge.attrs.get('role') != 'broader' or wider is None:
                    continue
                found.setdefault(term.name, Concept(term.name)).broader.append(wider.name)
                found.setdefault(wider.name, Concept(wider.name)).narrower.append(term.name)
        for concept in found.values():
            concept.broader.sort()
            concept.narrower.sort()
        return [found[name] for name in sorted(found)]

    # Entities

    def bound_columns(self, term: Node) -> list[Node]:
        graph = self.graph
        return [
            graph.nodes[e.target]
            for e in graph.out_edges(term.id, 'defines')
            if e.target in graph.nodes and graph.nodes[e.target].kind == 'column'
        ]

    def find_keys(self) -> None:
        graph = self.graph
        self.unique = unique_columns(graph)
        found: dict[str, list[str]] = {}
        unenforced: dict[str, list[str]] = {}
        for column_id, test_ids in self.tests.unique.items():
            column = graph.nodes[column_id]
            # A unique email or name is not what identifies the business object.
            if id_like(column.name):
                found.setdefault(column_id, []).extend(
                    f'unique test on {graph.label(column)}' for _ in test_ids
                )
        for node in graph.nodes.values():
            if node.kind == 'column' and node.attrs.get('ossie_key'):
                found.setdefault(node.id, []).append(f'primary key in {node.attrs["ossie_key"]}')
            elif node.kind in RELATION_KINDS:
                for attr, what in (('primary_key', 'primary key'), ('identifier_fields', 'identifier field')):
                    names = node.attrs.get(attr) or []
                    if not isinstance(names, list) or not names:
                        continue
                    # One column of a composite key is not unique on its own.
                    if len(names) > 1:
                        key = tuple(str(n).lower() for n in names)
                        if key not in self.composite.setdefault(node.id, []):
                            self.composite[node.id].append(key)
                        continue
                    key_column = graph.column(node.id, str(names[0]))
                    if key_column is None:
                        continue
                    if attr == 'primary_key' and enforced_key(graph, node):
                        found.setdefault(key_column.id, []).append(f'{what} {graph.label(key_column)}')
                    else:
                        # Declared and not enforced: it names the key, and shows it unique no more
                        # than a column's name would.
                        unenforced.setdefault(key_column.id, []).append(
                            f'{what} {graph.label(key_column)}, not enforced'
                        )
        for column_id in sorted({*found, *unenforced}):
            for evidence in [*found.get(column_id, []), *unenforced.get(column_id, [])]:
                self.add_key(graph.nodes[column_id], evidence)
        # A unique test and an enforced primary key are each stated by a person.
        self.stated.update(found)

    def add_key(self, column: Node, evidence: str, name: str | None = None) -> Entity:
        owner = self.graph.parent_of(column)
        relation = self.graph.label(owner) if owner else None
        name = self.keys.get(column.id) or name or entity_name(column.name, relation)
        entity = self.entities.setdefault(name, Entity(name=name, key=column.name.lower()))
        if relation:
            entity.relations.append(relation)
        entity.keys.append(self.graph.label(column))
        entity.key_ids.append(column.id)
        entity.evidence.append(evidence)
        self.keys[column.id] = name
        return entity

    def merge(self, old: str, new: str) -> None:
        """Rename entity ``old`` to ``new``, merging it into ``new`` if that exists."""
        if old == new:
            return
        entity = self.entities.pop(old)
        target = self.entities.get(new)
        if target is None:
            entity.name = new
            self.entities[new] = entity
        else:
            target.relations += entity.relations
            target.keys += entity.keys
            target.key_ids += entity.key_ids
            target.evidence += entity.evidence
        for column_id, value in self.keys.items():
            if value == old:
                self.keys[column_id] = new

    def name_entity(self, term: Node, *, declared: bool) -> None:
        graph = self.graph
        where = _where(term)
        columns = self.bound_columns(term)
        if not columns:
            return
        bound = sorted({self.keys[c.id] for c in columns if c.id in self.keys})
        if not declared:
            # An inferred entity term names what is already there; it never renames it.
            for name in bound:
                entity = self.entities[name]
                if entity.term is None:
                    entity.term, entity.description = term.name, term.description
                entity.evidence.append(f'term {term.name!r} ({where})')
            return
        name = _singular(_normal(term.name).replace(' ', '_'))
        if name in self.entities and name not in bound:
            other = self.entities[name]
            self.rules['entity-names-are-distinct'].violations.append(
                f'term {term.name!r} ({where}) names {name!r}, which is already the entity keyed by '
                f'{", ".join(sorted(set(other.keys)))}; bind those columns too, or name it differently'
            )
            return
        renamed = [e for e in bound if e in self.declared and self.declared[e] != term.name]
        if renamed:
            self.rules['entity-names-are-distinct'].violations.append(
                f'term {term.name!r} ({where}) would rename {renamed[0]!r}, which term '
                f'{self.declared[renamed[0]]!r} already names, to {name!r}; one entity takes one name'
            )
            return
        for existing in bound:
            self.merge(existing, name)
        if not term.attrs.get('registry'):
            # definitions.yml names these the keys of an entity; a pack's binding is only a match.
            self.stated.update(c.id for c in columns)
        else:
            pack = str(term.attrs['registry'])
            self.presumed.update((c.id, pack) for c in columns if not self.versioned(c))
        for column in columns:
            if column.id in self.keys:
                continue
            self.add_key(column, f'term {term.name!r} ({where})', name)
            # A pack's key is the source's own; the project has nothing to test, but nothing has
            # tested it either, so it is not counted as unique.
            if column.id not in self.unique and not term.attrs.get('registry'):
                self.rules['entity-keys-are-unique'].violations.append(
                    f'{graph.label(column)}, the key of {name!r} ({where}), has no uniqueness test'
                )
        entity = self.entities[name]
        entity.term, entity.description = term.name, term.description
        entity.evidence.append(f'term {term.name!r} ({where})')
        self.declared[name] = term.name

    def versioned(self, column: Node) -> bool:
        """Whether the column's table holds a row per version or per sync of each object, where
        an identifier repeats: Fivetran's history mode, or a loader's raw or metadata tables."""
        from konstruct.semantics.registry import VERSIONED

        relation = self.graph.parent_of(column)
        if relation is None:
            return False
        if relation.attrs.get('loader_role') not in (None, 'landed'):
            return True
        return any(c.name.lower() in VERSIONED for c in self.graph.columns_of(relation.id))

    def resolve(self, name: str) -> str | None:
        """The entity that a grain's or a request's ``name`` refers to."""
        found = next((e for e in self.entities.values() if name_matches(name, e.name, e.term)), None)
        return found.name if found else None

    def grain_entity(self, term: Node) -> str | None:
        grain = term.attrs.get('grain')
        match = _GRAIN.search(grain) if isinstance(grain, str) else None
        if not match:
            return None
        return _singular(_normal(_GRAIN_END.sub('', match[1])).replace(' ', '_'))

    def entity_from_grain(self, term: Node) -> None:
        """``one row per customer`` on a measure says that the relations holding it have one row
        per customer, so an identifier there named for customer is that entity's key."""
        wanted = self.grain_entity(term)
        if wanted is None or self.resolve(wanted) is not None:
            return
        graph = self.graph
        for column in self.bound_columns(term):
            relation = graph.parent_of(column)
            if relation is None:
                continue
            label = graph.label(relation)
            for candidate in graph.columns_of(relation.id):
                if id_like(candidate.name) and entity_name(candidate.name, label) == wanted:
                    self.add_key(candidate, f'grain of {term.name!r} ({_where(term)})', wanted)
                    break

    def term_kind(self, term: Node) -> str:
        declared = term.attrs.get('kind')
        if declared in ('entity', 'measure', 'term'):
            return str(declared)
        columns = self.bound_columns(term)
        if columns and all(c.id in self.keys for c in columns):
            return 'entity'
        if any(_computed(self.graph, c) for c in columns):
            return 'measure'
        return 'term'

    # Measures

    def measure(self, term: Node) -> Measure:
        from konstruct.analysis.conflicts import measure_conflicts
        from konstruct.analysis.explain import Explainer

        graph = self.graph
        explainer = Explainer(graph)
        owner = term.attrs.get('owner')
        grain = term.attrs.get('grain')
        wanted = self.grain_entity(term)
        result = Measure(
            name=term.name,
            definition=term.description,
            status=str(term.attrs.get('status', 'draft')),
            owner=_owner(owner),
            approved=term.attrs.get('approved'),
            entity=self.resolve(wanted) if wanted else None,
            grain=grain if isinstance(grain, str) else None,
            unit=term.attrs.get('unit'),
            currency=term.attrs.get('currency'),
            filters=list(term.attrs.get('filters', [])),
            path=_where(term),
            expression=term.attrs.get('formula'),
        )
        columns = self.bound_columns(term)
        result.columns = sorted(
            (measure_column(graph, explainer, c) for c in columns), key=lambda c: c.column
        )
        # A metric's columns are its inputs, not columns that each hold the measure.
        compared = [] if result.expression else columns
        conflicts = measure_conflicts(graph, term.name, compared)
        for conflict in conflicts:
            differences = '; '.join(f'{d.kind} {d.detail}' for d in conflict.differences[:3])
            self.rules['one-formula-per-measure'].violations.append(
                f'{term.name!r} ({result.path}): {conflict.a.label} and {conflict.b.label} differ ({differences})'
            )
        self.measure_confidence(term, result, consistent=not conflicts)
        return result

    def measure_confidence(self, term: Node, result: Measure, *, consistent: bool) -> None:
        """Declared when a person defines the measure; verified only when, besides, verify
        confirmed the lineage of every column that holds it and they compute it one way. Lineage
        confirms the SQL, not a pack's binding by table names nor a metric's own expression, so
        neither of those becomes verified."""
        pack = term.attrs.get('registry')
        if pack:
            result.evidence.append(f'ontology pack {pack}, bound by the names of the tables')
        else:
            result.evidence.append(f'term in {result.path}')
            result.confidence = 'declared'
        formulas = [c for c in result.columns if c.formula]
        if formulas:
            result.evidence.append(f'formula composed from the SQL of {_plural(len(formulas), "column")}')
        edges = sum(c.edges for c in result.columns)
        verified = sum(c.verified for c in result.columns)
        if edges:
            result.evidence.append(
                f'konstruct verify: {verified} of {_plural(edges, "lineage edge")} confirmed'
            )
        if not consistent:
            result.evidence.append('its columns compute it in different ways (one-formula-per-measure)')
        if result.expression:
            result.evidence.append('its own expression is not checked by konstruct verify')
        confirmed = bool(result.columns) and all(c.edges and c.verified == c.edges for c in result.columns)
        if confirmed and consistent and not pack and not result.expression:
            result.confidence = 'verified'

    # Relationships

    def relationships(self) -> list[Relationship]:
        graph = self.graph
        # (source entity, target entity, column names) -> candidate joins and their evidence
        found: dict[tuple[str, str, str], tuple[list[tuple[bool, str, str, str]], set[str]]] = {}
        stated: set[tuple[str, str, str]] = set()  # the keys a test, a constraint or a model states

        def add(
            source_col: Node, target_col: Node, evidence: str, tested: bool, declared: bool | None = None
        ) -> None:
            source_rel = graph.parent_of(source_col)
            target_entity = self.keys.get(target_col.id)
            source_entity = self.entity_of(source_rel) if source_rel else None
            if target_entity is None or source_entity is None or source_entity == target_entity:
                return
            via = f'{graph.label(source_col)} = {graph.label(target_col)}'
            key = (source_entity, target_entity, f'{source_col.name.lower()}={target_col.name.lower()}')
            candidates, evidences = found.setdefault(key, ([], set()))
            candidates.append((tested, via, source_col.id, target_col.id))
            evidences.add(evidence)
            if tested if declared is None else declared:
                stated.add(key)

        for (source_id, target_id), test_ids in self.tests.links.items():
            for test_id in test_ids:
                add(
                    graph.nodes[source_id],
                    graph.nodes[target_id],
                    f'relationships test {graph.nodes[test_id].name}',
                    True,
                )
        for node in graph.nodes.values():
            if node.kind in RELATION_KINDS:
                for condition in node.attrs.get('conditions', []) or []:
                    for left, right in join_columns(graph, str(condition)):
                        evidence = f'join in {graph.label(node)}'
                        if right.id in self.keys:
                            add(left, right, evidence, False)
                        if left.id in self.keys:
                            add(right, left, evidence, False)
        for item in graph.meta.get('ossie_relationships', []) or []:
            many, one = graph.nodes.get(item.get('from', '')), graph.nodes.get(item.get('to', ''))
            if many is not None and one is not None:
                add(many, one, f'Ossie relationship {item.get("name")} ({item.get("path")})', False, True)
        for item in graph.meta.get('pack_relationships', []) or []:
            many, one = graph.nodes.get(item.get('from', '')), graph.nodes.get(item.get('to', ''))
            if many is not None and one is not None:
                add(many, one, f'ontology pack {item.get("name")}', False)
        result = []
        for key, (candidates, evidences) in found.items():
            source_entity, target_entity, _ = key
            # The columns a relationships test vouches for come first, then the shortest join.
            tested, via, source_id, target_id = min(candidates, key=lambda c: (not c[0], len(c[1]), c[1]))
            # Uniqueness a test or key declares counts only until verify finds the column repeated.
            keys = self.checks.get('keys', {})
            refuted = {i for i in (source_id, target_id) if (keys.get(i) or {}).get('state') == 'failed'}
            cardinality = None
            if target_id in self.unique and target_id not in refuted:
                unique = source_id in self.unique and source_id not in refuted
                cardinality = 'one-to-one' if unique else 'many-to-one'
            relationship = Relationship(
                source_entity,
                target_entity,
                via,
                cardinality,
                tested,
                sorted(evidences),
                confidence='declared' if key in stated else 'inferred',
                columns=(source_id, target_id),
            )
            if target_id in refuted:
                detail = keys[target_id].get('detail')
                relationship.evidence.append(f'konstruct verify: {detail}, so its cardinality is unknown')
                relationship.check = 'failed'
            if source_id in refuted and target_id not in refuted and source_id in self.unique:
                detail = keys[source_id].get('detail')
                relationship.evidence.append(
                    f'konstruct verify: {detail}, so it is many-to-one, not one-to-one'
                )
            checked = self.checks.get('links', {}).get(link_key(source_id, target_id))
            if isinstance(checked, dict):
                passed = checked.get('state') == 'confirmed' and relationship.check != 'failed'
                relationship.check = 'confirmed' if passed else 'failed'
                relationship.evidence.append(f'konstruct verify: {checked.get("detail")}')
                # A repeated referring column corrects one-to-one to many-to-one; it does not fail
                # a relationship whose every value is found.
                if checked.get('one_to_one') == 'failed' and relationship.cardinality == 'one-to-one':
                    relationship.cardinality = 'many-to-one'
                elif relationship.cardinality == 'one-to-one' and checked.get('one_to_one') != 'confirmed':
                    # Verified is what verify found: that every value has its key, not that the
                    # referring column is unique, which only its tests say.
                    referring = self.graph.nodes.get(source_id)
                    shown = self.graph.label(referring) if referring is not None else 'the referring column'
                    relationship.evidence.append(
                        f'konstruct verify did not check that {shown} is unique: one-to-one is declared, '
                        'not verified'
                    )
                if passed:
                    relationship.confidence = 'verified'
            result.append(relationship)
        return sorted(result, key=lambda r: (r.source, r.target, r.via))

    def entity_of(self, relation: Node) -> str | None:
        return _entity_of(self.graph, self.keys, relation)

    # Rules carried from the build

    def carry_warnings(self) -> None:
        # Another repository's warnings carry its name first (``marketing: definitions: ...``).
        others = {
            f'{n.attrs["repository"]}: definitions: '
            for n in self.graph.nodes.values()
            if n.attrs.get('repository')
        }
        prefixes = ['definitions: ', *sorted(others)]
        for warning in self.graph.warnings:
            prefix = next((p for p in prefixes if warning.startswith(p)), None)
            if prefix is None:
                continue
            text = warning[len(prefix) :]
            if prefix != 'definitions: ':
                text = f'{prefix.split(": ", 1)[0]}: {text}'
            if ': bound column ' in text:
                self.rules['bound-columns-exist'].violations.append(text)
            elif 'approved but has no ' in text:
                self.rules['approved-terms-are-owned'].violations.append(text)


def _computed(graph: Graph, column: Node) -> bool:
    """Whether a column computes its value rather than copying one."""
    inputs = graph.out_edges(column.id, 'derived_from')
    return bool(inputs) and any(e.attrs.get('transform') != 'direct' for e in inputs)


def measure_column(graph: Graph, explainer: Explainer, column: Node) -> MeasureColumn:
    """``column`` as a column holding a measure: its formula composed to source, the sources it
    reaches, and how many of the lineage edges on the way ``konstruct verify`` confirmed."""
    # The text alone: composing the formula as a tree, to print it, costs far more at scale.
    composed = explainer.compose_text(column) if isinstance(column.attrs.get('expression'), str) else None
    verified, edges = confirmed_edges(graph, column)
    usage = column.attrs.get('usage')
    return MeasureColumn(
        column=graph.label(column),
        formula=composed.text if composed is not None else None,
        sources=sorted(graph.label(graph.nodes[s]) for s in composed.sources if s in graph.nodes)
        if composed
        else [],
        complete=composed.complete if composed else False,
        verified=verified,
        edges=edges,
        usage=int(usage['score']) if isinstance(usage, dict) and 'score' in usage else None,
        id=column.id,
    )


def confirmed_edges(graph: Graph, column: Node) -> tuple[int, int]:
    """Confirmed and total lineage edges from ``column`` back to source; an edge verify marks
    ``not exercised`` is claimed but not shown by the data, so it is not confirmed."""
    seen: set[str] = set()
    stack = [column.id]
    verified = total = 0
    while stack:
        for edge in graph.out_edges(stack.pop(), 'derived_from'):
            total += 1
            verified += edge.attrs.get('verified') == 'confirmed'
            if edge.target not in seen:
                seen.add(edge.target)
                stack.append(edge.target)
    return verified, total


def link_key(source_id: str, target_id: str) -> str:
    """The key under which ``konstruct verify`` records its check of the relationship joining the
    column ``source_id`` to the key ``target_id``."""
    return f'{source_id}|{target_id}'


def _plural(count: int, word: str) -> str:
    return f'{count} {word}{"" if count == 1 else "s"}'


def _owner(value: Any) -> str | None:
    if isinstance(value, dict) and value.get('name'):
        role = value.get('role')
        return f'{value["name"]} ({role})' if role else str(value['name'])
    return None


def _where(term: Node) -> str:
    line = term.attrs.get('line')
    return f'{term.path}:{line}' if term.path and line else term.path or term.id

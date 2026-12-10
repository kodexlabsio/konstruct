"""The schema of a twin: every source table the project reads, with the type, role and
distribution of each column, planned from the graph.

A source table is a relation the project reads and nothing in it builds: a dbt seed or source, or a
table a SQL file or a DAG reads that no statement creates. Its columns come from the graph, so the
plan does not depend on dbt: plain SQL, Airflow, Dagster, Spark, Looker and Power BI give the same
nodes. What the graph says about a column is read in this order: a type the warehouse or dbt
declares, the types of a seed's header, how the SQL uses the column (a cast, a comparison with a
number, arithmetic), and last its name. Keys and foreign keys come from tests and declared keys,
from ``relationships`` tests, and from the equality joins in the SQL, read back through the columns
that only rename a source column. A column that holds sensitive data is never given a value read
from anywhere: it gets a placeholder.

The plan is the JSON document the Rust core reads (``konstruct._core.TwinPlan``)."""

from __future__ import annotations

import contextlib
import re
import threading
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sqlglot import exp

from konstruct.analysis.query import QueryError
from konstruct.core.graph import RELATION_KINDS, Graph, Node

SEED_KINDS = frozenset({'seed', 'source'})
"""The node kinds that are sources whether or not anything is known to read them."""

_RENAME = re.compile(r'^(?:CAST\()?[\w."#/$]+(?: AS [\w(), ]+\))?$', re.IGNORECASE)
"""An expression that is one column, perhaps cast: a test of it is a test of the column it reads."""
_JOIN = re.compile(r'^(?:\w+ )*JOIN ON: (.*)$', re.IGNORECASE)
_EQUALITY = re.compile(r'^\s*([\w."#/$]+)\s*=\s*([\w."#/$]+)\s*$')
_PREFIXES = ('raw_', 'stg_', 'src_', 'source_', 'base_', 'dim_', 'fct_', 'fact_')

_CATEGORY_NAME = re.compile(
    r'(^|_)(status|state|type|kind|method|category|segment|tier|channel|stage|region|country|currency|'
    r'plan|level|class|group|source|reason|mode|brand|priority|grade|format|platform|medium|unit)$'
)
_CENTS = re.compile(r'(cents|pence|minor)$')
_SMALL_COUNT = re.compile(r'(^|_)(quantity|qty|units|count|number|num|items|seats|guests|visits)(_|$)')
_AGE = re.compile(r'(^|_)(age|days|hours|minutes|seconds|years|months|weeks)(_|$)')
_SHARE = re.compile(r'(percent|pct|ratio|share|score)$')
_MONEY = re.compile(r'(amount|total|revenue|value|balance|sales|income|spend|payment|paid|gross|net)')
_PRICE = re.compile(r'(price|cost|fee|rate|tax|charge|premium|discount)')
_EARLY = frozenset(
    'created placed ordered opened start started begin began signup signed registered first booked'.split()
)
_LATE = frozenset(
    'shipped delivered closed completed updated ended end cancelled canceled returned paid modified '
    'deleted fulfilled refunded last finished resolved expired'.split()
)


@dataclass
class SourceColumn:
    """One column of a source table, with how the twin draws it."""

    node: Node
    spec: dict[str, Any]
    sensitive: bool = False
    note: str | None = None
    """Why the column is drawn as it is, when that is not plain: a guess from its name, a
    placeholder for sensitive data."""

    @property
    def name(self) -> str:
        return str(self.spec['name'])


@dataclass
class SourceTable:
    """A relation the project reads and the twin makes."""

    node: Node
    key: str
    """The relation's key as the project's SQL resolves it (``jaffle_shop.main.raw_orders``)."""
    columns: list[SourceColumn]
    rows: int = 1000
    built_by: str | None = None

    @property
    def name(self) -> str:
        """The schema and table the twin writes it as: the last two parts of the key."""
        parts = self.key.split('.')
        return '.'.join(parts[-2:]) if len(parts) > 1 else f'main.{parts[0]}'

    def column(self, name: str) -> SourceColumn | None:
        return next((c for c in self.columns if c.name == name), None)


@dataclass
class Schema:
    """The planned twin: its tables, the laws it keeps and what the planner could not decide."""

    tables: list[SourceTable] = field(default_factory=list)
    conserves: list[dict[str, Any]] = field(default_factory=list)
    orders: list[dict[str, Any]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def table(self, key: str) -> SourceTable | None:
        return next((t for t in self.tables if t.key == key), None)

    def plan(self, *, seed: int, start: str, days: int) -> dict[str, Any]:
        """The plan document for the Rust core."""
        return {
            'seed': seed,
            'start': start,
            'days': days,
            'tables': [
                {'name': t.name, 'rows': t.rows, 'columns': [c.spec for c in t.columns]} for t in self.tables
            ],
            'conserves': self.conserves,
            'orders': self.orders,
        }


@dataclass
class Declared:
    """What the project's tests say about one source column, read back through renames."""

    unique: bool = False
    not_null: bool = False
    values: list[str] | None = None
    low: float | None = None
    high: float | None = None
    evidence: list[str] = field(default_factory=list)


def _singular(word: str) -> str:
    if word.endswith('ies') and len(word) > 4:
        return word[:-3] + 'y'
    if word.endswith('sses'):
        return word[:-2]
    if word.endswith('s') and not word.endswith('ss') and len(word) > 3:
        return word[:-1]
    return word


def _table_word(relation: str) -> str:
    word = relation.split('.')[-1].strip('"`').lower()
    for prefix in _PREFIXES:
        if word.startswith(prefix) and len(word) > len(prefix):
            return word[len(prefix) :]
    return word


def _is_key_name(table: str, column: str) -> bool:
    """Whether ``column`` is named as the key of ``table``: ``id``, ``order_id`` of orders."""
    word = _table_word(table)
    names = {'id', 'pk', 'key'}
    for stem in (word, _singular(word)):
        names |= {f'{stem}_id', f'{stem}_key', f'{stem}_pk', f'{stem}_sk', f'{stem}id'}
    return column.lower() in names


def _built(graph: Graph, node: Node) -> bool:
    """Whether the project builds ``node``: a model or snapshot, or a relation whose columns are
    computed from others."""
    if node.kind in ('model', 'snapshot'):
        return True
    if node.kind in SEED_KINDS:
        return False
    return any(graph.out_edges(c.id, 'derived_from') for c in graph.columns_of(node.id))


def _read(graph: Graph, node: Node) -> bool:
    return any(graph.in_edges(c.id, 'derived_from') for c in graph.columns_of(node.id)) or bool(
        graph.out_edges(node.id, 'feeds')
    )


def source_nodes(graph: Graph) -> list[Node]:
    """The source relations of the project, in the order of their keys."""
    found = [
        n
        for n in graph.relations()
        if n.relation and n.kind in RELATION_KINDS and not _built(graph, n) and _read(graph, n)
    ]
    return sorted(found, key=lambda n: n.relation or n.id)


class _Origins:
    """The source column a column is, when it only renames one."""

    def __init__(self, graph: Graph, sources: Mapping[str, Node]) -> None:
        self.graph = graph
        self.sources = sources
        self._found: dict[str, str | None] = {}

    def of(self, column: Node) -> str | None:
        """The id of the source column ``column`` is a rename or a cast of, or itself when it is one."""
        if column.id in self._found:
            return self._found[column.id]
        current, seen = column, set()
        result: str | None = None
        while current.id not in seen:
            seen.add(current.id)
            owner = self.graph.parent_of(current)
            if owner is not None and owner.id in self.sources:
                result = current.id
                break
            edges = [
                e
                for e in self.graph.out_edges(current.id, 'derived_from')
                if not e.attrs.get('same_relation')
            ]
            expression = str(current.attrs.get('expression') or '')
            if len(edges) != 1 or not _RENAME.fullmatch(expression):
                break
            upstream = self.graph.nodes.get(edges[0].target)
            if upstream is None:
                break
            current = upstream
        self._found[column.id] = result
        return result


def _column_ref(graph: Graph, text: str) -> Node | None:
    """The column node a ``relation.column`` reference in a join condition names."""
    cleaned = re.sub(r'#[^".]*', '', text).replace('"', '').lower()
    relation, _, name = cleaned.rpartition('.')
    if not relation or not name:
        return None
    for node in graph.nodes_for_relation(relation):
        found = graph.column(node.id, name)
        if found is not None:
            return found
    return None


def joined_pairs(graph: Graph, origins: _Origins) -> list[tuple[str, str]]:
    """The pairs of source columns the SQL joins by equality, in a fixed order."""
    found: set[tuple[str, str]] = set()
    for node in graph.relations():
        conditions = node.attrs.get('conditions')
        for condition in conditions if isinstance(conditions, list) else []:
            matched = _JOIN.match(str(condition))
            if matched is None:
                continue
            for part in re.split(r'\s+AND\s+', matched.group(1), flags=re.IGNORECASE):
                equal = _EQUALITY.match(part)
                if equal is None:
                    continue
                a, b = _column_ref(graph, equal.group(1)), _column_ref(graph, equal.group(2))
                if a is None or b is None:
                    continue
                left, right = origins.of(a), origins.of(b)
                if left and right and left != right:
                    found.add((left, right) if left < right else (right, left))
    return sorted(found)


def declared_tests(graph: Graph, root: Path, origins: _Origins) -> dict[str, Declared]:
    """What the project's dbt tests say, by the source column each holds for."""
    from konstruct.inputs import dbt

    found: dict[str, Declared] = defaultdict(Declared)
    owners: dict[tuple[str, str], Node] = {}
    for node in graph.relations():
        if node.kind in ('model', 'seed', 'snapshot', 'source'):
            owners[(node.kind, str(node.attrs.get('dbt_name') or node.name))] = node
            owners.setdefault(('source', node.name), node)

    def source_column(declaration: Any) -> str | None:
        kind = declaration.resource
        node = owners.get((kind, declaration.owner)) or owners.get(
            ('source', declaration.owner.split('.')[-1])
        )
        if node is None or declaration.column is None:
            return None
        column = graph.column(node.id, declaration.column) or graph.column(
            node.id, declaration.column.lower()
        )
        return origins.of(column) if column is not None else None

    for declaration in _declarations(root):
        if not isinstance(declaration, dbt.TestDeclaration):
            continue
        target = source_column(declaration)
        if target is None:
            continue
        entry = found[target]
        short = declaration.short
        kwargs = declaration.kwargs
        if short == 'unique':
            entry.unique = True
        elif short == 'not_null':
            entry.not_null = True
        elif short == 'accepted_values':
            values = kwargs.get('values')
            if isinstance(values, list) and values and all(isinstance(v, (str, int, float)) for v in values):
                entry.values = [str(v) for v in values]
        elif short == 'accepted_range':
            low, high = kwargs.get('min_value'), kwargs.get('max_value')
            entry.low = (
                float(low) if isinstance(low, (int, float)) and not isinstance(low, bool) else entry.low
            )
            entry.high = (
                float(high) if isinstance(high, (int, float)) and not isinstance(high, bool) else entry.high
            )
        else:
            continue
        entry.evidence.append(declaration.label)
    return dict(found)


_SKIP_DIRS = frozenset({'target', 'dbt_packages', 'node_modules', 'konstruct-out', '.git', '.venv', 'logs'})
STATEMENT_SECONDS = 120.0
"""How long one statement of the project's SQL may run before it is interrupted."""
MIN_GROUP = 10
"""The fewest rows a category value must have in a warehouse for the twin to use it: a value held
by fewer is, in effect, a row."""
MAX_YAML_FILES = 2000
MAX_YAML_BYTES = 2_000_000


def _declarations(root: Path) -> list[Any]:
    """Every generic test the dbt YAML files under ``root`` declare."""
    from konstruct.core import yamlio
    from konstruct.inputs import dbt

    found: list[Any] = []
    seen = 0
    for path in sorted(root.rglob('*.yml')) + sorted(root.rglob('*.yaml')):
        if _SKIP_DIRS & set(path.relative_to(root).parts[:-1]) or path.is_symlink():
            continue
        seen += 1
        if seen > MAX_YAML_FILES:
            break
        try:
            if path.stat().st_size > MAX_YAML_BYTES:
                continue
            data = yamlio.load(path.read_text(encoding='utf-8'))
        except Exception:
            continue
        found += [t for t in dbt.yaml_tests(data) if t.enabled()]
    return found


def foreign_pairs(graph: Graph, ontology: Any, origins: _Origins) -> list[tuple[str, str]]:
    """The foreign keys the project declares (a warehouse's, a ``relationships`` test), as pairs of
    source column ids, the referring column first."""
    from konstruct.semantics.foreign_keys import foreign_keys

    found: set[tuple[str, str]] = set()
    for key in foreign_keys(graph, ontology):
        child = _by_key(graph, key.source, key.columns)
        parent = _by_key(graph, key.target, key.references)
        if child is None or parent is None:
            continue
        a, b = origins.of(child), origins.of(parent)
        if a and b and a != b:
            found.add((a, b))
    return sorted(found)


def _by_key(graph: Graph, relation: str, columns: tuple[str, ...]) -> Node | None:
    if len(columns) != 1:
        return None
    for node in graph.nodes_for_relation(relation):
        found = graph.column(node.id, columns[0])
        if found is not None:
            return found
    return None


# Types


_TYPE_PATTERNS = (
    ('bool', re.compile(r'bool')),
    ('timestamp', re.compile(r'timestamp|datetime')),
    ('date', re.compile(r'^date')),
    ('int', re.compile(r'int|serial|^long$|^short$')),
    ('decimal', re.compile(r'dec|numeric|number|money')),
    ('float', re.compile(r'float|double|real')),
    ('text', re.compile(r'char|text|string|uuid|json|varchar|clob|enum')),
)


def declared_kind(data_type: str | None) -> tuple[str, int | None] | None:
    """The kind a declared type is (``int``, ``decimal``, ``float``, ``text``, ``bool``,
    ``date`` or ``timestamp``) and its scale, or None when no type is known."""
    if not data_type:
        return None
    lowered = data_type.lower().strip()
    for kind, pattern in _TYPE_PATTERNS:
        if pattern.search(lowered):
            scale = re.search(r'\(\s*\d+\s*,\s*(\d+)\s*\)', lowered)
            return kind, int(scale.group(1)) if scale else None
    return None


_SEED_KINDS = {
    'INTEGER': 'int',
    'DOUBLE': 'float',
    'VARCHAR': 'text',
    'DATE': 'date',
    'TIMESTAMP': 'timestamp',
    'BOOLEAN': 'bool',
}


def seed_types(graph: Graph, root: Path) -> dict[str, dict[str, str]]:
    """The type of each column of each seed's CSV, by the seed's id: read from the header and the
    first rows alone, to learn the types and nothing else."""
    from konstruct.analysis.synthesis import _seed_types

    found: dict[str, dict[str, str]] = {}
    for node in graph.relations():
        if node.kind != 'seed' or not node.path or not node.path.endswith('.csv'):
            continue
        path = (root / node.path).resolve()
        try:
            path.relative_to(root.resolve())
            text = path.read_text(encoding='utf-8', errors='replace')[:65536]
        except (OSError, ValueError):
            continue
        found[node.id] = {n: _SEED_KINDS.get(t, 'text') for n, t in _seed_types(text).items()}
    return found


def usage(queries: Iterable[str], dialect: str) -> tuple[dict[str, Any], dict[str, list[Any]]]:
    """How the project's SQL uses each column name: the type hints and the constants it is
    compared with, by lower-case name."""
    import sqlglot

    from konstruct.analysis.synthesis import _usage

    trees: list[exp.Expr] = []
    for sql in queries:
        try:
            trees.append(sqlglot.parse_one(sql, dialect=dialect))
        except Exception:
            continue
    hints, literals, _, _ = _usage(trees)
    return hints, literals


def _hinted(hints: Mapping[str, Any], name: str) -> str | None:
    counter = hints.get(name)
    if not counter:
        return None
    top, weight = counter.most_common(1)[0]
    if weight < 2:
        return None
    return _SEED_KINDS.get(top)


def _by_name(name: str) -> str:
    from konstruct.analysis.synthesis import _by_name as by_name

    found = by_name(name)
    return _SEED_KINDS.get({'DOUBLE': 'DOUBLE'}.get(found, found), 'text') if found != 'INTEGER' else 'int'


def kind_of(node: Node, seed: Mapping[str, str], hints: Mapping[str, Any]) -> tuple[str, int | None]:
    """The kind of a column and, for a decimal, its scale."""
    declared = declared_kind(node.data_type)
    if declared is not None:
        return declared
    name = node.name.lower()
    if name in seed:
        return seed[name], None
    by_name = _by_name(name)
    hinted = _hinted(hints, name)
    if hinted is not None and (hinted != 'text' or by_name == 'text'):
        # Arithmetic on a column named like a count is an integer count, not a fraction.
        if hinted == 'float' and (_SMALL_COUNT.search(name) or _CENTS.search(name) or by_name == 'int'):
            return 'int', None
        if hinted == 'float' and (_MONEY.search(name) or _PRICE.search(name)):
            return 'decimal', 2
        return hinted, None
    if by_name == 'float' and (_MONEY.search(name) or _PRICE.search(name)):
        return 'decimal', 2
    if by_name == 'float' and _SMALL_COUNT.search(name):
        return 'int', None
    return by_name, None


# The plan


def _measure(name: str, kind: str, scale: int | None, declared: Declared | None) -> dict[str, Any]:
    spec: dict[str, Any] = {'name': name, 'kind': 'measure', 'type': kind}
    if kind == 'decimal':
        spec['scale'] = 2 if scale is None else min(scale, 9)
    if _CENTS.search(name):
        spec.update(mean=2500.0, sigma=0.7)
    elif _SMALL_COUNT.search(name):
        spec.update(dist='uniform', min=1, max=5)
    elif _AGE.search(name):
        spec.update(dist='uniform', min=1, max=60)
    elif _SHARE.search(name):
        spec.update(dist='uniform', min=0, max=100)
    elif _PRICE.search(name):
        spec.update(mean=25.0, sigma=0.6)
    elif _MONEY.search(name):
        spec.update(mean=60.0, sigma=0.8)
    else:
        spec.update(mean=100.0, sigma=0.7)
    if declared is not None:
        if declared.low is not None:
            spec['hard_min'] = declared.low
        if declared.high is not None:
            spec['hard_max'] = declared.high
        if declared.low is not None and declared.high is not None:
            spec.pop('mean', None)
            spec.pop('sigma', None)
            spec.update(dist='uniform', min=declared.low, max=declared.high)
    return spec


def _weights(values: list[str], counts: list[float] | None = None) -> list[dict[str, Any]]:
    if counts is not None and len(counts) == len(values) and sum(counts) > 0:
        return [{'value': v, 'weight': float(c)} for v, c in zip(values, counts, strict=True)]
    # With nothing known of the shares, the first values are the commoner, as a list is usually
    # written: a Zipf-like head.
    return [{'value': v, 'weight': 1.0 / (i + 1)} for i, v in enumerate(values)]


def _placeholders(name: str, count: int = 4) -> list[str]:
    return [f'{name}_{chr(ord("a") + i)}' for i in range(count)]


def plan_schema(
    graph: Graph,
    root: Path,
    ontology: Any,
    *,
    sensitive: Iterable[str] = (),
    queries: Iterable[str] = (),
    dialect: str = 'duckdb',
    rows: int = 1000,
    fanout: float = 2.0,
    row_overrides: Mapping[str, int] | None = None,
    profile: bool = True,
    listed: bool = False,
) -> Schema:
    """Plan the twin of every source table the project reads.

    ``profile`` lets the category values and shares a build recorded from the warehouse seed the
    twin, with each value a column holds in fewer than ``MIN_GROUP`` rows left out. Without it only
    what the project's code declares (an ``accepted_values`` test, a literal in its SQL) does.

    ``listed`` draws a relation whose columns the warehouse, a catalog or a seed's header listed as
    exactly that list, in its order; a relation with no column at all gets one placeholder, so that
    a query that only counts or tests its rows has a table to run on."""
    from konstruct.analysis.sensitivity import looks_sensitive

    schema = Schema()
    nodes = source_nodes(graph)
    sources = {n.id: n for n in nodes}
    if not nodes:
        schema.notes.append('the project reads no source table: there is nothing to make a twin of')
        return schema
    origins = _Origins(graph, sources)
    tests = declared_tests(graph, root, origins)
    joins = joined_pairs(graph, origins)
    declared_fk = foreign_pairs(graph, ontology, origins)
    seed = seed_types(graph, root)
    hints, literals = usage(queries, dialect)
    sensitive_ids = set(sensitive)

    drawn = {n.id: _drawn(graph, n) if listed else graph.columns_of(n.id) for n in nodes}
    owner_of = {c.id: n for n in nodes for c in drawn[n.id]}
    column_of = {c.id: c for n in nodes for c in drawn[n.id]}

    # Keys: a unique test, a declared parent of a foreign key, or a name that says it.
    parents: dict[str, str] = {}
    for child, parent in declared_fk:
        if child in column_of and parent in column_of and owner_of[child].id != owner_of[parent].id:
            parents.setdefault(child, parent)
    keys: set[str] = {c for c, t in tests.items() if t.unique and c in column_of}
    keys |= set(parents.values())
    for node in nodes:
        for column in drawn[node.id]:
            if _is_key_name(node.relation or node.name, column.name):
                keys.add(column.id)
    for a, b in joins:
        if a not in column_of or b not in column_of or owner_of[a].id == owner_of[b].id:
            continue
        if a in parents or b in parents:
            continue
        a_key = a in keys and _is_key_name(owner_of[a].relation or '', column_of[a].name)
        b_key = b in keys and _is_key_name(owner_of[b].relation or '', column_of[b].name)
        if a_key != b_key:
            child, parent = (b, a) if a_key else (a, b)
            parents.setdefault(child, parent)
    # A column that refers to a key cannot itself be the key of its own table's rows.
    keys -= set(parents)
    keys |= set(parents.values())

    by_relation: dict[str, SourceTable] = {}
    for node in nodes:
        table = SourceTable(node, str(node.relation), [], rows)
        by_relation[node.id] = table
        for column in drawn[node.id]:
            table.columns.append(
                _column(
                    column,
                    node,
                    tests.get(column.id),
                    seed.get(node.id, {}),
                    hints,
                    literals,
                    key=column.id in keys,
                    parent=parents.get(column.id),
                    sensitive=column.id in sensitive_ids or looks_sensitive(column.name),
                    column_of=column_of,
                    owner_of=owner_of,
                    schema_names={n.id: _twin_name(n) for n in nodes},
                    profile=profile,
                )
            )
    schema.tables = [by_relation[n.id] for n in nodes]
    _row_counts(schema, parents, column_of, owner_of, rows, fanout, row_overrides or {})
    _orders(schema)
    _first_date_monotone(schema)
    for table in schema.tables:
        if not any(c.spec.get('kind') == 'key' for c in table.columns):
            schema.notes.append(f'{table.name} has no key the graph can tell; its rows are drawn without one')
    return schema


def listing_of(node: Node) -> list[dict[str, Any]]:
    """The entries of ``node``'s ``listing``, in order, or none when it is not one a twin can draw:
    names that differ only in case are one column to a twin, so a table that has such a pair has no
    listing, and is drawn from the graph's columns."""
    listing = node.attrs.get('listing')
    entries = (
        [e for e in listing if isinstance(e, dict) and e.get('name')] if isinstance(listing, list) else []
    )
    names = [str(e['name']).lower() for e in entries]
    return entries if len(set(names)) == len(names) else []


def _drawn(graph: Graph, node: Node) -> list[Node]:
    """The columns the twin draws for ``node`` when it is listed: its ``listing``, in order, each as
    the graph's column of that name or, where the graph has none, one made of the listing's entry."""
    listing = listing_of(node)
    if not listing:
        found = graph.columns_of(node.id)
        return found or [Node(id=f'{node.id}._unlisted', kind='column', name='_unlisted')]
    have = {c.name.lower(): c for c in graph.columns_of(node.id)}
    out: list[Node] = []
    for entry in listing:
        name = str(entry['name'])
        # The type the warehouse or a catalog reports is the column's, over a YAML file's.
        reported = entry.get('type') if entry.get('source') in ('warehouse', 'catalog') else None
        column = have.get(name.lower())
        if column is None:
            column = Node(id=f'{node.id}.{name}', kind='column', name=name, data_type=entry.get('type'))
        elif reported and column.data_type != reported:
            column = Node(
                id=column.id, kind='column', name=column.name, data_type=reported, attrs=dict(column.attrs)
            )
        out.append(column)
    return out


def _twin_name(node: Node) -> str:
    parts = str(node.relation).split('.')
    return '.'.join(parts[-2:]) if len(parts) > 1 else f'main.{parts[0]}'


def _column(
    column: Node,
    owner: Node,
    declared: Declared | None,
    seed: Mapping[str, str],
    hints: Mapping[str, Any],
    literals: Mapping[str, list[Any]],
    *,
    key: bool,
    parent: str | None,
    sensitive: bool,
    column_of: Mapping[str, Node],
    owner_of: Mapping[str, Node],
    schema_names: Mapping[str, str],
    profile: bool = True,
) -> SourceColumn:
    name = column.name
    lowered = name.lower()
    declared = declared or Declared()
    kind, scale = kind_of(column, seed, hints)
    base: dict[str, Any] = {'name': name}
    if not declared.not_null and not key and parent is None:
        base['null_rate'] = 0.0
    if key:
        spec: dict[str, Any] = {**base, 'kind': 'key', 'unique': True}
        if kind == 'text':
            spec.update(prefix=f'{_table_word(str(owner.relation))[:8]}_', width=8)
        return SourceColumn(column, spec, note='a key the tests, a name or a join shows')
    if parent is not None:
        target = column_of[parent]
        parent_owner = owner_of[parent]
        spec = {
            **base,
            'kind': 'foreign_key',
            'references': {'table': schema_names[parent_owner.id], 'column': target.name},
            'skew': 1.6,
            'cover': True,
        }
        return SourceColumn(column, spec, note=f'refers to {schema_names[parent_owner.id]}.{target.name}')
    if sensitive:
        if kind in ('int', 'decimal', 'float'):
            return SourceColumn(
                column,
                _measure(name, kind, scale, declared),
                sensitive=True,
                note='sensitive: drawn, never read',
            )
        if kind in ('date', 'timestamp'):
            return SourceColumn(
                column, {**base, 'kind': kind}, sensitive=True, note='sensitive: drawn across the period'
            )
        return SourceColumn(
            column,
            {**base, 'kind': 'text', 'prefix': re.sub(r'\W+', '_', lowered) or 'value', 'cardinality': 5000},
            sensitive=True,
            note='sensitive: a placeholder, no value read from any source',
        )
    seen = [
        str(v)
        for v in literals.get(lowered, [])
        if isinstance(v, (str, int, float)) and not isinstance(v, bool)
    ]
    recorded = column.attrs.get('categories') if profile else None
    if kind == 'text' or (kind == 'int' and declared.values):
        kept = (
            [
                v
                for v in recorded['values']
                if isinstance(v, dict) and 'value' in v and float(v.get('count', 0)) >= MIN_GROUP
            ]
            if isinstance(recorded, dict) and isinstance(recorded.get('values'), list)
            else []
        )
        if kept:
            values = [str(v['value']) for v in kept]
            counts = [float(v['count']) for v in kept]
            return SourceColumn(
                column,
                {**base, 'kind': 'category', 'values': _weights(values, counts), 'tunable': len(values) > 1},
                note="the profile's values and shares",
            )
        if declared.values:
            return SourceColumn(
                column,
                {
                    **base,
                    'kind': 'category',
                    'values': _weights(declared.values),
                    'tunable': len(declared.values) > 1,
                },
                note='an accepted_values test',
            )
        text_seen = [
            v for v in dict.fromkeys(seen) if not re.fullmatch(r'-?\d+(\.\d+)?', v) or kind == 'text'
        ]
        if text_seen:
            fillers = [f'other_{chr(ord("a") + i)}' for i in range(2)]
            values = [*text_seen[:20], *[f for f in fillers if f not in text_seen]]
            return SourceColumn(
                column,
                {**base, 'kind': 'category', 'values': _weights(values), 'tunable': True},
                note='the values the SQL compares it with, and two it does not mention',
            )
        if _CATEGORY_NAME.search(lowered):
            return SourceColumn(
                column,
                {**base, 'kind': 'category', 'values': _weights(_placeholders(lowered)), 'tunable': False},
                note='a category by its name, with placeholder values',
            )
        return SourceColumn(
            column,
            {**base, 'kind': 'text', 'prefix': re.sub(r'\W+', '_', lowered) or 'value', 'cardinality': 5000},
            note='text drawn as a placeholder',
        )
    if kind == 'bool':
        return SourceColumn(column, {**base, 'kind': 'flag', 'p_true': 0.3})
    if kind in ('date', 'timestamp'):
        return SourceColumn(column, {**base, 'kind': kind})
    if kind in ('int', 'decimal', 'float'):
        spec = _measure(name, kind, scale, declared)
        spec.update({k: v for k, v in base.items() if k != 'name'})
        return SourceColumn(column, spec)
    return SourceColumn(column, {**base, 'kind': 'text', 'prefix': lowered, 'cardinality': 1000})


def _row_counts(
    schema: Schema,
    parents: Mapping[str, str],
    column_of: Mapping[str, Node],
    owner_of: Mapping[str, Node],
    rows: int,
    fanout: float,
    overrides: Mapping[str, int],
) -> None:
    """Rows: the roots have ``rows``, and a table that refers to others has ``fanout`` times the
    most rows of any it refers to, unless a count is given for it."""
    by_id = {t.node.id: t for t in schema.tables}
    referring: dict[str, set[str]] = defaultdict(set)
    for child, parent in parents.items():
        if child in column_of and parent in column_of:
            referring[owner_of[child].id].add(owner_of[parent].id)
    done: dict[str, int] = {}

    def size(identifier: str, stack: tuple[str, ...] = ()) -> int:
        if identifier in done:
            return done[identifier]
        table = by_id[identifier]
        given = next(
            (
                v
                for k, v in overrides.items()
                if k in (table.key, table.name, table.node.name, table.key.split('.')[-1])
            ),
            None,
        )
        if given is not None:
            done[identifier] = given
        else:
            above = [
                size(p, (*stack, identifier))
                for p in referring.get(identifier, ())
                if p not in stack and p != identifier
            ]
            done[identifier] = max(1, round(max(above) * fanout)) if above else rows
        return done[identifier]

    for table in schema.tables:
        table.rows = size(table.node.id)


def _words(name: str) -> set[str]:
    return set(re.split(r'[^a-z0-9]+', name.lower()))


def _orders(schema: Schema) -> None:
    for table in schema.tables:
        early = [
            c
            for c in table.columns
            if c.spec.get('kind') in ('date', 'timestamp') and _words(c.name) & _EARLY
        ]
        late = [
            c for c in table.columns if c.spec.get('kind') in ('date', 'timestamp') and _words(c.name) & _LATE
        ]
        for low in early:
            for high in late:
                if low.spec['kind'] == high.spec['kind'] and low.name != high.name:
                    schema.orders.append({'low': [table.name, low.name], 'high': [table.name, high.name]})


def _first_date_monotone(schema: Schema) -> None:
    """The first date of a table that has a key moves with the key: later rows are later, as a
    table keyed by a sequence is."""
    for table in schema.tables:
        if not any(c.spec.get('kind') == 'key' for c in table.columns):
            continue
        for column in table.columns:
            if column.spec.get('kind') in ('date', 'timestamp') and not column.spec.get('monotone'):
                late = _words(column.name) & _LATE
                if not late:
                    column.spec['monotone'] = True
                    break


def measure_columns(schema: Schema) -> list[tuple[SourceTable, SourceColumn]]:
    return [(t, c) for t in schema.tables for c in t.columns if c.spec.get('kind') == 'measure']


@contextlib.contextmanager
def deadline(con: Any, seconds: float = STATEMENT_SECONDS) -> Any:
    """Interrupt ``con`` when a statement of the project's SQL runs longer than ``seconds``, so a
    model that never ends costs the time asked for and not the session."""
    # DuckDB's connection is interrupted, and psycopg's cancelled, from this other thread.
    stop = getattr(con, 'interrupt', None) or con.cancel
    timer = threading.Timer(seconds, stop)
    timer.daemon = True
    timer.start()
    try:
        yield
    finally:
        timer.cancel()


def cancelled(error: BaseException) -> bool:
    """Whether ``error`` is a statement stopped by :func:`deadline`, in DuckDB or in Postgres."""
    return type(error).__name__ in ('InterruptException', 'QueryCanceled')


@contextlib.contextmanager
def within(con: Any, what: str, seconds: float = STATEMENT_SECONDS) -> Any:
    """:func:`deadline`, with a statement that was stopped reported as an error that names ``what``."""
    try:
        with deadline(con, seconds):
            yield
    except Exception as error:
        if cancelled(error):
            raise QueryError(f'{what} ran longer than {seconds:g} s and was stopped') from error
        raise

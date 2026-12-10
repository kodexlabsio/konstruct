"""Joins over declared foreign keys alone, for relations the ontology has no entity for.

A foreign key the warehouse declares, or a ``relationships`` test a project states, joins two
relations whether or not an entity holds either. :func:`connect` finds the fewest such keys from
one relation (or the relations of an entity) to another, with the search in the Rust core."""

from __future__ import annotations

from dataclasses import dataclass

from sqlglot import exp

from konstruct import _core
from konstruct.core.graph import RELATION_KINDS, Graph, Node
from konstruct.semantics.ontology import Ontology
from konstruct.semantics.world import At, Connection, Hop, Joins, _compose


@dataclass(frozen=True)
class ForeignKey:
    """One key joining two relations, the referring one first."""

    source: str
    """The referring relation's key."""
    columns: tuple[str, ...]
    """Its columns."""
    target: str
    """The key of the relation referred to."""
    references: tuple[str, ...]
    """Its columns."""
    evidence: str
    """Where the key is declared."""


def foreign_keys(graph: Graph, ontology: Ontology) -> list[ForeignKey]:
    """Every foreign key of the graph in a fixed order: those a warehouse declares on a relation
    and those a ``relationships`` test vouches for."""
    found: dict[tuple[str, tuple[str, ...], str, tuple[str, ...]], ForeignKey] = {}

    def add(key: ForeignKey) -> None:
        if key.source != key.target:
            found.setdefault((key.source, key.columns, key.target, key.references), key)

    for node in graph.nodes.values():
        if node.kind not in RELATION_KINDS or not node.relation:
            continue
        for item in node.attrs.get('foreign_keys') or []:
            columns = tuple(str(c).lower() for c in item.get('columns') or [])
            references = tuple(str(c).lower() for c in item.get('references') or [])
            if columns and len(columns) == len(references):
                name = _relation(graph, str(item['table'])) if item.get('table') else None
                label = graph.label(name) if name is not None else str(item.get('table'))
                add(
                    ForeignKey(
                        node.relation,
                        columns,
                        str(item['table']),
                        references,
                        f'foreign key {graph.label(node)}({", ".join(columns)}) references '
                        f'{label}({", ".join(references)})',
                    )
                )
    for (source_id, target_id), test_ids in ontology.tests.links.items():
        source, target = graph.nodes.get(source_id), graph.nodes.get(target_id)
        source_relation = graph.parent_of(source) if source is not None else None
        target_relation = graph.parent_of(target) if target is not None else None
        if source is None or target is None or source_relation is None or target_relation is None:
            continue
        if source_relation.relation and target_relation.relation:
            add(
                ForeignKey(
                    source_relation.relation,
                    (source.name.lower(),),
                    target_relation.relation,
                    (target.name.lower(),),
                    f'relationships test {graph.nodes[test_ids[0]].name}',
                )
            )
    return sorted(found.values(), key=lambda k: (k.source, k.target, k.columns, k.references))


def _relation(graph: Graph, key: str) -> Node | None:
    nodes = graph.nodes_for_relation(key)
    return nodes[0] if nodes else None


def relations_of(graph: Graph, ontology: Ontology, ref: str) -> list[str]:
    """The keys of the relations ``ref`` names: those of the entity it names, else the relation
    itself. Empty when it names neither."""
    entity = ontology.entity(ref)
    if entity is not None:
        parents = {graph.nodes[i].parent for i in entity.key_ids if i in graph.nodes}
        return sorted({p.relation for i in parents if (p := graph.nodes.get(i or '')) and p.relation})
    found = [n for n in graph.resolve(ref) if n.kind in RELATION_KINDS and n.relation]
    return sorted({n.relation for n in found if n.relation})


@dataclass
class Path:
    """The keys, walked in turn, from one relation to another."""

    start: str
    """The relation the path starts at."""
    steps: list[tuple[ForeignKey, bool]]
    """Each key, with whether it is walked from its referring relation to the one it refers to."""


def shortest(keys: list[ForeignKey], starts: list[str], ends: list[str]) -> Path | None:
    """The fewest keys from any of the relations ``starts`` to any of ``ends``, found by the Rust
    core; None when no chain of keys joins them."""
    every = {*starts, *ends, *(k.source for k in keys), *(k.target for k in keys)}
    numbers = {r: i for i, r in enumerate(sorted(every))}
    links = [(numbers[k.source], numbers[k.target]) for k in keys]
    found = _core.shortest_key_path(links, [numbers[s] for s in starts], [numbers[e] for e in ends])
    if found is None:
        return None
    steps = [(keys[i], forward) for i, forward in found]
    if not steps:
        return Path(next(s for s in starts if s in ends), [])
    first, forward = steps[0]
    return Path(first.source if forward else first.target, steps)


def connect(graph: Graph, ontology: Ontology, start: str, end: str) -> Connection | None:
    """How ``start`` and ``end``, each an entity or a relation, connect over declared foreign keys
    alone: the fewest keys, each a step with its columns, and the joins that follow them. ``found``
    is false when no chain of keys joins them; None when either names neither an entity nor a
    relation."""
    starts, ends = relations_of(graph, ontology, start), relations_of(graph, ontology, end)
    if not starts or not ends:
        return None
    path = shortest(foreign_keys(graph, ontology), starts, ends)
    # Two names that share a relation and no key between them are not joined by a foreign key: an
    # entity whose key column sits in another entity's table says nothing of how their rows match.
    if path is None or (not path.steps and start != end):
        return Connection(start, end, False)
    hops = [_hop(graph, key, forward) for key, forward in path.steps]
    return Connection(
        start=start,
        end=end,
        found=True,
        hops=hops,
        cardinality=_compose([h.cardinality for h in hops]) if hops else 'one-to-one',
        confidence='declared',
        join=_joins(graph, ontology, path) if hops else None,
    )


def _column(graph: Graph, relation: Node, name: str) -> Node | None:
    """The column of ``relation`` called ``name``, in whatever case the warehouse spells it."""
    return next((c for c in graph.columns_of(relation.id) if c.name.lower() == name.lower()), None)


def _hop(graph: Graph, key: ForeignKey, forward: bool) -> Hop:
    source, target = _relation(graph, key.source), _relation(graph, key.target)
    names = (graph.label(source) if source else key.source, graph.label(target) if target else key.target)
    via = ' AND '.join(
        f'{names[0]}.{a} = {names[1]}.{b}' for a, b in zip(key.columns, key.references, strict=True)
    )
    # A relationships test does not say the key it refers to is unique; a foreign key does.
    unique = key.evidence.startswith('foreign key')
    cardinality = ('many-to-one' if forward else 'one-to-many') if unique else None
    start, end = names if forward else names[::-1]
    return Hop(start, end, via, cardinality, 'declared', None, [key.evidence])


def _joins(graph: Graph, ontology: Ontology, path: Path) -> str | None:
    """``FROM`` and ``JOIN`` lines along ``path``, from its first relation, each join on every
    column of its key; None when a relation has no warehouse name or a column is not in the graph."""
    root = _relation(graph, path.start)
    if root is None:
        return None
    joins = Joins(graph, ontology, root, kind='')
    if joins.table(root) is None:
        return None
    at: At = joins.root
    for key, forward in path.steps:
        here, there = (key.source, key.target) if forward else (key.target, key.source)
        here_columns, there_columns = (
            (key.columns, key.references) if forward else (key.references, key.columns)
        )
        node = _relation(graph, there)
        pairs = [
            (_column(graph, at.relation, a), _column(graph, node, b) if node else None)
            for a, b in zip(here_columns, there_columns, strict=True)
        ]
        if node is None or any(a is None or b is None for a, b in pairs) or _relation(graph, here) is None:
            return None
        first_here, first_there = pairs[0]
        assert first_here is not None and first_there is not None
        joined = joins.join(node, first_there, joins.ref(at, first_here), key=False)
        if joined is None:
            return None
        for a, b in pairs[1:]:
            assert a is not None and b is not None
            join = joins.joins[-1]
            same = exp.EQ(this=joins.ref(joined, b), expression=joins.ref(at, a))
            join.set('on', exp.and_(join.args['on'], same))
        at = joined
    dialect = graph.meta.get('dialect')
    return joins.text(dialect if isinstance(dialect, str) else None)

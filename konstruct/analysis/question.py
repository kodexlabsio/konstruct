"""A brief for one question: the terms, tables, columns and joins an answer needs.

An agent asked a business question needs to start from what the project already knows about it:
the business terms the question names or means, what each is built from, the tables and columns
that hold them with what each column means and the values a label column takes, and how those
tables join. :func:`brief` gathers that for one question. The terms are chosen in the Rust core
(:func:`konstruct._core.brief_plan`): those the question names or abbreviates and those search
finds by meaning, with everything they are built from. ``hide`` removes terms, the terms only
reachable through them, and the formula of every term built from one, for a question asked as if
a definition were unknown.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from konstruct import _core
from konstruct.analysis.query import QueryError
from konstruct.core.graph import RELATION_KINDS, Graph, Node
from konstruct.outputs.brief import _status, one_line

if TYPE_CHECKING:
    from konstruct.interfaces.layout import Style
    from konstruct.semantics.ontology import Ontology

MAX_ASKED = 8
"""The most terms a question asks for."""
MAX_TERMS = 16
"""The most terms in a brief, the terms asked for and what they are built from."""
MAX_TABLES = 6
"""The most tables in a brief."""
MAX_COLUMNS = 60
"""The most columns listed for a table; a table with more says how many are left out."""
LONGEST = 200
"""The most characters of a description."""
LONGEST_FORMULA = 1_500
"""The most characters of a formula; a formula cut short would be wrong, so a longer one is left out."""


@dataclass
class BriefTerm:
    """One business term the question needs."""

    name: str
    """The term."""
    matched: str
    """Why it is here: ``named`` when the question names it or its acronym, ``meaning`` when
    search found it by what it means, ``built from`` when a term in the brief is built from it."""
    status: str
    """``approved``, ``agreed``, ``draft`` or ``declared``."""
    definition: str | None = None
    """What it means, on one line."""
    synonyms: list[str] = field(default_factory=list)
    """Other names for it."""
    formula: str | None = None
    """The SQL that computes it from the columns that hold it; None when it has none."""
    formula_hidden: bool = False
    """True when its formula is kept back because it is built from a hidden term."""
    built_from: list[str] = field(default_factory=list)
    """The terms it is built from, those hidden left out."""
    columns: list[str] = field(default_factory=list)
    """The columns that hold it."""
    filters: list[str] = field(default_factory=list)
    """Filters any answer about it must apply."""
    grain: str | None = None
    """What one row means."""
    unit: str | None = None
    """Its unit of measure."""


@dataclass
class BriefColumn:
    """One column of a table in the brief."""

    name: str
    """The column."""
    type: str | None = None
    """Its type."""
    meaning: str | None = None
    """What it means, on one line."""
    values: list[dict[str, Any]] = field(default_factory=list)
    """For a text column with few distinct values, each ``value`` with its ``count``."""
    refers_to: list[str] = field(default_factory=list)
    """The columns it refers to by a declared foreign key, as ``table(column)``."""


@dataclass
class BriefTable:
    """One table the answer reads."""

    name: str
    """The table, as the CLI names it."""
    relation: str | None = None
    """Its warehouse name."""
    description: str | None = None
    """What it holds, on one line."""
    primary_key: list[str] = field(default_factory=list)
    """Its primary key."""
    columns: list[BriefColumn] = field(default_factory=list)
    """Its columns, in order."""
    omitted: int = 0
    """How many columns are left out, a table having more than :data:`MAX_COLUMNS`."""


@dataclass
class BriefJoin:
    """How two of the tables join."""

    start: str
    """The table joined from."""
    end: str
    """The table joined to."""
    join: str | None
    """The SQL joins that follow the path between them."""
    cardinality: str | None = None
    """Of the whole path, as ``konstruct relate`` gives it."""
    confidence: str | None = None
    """The weakest confidence of a step on the way."""


@dataclass
class Brief:
    """The terms, tables, columns and joins a question needs."""

    question: str
    """The question asked."""
    hidden: list[str] = field(default_factory=list)
    """The terms hidden, as named."""
    terms: list[BriefTerm] = field(default_factory=list)
    """The terms the question asks for, then what they are built from."""
    tables: list[BriefTable] = field(default_factory=list)
    """The tables that hold the terms' columns and those the question's words point at."""
    joins: list[BriefJoin] = field(default_factory=list)
    """How the first table joins each of the others, where a path of relationships or declared
    foreign keys connects them."""

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        return {k: v for k, v in data.items() if v not in (None, [], False) or k in ('terms', 'tables')}

    def text(self, style: Style | None = None) -> str:
        """The result as the CLI prints it: plain text, as ``str()`` gives, or drawn for a
        terminal with ``style``."""
        from konstruct.interfaces.render import brief_lines, show

        return show(brief_lines, self, style)

    def __str__(self) -> str:
        return self.text()


def brief(
    graph: Graph,
    question: str,
    hide: Sequence[str] = (),
    ontology: Ontology | None = None,
    out_dir: Path | None = None,
) -> Brief:
    """The brief for ``question``.

    Raises:
        konstruct.QueryError: A name in ``hide`` is no term.
    """
    from konstruct.analysis import semantic
    from konstruct.semantics.ontology import derive

    ontology = ontology or derive(graph)
    index = _TermIndex.of(graph)
    hidden = [index.find(name) for name in hide]
    found = [
        index.ordinal[r.id]
        for r in semantic.search(graph, question, 30, ['term'], out_dir).results
        if r.id in index.ordinal
    ]
    asked, named, shown, kept_back = _core.brief_plan(
        question.lower(),
        [[n.name.lower(), *index.synonyms(n)] for n in index.terms],
        index.deps,
        found,
        hidden,
        MAX_ASKED,
        MAX_TERMS,
    )
    # What a hidden term means must not come out through the columns that hold or read it, nor
    # through a term built from it, whose formula is kept back.
    guarded = {*hidden, *(i for i, kept in enumerate(kept_back) if kept)}
    guarded_columns = {
        e.target
        for t in guarded
        for e in graph.out_edges(index.terms[t].id, 'defines')
        if e.target in graph.nodes
    }
    result = Brief(question, hidden=[index.terms[h].name for h in hidden])
    shown_names = {index.terms[t].name for t in shown}
    formulas = _formulas(graph, ontology, [index.terms[t].name for t in shown if not kept_back[t]])
    for ordinal in shown:
        how = 'named' if ordinal in named else 'meaning' if ordinal in asked else 'built from'
        node = index.terms[ordinal]
        result.terms.append(
            _term(
                graph,
                index,
                node,
                how,
                ordinal,
                kept_back[ordinal],
                shown_names,
                formulas.get(node.name.lower()),
            )
        )
    held = [
        e.target
        for t in shown
        if t not in guarded
        for e in graph.out_edges(index.terms[t].id, 'defines')
        if e.attrs.get('role') != 'input' and e.target in graph.nodes
    ]
    result.tables = _tables(graph, ontology, question, held, guarded_columns, out_dir)
    result.joins = _joins(graph, ontology, result.tables)
    return result


class _TermIndex:
    """The graph's terms in a fixed order, and what each is built from."""

    def __init__(self, terms: list[Node], deps: list[list[int]]) -> None:
        self.terms = terms
        self.deps = deps
        self.ordinal = {t.id: i for i, t in enumerate(terms)}

    @staticmethod
    def of(graph: Graph) -> _TermIndex:
        return graph.indexed('question_terms', _build_index)

    def synonyms(self, node: Node) -> list[str]:
        return [str(s).lower() for s in node.attrs.get('synonyms') or []]

    def find(self, name: str) -> int:
        """The term called ``name``: its name, a synonym, what a parenthesised group of one gives, or
        its initials, as the Rust core matches a question's words to a term."""
        found = _core.brief_find(name.lower(), [[n.name.lower(), *self.synonyms(n)] for n in self.terms])
        if found is not None:
            return found
        import difflib

        by_name = {n.name.lower(): n.name for n in self.terms}
        close = [by_name[m] for m in difflib.get_close_matches(name.lower(), list(by_name), n=3, cutoff=0.5)]
        hint = f'; did you mean {", ".join(close)}?' if close else ''
        raise QueryError(f'no term called {name!r}{hint}', suggestions=close, hint='`konstruct metric`')


def _build_index(graph: Graph) -> _TermIndex:
    """A term is built from another when a column it holds, or reads, is computed from a column the
    other holds, however far upstream."""
    terms = sorted((n for n in graph.nodes.values() if n.kind == 'term'), key=lambda n: n.id)
    held: list[list[str]] = []
    read: list[list[str]] = []
    holders: dict[str, list[int]] = {}
    for i, term in enumerate(terms):
        edges = [e for e in graph.out_edges(term.id, 'defines') if e.target in graph.nodes]
        held.append([e.target for e in edges if e.attrs.get('role') != 'input'])
        read.append([e.target for e in edges if e.attrs.get('role') == 'input'])
        for column in held[i]:
            holders.setdefault(column, []).append(i)
    deps: list[list[int]] = []
    for i in range(len(terms)):
        built: dict[int, None] = {}
        for column in [*held[i], *read[i]]:
            # A column a term reads is already another term's; one it holds is built from upstream.
            upstream = [column] if column in read[i] else []
            upstream += [step.node.id for step in graph.trace(graph.nodes[column])]
            built.update(dict.fromkeys(h for u in upstream for h in holders.get(u, []) if h != i))
        deps.append(list(built))
    return _TermIndex(terms, deps)


def _term(
    graph: Graph,
    index: _TermIndex,
    node: Node,
    matched: str,
    ordinal: int,
    kept_back: bool,
    shown: set[str],
    formula: str | None,
) -> BriefTerm:
    attrs = node.attrs
    held = sorted(
        graph.label(graph.nodes[e.target])
        for e in graph.out_edges(node.id, 'defines')
        if e.attrs.get('role') != 'input' and e.target in graph.nodes
    )
    return BriefTerm(
        name=one_line(node.name, 120, prose=True),
        matched=matched,
        status=_status(node),
        definition=one_line(node.description, LONGEST * 3, prose=True) if node.description else None,
        synonyms=[one_line(s, 80, prose=True) for s in attrs.get('synonyms') or []],
        formula=formula,
        formula_hidden=kept_back,
        built_from=[
            one_line(index.terms[d].name, 120, prose=True)
            for d in index.deps[ordinal]
            if index.terms[d].name in shown
        ],
        columns=held,
        filters=[one_line(f, LONGEST) for f in attrs.get('filters') or []],
        grain=one_line(attrs['grain'], LONGEST, prose=True) if attrs.get('grain') else None,
        unit=one_line(attrs['unit'], 40, prose=True) if attrs.get('unit') else None,
    )


def _formulas(graph: Graph, ontology: Ontology, names: list[str]) -> dict[str, str]:
    """The formula of each metric called one of ``names`` (by lower-case name), composed down to
    source columns, on one line; a metric with none, or one too long to give whole, is left out.
    The metrics are read once for all the names."""
    from konstruct.semantics.world import all_metrics

    found: dict[str, str] = {}
    for metric in all_metrics(graph, ontology, names=names):
        if metric.formula and metric.name.lower() not in found:
            line = one_line(metric.formula, LONGEST_FORMULA + 1)
            if line and len(line) <= LONGEST_FORMULA:
                found[metric.name.lower()] = line
    return found


def _tables(
    graph: Graph,
    ontology: Ontology,
    question: str,
    held: list[str],
    guarded: set[str],
    out_dir: Path | None,
) -> list[BriefTable]:
    """The relations that hold the terms' columns (``held``, by node id), then those the question's
    words point at. A relation that is there only for a column in ``guarded`` is left out, and a
    guarded column says nothing of what it means or holds."""
    from konstruct.analysis import semantic
    from konstruct.semantics.foreign_keys import foreign_keys

    chosen: dict[str, Node] = {}
    for column_id in held:
        node = graph.nodes[column_id]
        relation = graph.parent_of(node) if node.kind == 'column' else node
        if relation is not None and relation.kind in RELATION_KINDS:
            chosen.setdefault(relation.id, relation)
    for hit in semantic.search(graph, question, 25, ['column'], out_dir).results:
        relation = graph.parent_of(graph.nodes[hit.id])
        if hit.id not in guarded and relation is not None and relation.kind in RELATION_KINDS:
            chosen.setdefault(relation.id, relation)
    keys: dict[str, list[Any]] = {}
    for key in foreign_keys(graph, ontology):
        keys.setdefault(key.source, []).append(key)
    return [_table(graph, relation, keys, guarded) for relation in list(chosen.values())[:MAX_TABLES]]


def _table(graph: Graph, relation: Node, keys: dict[str, list[Any]], guarded: set[str]) -> BriefTable:
    refers: dict[str, list[str]] = {}
    for key in keys.get(relation.relation or '', []):
        target = graph.nodes_for_relation(key.target)
        name = graph.label(target[0]) if target else key.target
        for column, referred in zip(key.columns, key.references, strict=True):
            refers.setdefault(column, []).append(f'{name}({referred})')
    columns = graph.columns_of(relation.id)
    primary = [str(c) for c in relation.attrs.get('primary_key') or []]
    return BriefTable(
        name=graph.label(relation),
        relation=relation.relation,
        description=one_line(relation.description, LONGEST, prose=True) if relation.description else None,
        primary_key=primary,
        columns=[
            BriefColumn(
                name=c.name,
                type=c.data_type,
                meaning=one_line(c.description, LONGEST, prose=True)
                if c.description and c.id not in guarded
                else None,
                values=[] if c.id in guarded else _values(c),
                refers_to=refers.get(c.name.lower(), []),
            )
            for c in columns[:MAX_COLUMNS]
        ],
        omitted=max(0, len(columns) - MAX_COLUMNS),
    )


def _values(column: Node) -> list[dict[str, Any]]:
    found = column.attrs.get('categories')
    if not isinstance(found, dict):
        return []
    return [
        {'value': one_line(v.get('value'), 80), 'count': int(v.get('count', 0))}
        for v in found.get('values') or []
        if isinstance(v, dict)
    ]


def _joins(graph: Graph, ontology: Ontology, tables: list[BriefTable]) -> list[BriefJoin]:
    """How each pair of the tables joins, where a path of relationships or declared foreign keys
    connects them."""
    from konstruct.semantics.world import relate

    found: list[BriefJoin] = []
    for i, first in enumerate(tables):
        for other in tables[i + 1 :]:
            try:
                connection = relate(graph, first.name, other.name, ontology)
            except QueryError:
                continue
            if connection.found and connection.join:
                found.append(
                    BriefJoin(
                        first.name, other.name, connection.join, connection.cardinality, connection.confidence
                    )
                )
    return found

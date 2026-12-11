"""What a column is, as a formula: ``konstruct explain orders.credit_card_amount``.

The build keeps each column's expression as SQL over physical columns, with CTEs, subqueries and
aliases inlined (``attrs["expression"]`` on column nodes), and each relation's join, filter and
grouping conditions in the same form (``attrs["conditions"]``). This module reads those back and:

* renders them with short names (``stg_payments.amount`` rather than the fully qualified name);
* composes the formula down to sources, by substituting each input column with that column's own
  expression, recursively, until the inputs are columns nothing in the graph derives (seeds,
  sources, warehouse tables);
* lists, step by step, the expression of every column on the way and the conditions of every
  relation it passes through.

The composed formula describes values, not rows. Substitution is exact for the expression, but
the joins, filters and grouping of each step decide which rows feed it, so they are listed beside
it rather than folded in.
"""

from __future__ import annotations

import functools
import hashlib
import re
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, NamedTuple, Protocol

import sqlglot
from sqlglot import exp
from sqlglot.dialects.dialect import Dialect

from konstruct.core import jsonio
from konstruct.core.graph import RELATION_KINDS, Graph, Node, reading_key, split_reading
from konstruct.core.sql import PARSE_ERRORS, UNRESOLVED, needs_quotes

if TYPE_CHECKING:
    from konstruct.interfaces.layout import Style

# Conditions whose text is a list of terms, and a query that parses one as its items.
_TERM_LISTS = {
    'GROUP BY': 'SELECT {}',
    'DISTINCT': 'SELECT {}',
    'DISTINCT ON': 'SELECT {}',
    'ORDER BY': 'SELECT 1 ORDER BY {}',
}
# Conditions whose text names no column: what a set operation does, a number of rows, the SQL
# that makes rows, or a sample of them.
_LITERAL_CLAUSES = ('UNION', 'INTERSECT', 'EXCEPT', 'LIMIT', 'OFFSET', 'ROWS FROM', 'SAMPLE')
_QUALIFIED_COLUMN = re.compile(r'[A-Za-z_][A-Za-z0-9_$]*(\.[A-Za-z_][A-Za-z0-9_$]*){1,3}')


def recorded(column: Node) -> str | None:
    """The expression the build recorded for ``column``: None where it recorded none, or one that
    reaches no column (:data:`~konstruct.core.sql.UNRESOLVED`), which says nothing of the column."""
    expression = column.attrs.get('expression')
    return expression if isinstance(expression, str) and expression != UNRESOLVED else None


def _partial(graph: Graph, column: Node) -> bool:
    """Whether ``column``'s relation is one whose SQL Konstruct could not follow in full (its
    ``partial_lineage``): a column of it with no expression is a gap, not a source."""
    owner = graph.parent_of(column)
    return owner is not None and bool(owner.attrs.get('partial_lineage'))


@functools.lru_cache(maxsize=16)
def quoted_names(quote: str) -> tuple[re.Pattern[str], re.Pattern[str]]:
    """For a dialect that quotes names with ``quote``: a part of a name, plain or quoted as
    canonical text quotes one that needs it (``"ds6-module-2"``), and a qualified column of such
    parts anywhere in a text (two to four parts), for the fast paths that build or slot a column
    without the parser."""
    q = re.escape(quote)
    part = rf'[A-Za-z_][A-Za-z0-9_$]*|{q}(?:[^{q}]|{q}{q})+{q}'
    column = rf'(?<![\w.${q}])(?:{part})(?:\.(?:{part})){{1,3}}(?![\w.${q}(])'
    return re.compile(part), re.compile(column)


MAX_COMPOSED = 4000
"""Stop substituting once the composed formula is longer than this many characters."""

MAX_DEPTH = 25


@dataclass
class Step:
    """One column on the way down: its formula and the conditions on the rows of its relation."""

    column: str
    """The column id."""
    label: str
    """Its short name."""
    relation_kind: str
    """The kind of the column's relation."""
    expression: str | None
    """The column's own expression with short names, or None for a source column."""
    conditions: list[str] = field(default_factory=list)
    """Joins, filters and grouping of the column's relation."""
    inputs: list[str] = field(default_factory=list)
    """Labels of the columns the expression reads."""
    verified: list[str] = field(default_factory=list)
    """For each input, ``verify``'s result for the edge, when it has been run."""

    def to_dict(self) -> dict[str, Any]:
        return {k: v for k, v in self.__dict__.items() if v not in (None, [])}


@dataclass
class Explanation:
    column: str
    """The column explained."""
    label: str
    """Its short name."""
    data_type: str | None
    """Its type."""
    description: str | None
    """Its description."""
    expression: str | None
    """Its own expression, with CTEs and aliases inlined, or None for a source column."""
    composed: str | None
    """The formula in terms of source columns, or None when nothing could be substituted."""
    sources: list[str] = field(default_factory=list)
    """The source columns the formula reaches."""
    steps: list[Step] = field(default_factory=list)
    """Every column from this one upstream, nearest first."""
    complete: bool = True
    """False when some column on the way has no recorded expression (Python, unparsed SQL)."""
    terms: list[dict[str, str]] = field(default_factory=list)
    """The business terms defined on the column, by name: each with ``role`` (``holds`` for a
    term the column holds, ``input`` for a metric whose formula reads it), ``source`` (where the
    term comes from: ``definitions``, ``dbt semantic layer``, ...) and ``path``."""
    documented_only: bool = False
    """True for a column dbt's YAML describes that the model does not build: its SQL, or the
    catalog, does not list it."""
    partial_lineage: str | None = None
    """For a column with no expression whose relation's SQL Konstruct could not follow in full,
    why: ``failed`` when the SQL could not be analysed, ``macro`` when its select list renders a
    macro Konstruct does not know, ``columns_unknown`` when its template asks the warehouse for the
    columns of a relation, which Konstruct does not read for a model it renders, ``star`` when it
    selects * from relations whose columns are unknown (the relation's ``partial_lineage``)."""
    lineage_warning: str | None = None
    """What says why, with :attr:`partial_lineage`: the build's warning, or for ``macro`` the
    placeholder Konstruct renders the macro as, with its arguments, and the macro's name where the
    model's file calls a package's macro Konstruct does not know."""

    def to_dict(self) -> dict[str, Any]:
        return {
            'column': self.column,
            'label': self.label,
            'data_type': self.data_type,
            'description': self.description,
            'expression': self.expression,
            'composed': self.composed,
            'sources': self.sources,
            'complete': self.complete,
            'steps': [s.to_dict() for s in self.steps],
            **({'terms': self.terms} if self.terms else {}),
            **({'documented_only': True} if self.documented_only else {}),
            **({'partial_lineage': self.partial_lineage} if self.partial_lineage else {}),
            **({'lineage_warning': self.lineage_warning} if self.lineage_warning else {}),
        }

    def text(self, style: Style | None = None) -> str:
        """The result as the CLI prints it: plain text, as ``str()`` gives, or drawn for a
        terminal with ``style``."""
        from konstruct.interfaces.render import explanation_lines, show

        return show(explanation_lines, self, style)

    def __str__(self) -> str:
        return self.text()


def same_relation(graph: Graph, node: Node) -> Node | None:
    """For a column with no formula of its own in a relation another node builds (a dbt source
    over a model, a table another repository's model writes), the builder's column: the same
    column of the same relation, whose formula it has."""
    if 'expression' in node.attrs:
        return None
    edges = graph.out_edges(node.id, 'derived_from')
    if len(edges) != 1 or not edges[0].attrs.get('same_relation'):
        return None
    return graph.nodes.get(edges[0].target)


def composed_from(graph: Graph, node: Node) -> list[Node]:
    """The columns a column's formula is composed from. A column a loader lands is a source:
    its link to the source system's column is lineage, not a formula. A column made outside the
    graph, such as a metric's formula, names the columns it reads (``composed_from``), which are
    the ones its relation names stand for where several relations have one name."""
    given = node.attrs.get('composed_from')
    if isinstance(given, list):
        return [graph.nodes[i] for i in given if isinstance(i, str) and i in graph.nodes]
    return [
        graph.nodes[e.target] for e in graph.out_edges(node.id, 'derived_from') if not e.attrs.get('loaded')
    ]


class _Namer:
    """Short names for the fully qualified columns in an expression."""

    def __init__(self, graph: Graph, dialect: str | None) -> None:
        self.graph = graph
        self.dialect = dialect
        # Resolved once: sqlglot builds a new dialect object for every call given only its name.
        self.sqlglot = Dialect.get_or_raise(dialect)
        self.cache: dict[str, Node | None] = {}
        self.texts: dict[str, str] = {}
        self.refs: dict[tuple[str, str, str, bool], _Ref | None] = {}
        self.quoted: dict[str, str] = {}
        self.qualified = False
        # The character this dialect quotes names with, where it is no string's.
        start, end = self.sqlglot.IDENTIFIER_START, self.sqlglot.IDENTIFIER_END
        self.quote = start if start == end and start not in self.sqlglot.tokenizer_class.QUOTES else None

    def relation(self, key: str) -> Node | None:
        if key not in self.cache:
            self.cache[key] = self.graph.node_for_relation(key)
        return self.cache[key]

    def column(self, name: str, relation: Node, reading: str = '') -> exp.Column:
        """``relation.name`` as a column: the relation's short label, or with ``qualified``, its full
        relation key, which stays unambiguous where two relations share a label. ``reading`` names
        one reading of a relation a query reads more than once (see :func:`split_reading`)."""
        if relation.kind == 'file':
            # Files are labelled by their path, whose dots part no name: "data/sales.parquet".amount,
            # and qualified by their format (file.parquet), never by the key's escapes of the path.
            prefix = relation.relation.split('.', 2)[:2] if self.qualified and relation.relation else []
            table = self.graph.label(relation)
        else:
            *prefix, table = (
                relation.relation if self.qualified and relation.relation else self.graph.label(relation)
            ).split('.')
        parts = [self.identifier(part) for part in prefix]
        # The parts before the schema of a name of more than three (a project, a catalog) are one
        # catalog, printed with its dots.
        catalog = exp.Dot.build(parts[:-1]) if len(parts) > 2 else parts[0] if len(parts) == 2 else None
        return exp.Column(
            # A nested field's path (customer.country) is printed as it is.
            this=exp.to_identifier(name, quoted='.' not in name and needs_quotes(name, self.sqlglot)),
            table=self.identifier(reading_key(table, reading)),
            db=parts[-1] if parts else None,
            catalog=catalog,
        )

    def identifier(self, part: str) -> exp.Identifier:
        """One part of a name, quoted where the dialect would not read it back as one name."""
        return exp.to_identifier(part, quoted=needs_quotes(part, self.sqlglot))

    def ref(self, column: exp.Column) -> _Ref | None:
        """``column`` as a composed formula's text holds it, or None where its relation's name is
        not one part of its text, or it names no relation, which reading it through another
        relation would add."""
        table = column.args.get('table')
        if not isinstance(table, exp.Identifier):
            return None
        text = column.sql(dialect=self.sqlglot)
        marked = column.copy()
        marked.set('table', exp.Identifier(this=_MARK, quoted=False))
        before, mark, after = marked.sql(dialect=self.sqlglot, copy=False).partition(_MARK)
        if not mark or _MARK in after or before + table.sql(dialect=self.sqlglot) + after != text:
            return None
        relation, reading = split_reading(table.name)
        return _Ref(text, before, after, (column.catalog, column.db, relation), relation, reading)

    def short_ref(self, name: str, relation: Node, reading: str) -> _Ref | None:
        """:meth:`ref` of :meth:`column`, worked out once per column and reading."""
        key = (name, relation.id, reading, self.qualified)
        if key not in self.refs:
            self.refs[key] = self.ref(self.column(name, relation, reading))
        return self.refs[key]

    def reread(self, ref: _Ref, path: str) -> _Ref:
        """``ref`` read through ``path``, as :func:`_read_as` and :meth:`Explainer._read_through`
        rename a column of a composed tree: its relation's name, quoted, with ``path`` added to
        its reading."""
        found = ref.read.get(path)
        if found is None:
            reading = ref.reading + path
            name = reading_key(ref.relation, reading)
            quoted = self.quoted.get(name)
            if quoted is None:
                quoted = self.quoted[name] = exp.to_identifier(name, quoted=True).sql(dialect=self.sqlglot)
            found = _Ref(
                ref.before + quoted + ref.after, ref.before, ref.after, ref.key, ref.relation, reading
            )
            ref.read[path] = found
        return found

    def path(self, relation: Node, reading: str) -> str:
        """The part of a reading of a relation upstream of ``relation``'s reading ``reading`` that
        says it is read through that reading (``(main.m#1)``): what a composed formula names the
        readings of what it composes down to, apart from the readings the composing query makes
        of the same relations itself."""
        named = relation.relation if self.qualified and relation.relation else self.graph.label(relation)
        return f'({reading_key(named, reading)})'

    def resolve(self, column: exp.Column) -> tuple[Node, str] | None:
        """The relation node and column name a qualified column refers to: the longest prefix of
        its parts that names a relation, so nested fields (``orders.customer.country``) work."""
        found = self.locate(column)
        return found[:2] if found is not None else None

    def locate(self, column: exp.Column) -> tuple[Node, str, str] | None:
        """What :meth:`resolve` gives, and the reading of the relation the column names, if any."""
        parts = [p.name for p in column.parts]
        if len(parts) > 3 and parts[0] == 'file':
            # Canonical text writes a file's path as it is; its key escapes the dots (see _sql_name).
            parts[2] = parts[2].replace('.', '%2e')
        for split in range(len(parts) - 1, 0, -1):
            relation, reading = split_reading('.'.join(parts[:split]))
            node = self.relation(relation)
            if node is not None:
                return node, '.'.join(parts[split:]), reading
        return None

    def parse(self, sql: str) -> exp.Expr | None:
        # A plain qualified column, the commonest expression in a graph (every column a model passes
        # through), is built directly rather than parsed. A single name goes through the parser,
        # which knows the words that are functions or literals rather than columns.
        if _QUALIFIED_COLUMN.fullmatch(sql):
            *prefix, name = sql.split('.')
            return exp.column(name, *reversed(prefix), quoted=False)
        if self.quote is not None and self.quote in sql:
            part, column = quoted_names(self.quote)
            if column.fullmatch(sql):
                q = self.quote
                parts = [
                    exp.Identifier(this=p[1:-1].replace(q + q, q), quoted=True)
                    if p.startswith(q)
                    else exp.Identifier(this=p, quoted=False)
                    for p in reversed(part.findall(sql))
                ]
                return exp.Column(**dict(zip(('this', 'table', 'db', 'catalog'), parts, strict=False)))
        try:
            tree: exp.Expr = sqlglot.parse_one(sql, read=self.sqlglot)
            # Oracle's parser can leave the root attached to a parent, which would keep the
            # brackets around it.
            tree.parent = None
            return tree
        except PARSE_ERRORS:
            return None

    def short(self, tree: exp.Expr) -> str:
        def rename(node: exp.Expr) -> exp.Expr:
            if isinstance(node, exp.Column):
                found = self.locate(node)
                if found is not None:
                    return self.column(found[1], found[0], found[2])
            return node

        # The tree is the one text() just parsed, so it is renamed in place.
        return _unparen(tree.transform(rename, copy=False)).sql(dialect=self.sqlglot, copy=False)

    def text(self, sql: str) -> str:
        """``sql`` with short relation names, worked out once per distinct text."""
        found = self.texts.get(sql)
        if found is None:
            tree = self.parse(sql)
            found = self.short(tree) if tree is not None else sql
            self.texts[sql] = found
        return found

    def condition(self, text: str) -> str:
        found = self.texts.get(text)
        if found is None:
            parts = condition_terms(text, self.parse)
            label = parts.label
            base, reading = joined_reading(label)
            if reading is not None:
                # The reading a join names in its label is shortened as every other name is.
                named = self.parse(f'{reading}._')
                if isinstance(named, exp.Column):
                    short = self.short(named)
                    label = base.replace(' ON', f' {short.removesuffix("._")} ON', 1)
            if not label:
                found = self.text(text)
            elif not parts.terms:
                found = f'{label}: {parts.rest}'
            else:
                found = f'{label}: {", ".join(self.short(term) for term in parts.terms)}'
            self.texts[text] = found
        return found


def _relation_key(relation: Node) -> str:
    """How a relation is told apart from others: by its warehouse name, or without one its id."""
    return relation.relation.lower() if relation.relation else relation.id


def _read_as(tree: exp.Expr, path: str) -> exp.Expr:
    """``tree``, the composed formula of a column of one reading of a relation, with each column
    it reads named as read through that reading (``path``, see :meth:`_Namer.path`): the formulas of
    the two readings of a self-join are over the same columns, and which reading each comes from
    is what the join means."""
    for column in tree.find_all(exp.Column):
        table = column.args.get('table')
        if table is None and _bound(column):
            continue
        # A column of no relation (of a table function, VALUES or an UNNEST) is named as read
        # through the reading too (``"#(base#1)".amount``): it is the reading's rows that differ.
        relation, reading = split_reading(table.name) if table is not None else ('', '')
        column.set('table', exp.to_identifier(reading_key(relation, reading + path), quoted=True))
    return tree


def _bound(column: exp.Column) -> bool:
    """Whether ``column`` is a parameter of a lambda around it (``x`` in ``x -> x + 1``)."""
    node = column.find_ancestor(exp.Lambda)
    while node is not None:
        if any(p.name == column.name for p in node.expressions):
            return True
        node = node.find_ancestor(exp.Lambda)
    return False


class ConditionTerms(NamedTuple):
    """A recorded condition, read: its label, the clause the label names, its SQL, and its terms."""

    label: str
    """``LEFT JOIN WHERE BEFORE LIMIT``, or empty for a condition with no label."""
    clause: str
    """What kind of condition it is, without where it applies: ``WHERE``, ``ON``, ``ORDER BY``."""
    rest: str
    """Its SQL."""
    terms: list[exp.Expr] | None
    """A GROUP BY, DISTINCT, DISTINCT ON or ORDER BY list item by item (an ORDER BY item with its
    direction), any other condition as one expression, empty if it does not parse, and None for one
    whose text names no column (a set operation, LIMIT, OFFSET, ROWS FROM or SAMPLE)."""


def condition_terms(text: str, parse: Callable[[str], exp.Expr | None]) -> ConditionTerms:
    """``text``, a recorded condition, read into its terms with ``parse``: what explain, describe and
    the lockfile all split a condition into."""
    label, rest = split_condition(text)
    clause = joined_reading(label)[0].partition(' BEFORE ')[0].rsplit(' JOIN ', 1)[-1]
    if clause in _LITERAL_CLAUSES:
        return ConditionTerms(label, clause, rest, None)
    template = _TERM_LISTS.get(clause)
    tree = parse(template.format(rest) if template else rest)
    terms: list[exp.Expr]
    if template is None:
        terms = [tree] if tree is not None else []
    elif clause == 'ORDER BY':
        order = tree.args.get('order') if isinstance(tree, exp.Select) else None
        terms = list(order.expressions) if isinstance(order, exp.Order) else []
    else:
        terms = list(tree.selects) if isinstance(tree, exp.Select) else []
    for term in terms:
        term.parent = None  # a term on its own, not an item of the query that parsed it
    return ConditionTerms(label, clause, rest, terms)


_JOINED = re.compile(r'(.*\bJOIN) (.+) ON')


def joined_reading(label: str) -> tuple[str, str | None]:
    """A join's label without the reading it names, and that reading: the build names it where the
    join's ON does not, as ``LEFT JOIN db.main."orders#2" ON: TRUE`` repeats ``LEFT JOIN ON: TRUE``
    (see :meth:`konstruct.core.sql.Canonical.conditions`)."""
    base, sep, before = label.partition(' BEFORE ')
    match = _JOINED.fullmatch(base)
    if match is None:
        return label, None
    return f'{match[1]} ON{sep}{before}', match[2]


_ORDINALS = ('first', 'second', 'third', 'fourth', 'fifth', 'sixth', 'seventh', 'eighth', 'ninth', 'tenth')
_READING = re.compile(r'(\d+)?((?:/\d+)*)(?:\((.+)\))?')


def _ordinal(number: str) -> str:
    value = int(number)
    if 0 < value <= len(_ORDINALS):
        return _ORDINALS[value - 1]
    suffix = 'th' if 10 <= value % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(value % 10, 'th')
    return f'{value}{suffix}'


def reading_words(name: str) -> str:
    """A relation's name as words, where it names one reading of a relation a query reads more
    than once (see :func:`konstruct.core.graph.split_reading`): ``orders#2`` is ``the second
    reading of orders``, ``orders#2/1`` the second reading through the first reference to the CTE
    that reads it, ``orders#2/1/3`` through the first reference to one CTE and then the third to
    another that reads that one, and ``orders#(base#1)`` orders as read through the first reading
    of base."""
    relation, reading = split_reading(name)
    if not reading:
        return relation
    match = _READING.fullmatch(reading)
    if match is None or not any(match.groups()):
        return f'{relation} (reading {reading})'
    number, path, through = match.groups()
    text = f'the {_ordinal(number)} reading of {relation}' if number else relation
    references = [_ordinal(r) for r in path.split('/') if r]
    if len(references) == 1:
        text += f', through the {references[0]} reference to its CTE'
    elif references:
        text += f', through the {references[0]} reference to one CTE' + ''.join(
            f', then the {r} to another' for r in references[1:]
        )
    if through:
        text += f', as read through {reading_words(through)}'
    return text


def reading_note(reading: str) -> str:
    """Which reading of a relation ``reading`` (the part of its label after ``#``) names, in words
    that follow the relation's name: ``2`` is ``second reading``, ``(stg_orders)`` ``read through
    stg_orders`` and ``2/1`` ``second reading, through the first reference to its CTE``."""
    match = _READING.fullmatch(reading)
    if match is None or not any(match.groups()):
        return f'reading {reading}'
    number, path, through = match.groups()
    parts = [f'{_ordinal(number)} reading'] if number else []
    references = [_ordinal(r) for r in path.split('/') if r]
    if len(references) == 1:
        parts.append(f'through the {references[0]} reference to its CTE')
    elif references:
        parts.append(
            f'through the {references[0]} reference to one CTE'
            + ''.join(f', then the {r} to another' for r in references[1:])
        )
    if through:
        parts.append(f'read through {reading_words(through)}')
    return ', '.join(parts)


_PART = r'(?:[A-Za-z_][\w$]*|"[^"]*"|`[^`]*`)'
_LABEL = r'(["`])([A-Za-z_][\w$]*)#((?:\d+(?:/\d+)*)?(?:\([^()"`]*\))?)\{quote}'
_LABELLED = re.compile(rf'((?:{_PART}\.)*){_LABEL.format(quote=2)}(\.{_PART})')
"""A column, with what qualifies it, whose relation is labelled with a reading
(``ecom."raw_orders#(stg_orders)".order_total``, ``"base#1".id``): the label is always quoted, as
``#`` is in no plain name, and always qualifies a column, so a column whose quoted name holds ``#``
(``orders."ADDR#2"``) is none."""
_RELATION_LABELLED = re.compile(rf'((?:{_PART}\.)*){_LABEL.format(quote=2)}()')
"""A relation alone labelled with a reading (``raw."orders#1"``), as a join's clause names it."""
_STRING = re.compile(r"('(?:[^']|'')*')")
_ESCAPED = re.compile(r'(?<=[\w"])%(?:2e|22)(?=[\w"])', re.IGNORECASE)


def readable(text: str, *, relation: bool = False) -> str:
    """``text``, SQL that Konstruct wrote, with each relation labelled with a reading named in words
    after the column it qualifies: ``ecom."raw_orders#(stg_orders)".order_total`` is
    ``ecom.raw_orders.order_total (read through stg_orders)``. The label tells readings apart in a
    formula, which locks, identities and graph.json keep; this is how text shows one to a reader.
    A string literal is left as it is. With ``relation``, ``text`` is a relation's name alone
    (``raw."orders#1"``)."""
    if '#' not in text:
        return text

    def worded(match: re.Match[str]) -> str:
        prefix, _, name, reading, column = match.groups()
        if not reading:
            return match[0]
        note = _ESCAPED.sub(lambda m: '.' if m[0].lower() == '%2e' else '"', reading_note(reading))
        return f'{prefix}{name}{column} ({note})'

    if relation:
        return _RELATION_LABELLED.sub(worded, text) if _RELATION_LABELLED.fullmatch(text) else text
    pieces = _STRING.split(text)
    return ''.join(piece if index % 2 else _LABELLED.sub(worded, piece) for index, piece in enumerate(pieces))


_CLAUSE_WORDS = {
    'WHERE': 'filtered by',
    'HAVING': 'groups filtered by',
    'QUALIFY': 'filtered after the window functions by',
    'GROUP BY': 'grouped by',
    'DISTINCT': 'made distinct on',
    'DISTINCT ON': 'made distinct on',
    'ORDER BY': 'ordered by',
    'LIMIT': 'limited to',
    'SELECT': 'selected',
}
STEP_WORDS = {'WINDOW': 'the window functions', 'LIMIT': 'the limit'}
"""The steps of a query a condition can come before, in words."""


def clause_words(label: str) -> tuple[str, str]:
    """A condition's clause (``LEFT JOIN ON BEFORE WINDOW``) in plain words, and the steps of the
    query it comes before: ``('left joined on', 'before the window functions')``. A clause with no
    wording here (a dbt materialisation) is in lower case."""
    base, _, before = label.partition(' BEFORE ')
    base, reading = joined_reading(base)
    if base in _CLAUSE_WORDS:
        words = _CLAUSE_WORDS[base]
    elif base.endswith((' JOIN ON', ' JOIN WHERE')) or base in ('JOIN ON', 'JOIN WHERE'):
        join, _, kind = base.rpartition(' ')
        words = join.lower().removesuffix('join') + 'joined'
        if reading is not None:
            words += f' to {readable(reading, relation=True)}'
        words += ' on' if kind == 'ON' else ' where'
    else:
        words = base.lower()
    return words, before_steps(before.split(', '))


def before_steps(steps: Iterable[str]) -> str:
    """The steps a condition stands before (``WINDOW``, ``LIMIT``), in words, each kind once: a
    filter before two windows is before the window functions."""
    said = list(dict.fromkeys(STEP_WORDS.get(s, s.lower()) for s in steps if s))
    return f'before {" and ".join(said)}' if said else ''


def split_condition(text: str) -> tuple[str, str]:
    """A recorded condition as its clause and its SQL: ``WHERE: a > 0`` gives ``('WHERE', 'a > 0')``.
    A condition with no clause gives an empty one."""
    clause, sep, rest = text.partition(': ')
    return (clause, rest) if sep else ('', text)


def short_sql(graph: Graph, sql: str, *, condition: bool = False) -> str:
    """An expression or condition from the graph with short relation names."""
    dialect = graph.meta.get('dialect')
    namer = _Namer(graph, dialect if isinstance(dialect, str) else None)
    return namer.condition(sql) if condition else namer.text(sql)


def _call(node: exp.Expr | None) -> bool:
    """Whether ``node`` prints as a function call, ``f(...)``: some functions print as operators
    (``a XOR b``), and parentheses around or inside those still matter."""
    return isinstance(node, exp.Func) and not isinstance(node, (exp.Binary, exp.Unary, exp.Connector))


def _droppable(inner: exp.Expr, parent: exp.Expr | None, field_of: bool = False) -> bool:
    """Whether brackets around ``inner`` under ``parent`` change nothing. ``field_of`` is a
    bracket that a field access applies to, ``(a).b``, which is field b of a, not column b of a."""
    if field_of:
        return False
    return (
        parent is None
        or isinstance(inner, (exp.Column, exp.Literal, exp.Paren))
        or _call(inner)
        or isinstance(parent, (exp.Paren, exp.If, exp.Case, exp.Alias))
        or _call(parent)
        or (isinstance(parent, exp.Connector) and isinstance(inner, exp.Predicate))
    )


def _unparen(tree: exp.Expr) -> exp.Expr:
    """Drop parentheses that substitution added where they change nothing: around a whole
    function argument, a CASE branch, another parenthesis or the whole formula.

    Children are tidied before their parents, so tidying a formula alone gives the same result
    as tidying it inside a larger one."""

    def droppable(node: exp.Paren) -> bool:
        return _droppable(
            node.this, node.parent, isinstance(node.parent, exp.Dot) and node.parent.this is node
        )

    # Reversed pre-order puts every node after its descendants, without recursion: a formula
    # can be thousands of levels deep (a wide sum, a long OR chain).
    root = tree
    for node in reversed(list(tree.dfs())):
        if isinstance(node, exp.Paren) and droppable(node):
            inner: exp.Expr = node.this
            if node.parent is not None:
                node.replace(inner)
            else:
                inner.pop()
                root = inner
    return root


_TOKEN = re.compile(r'KSLOT\d+KSLOT')
_TOKENS = re.compile(r'(KSLOT\d+KSLOT)')
# The name a column's relation is given to find where that name stands in the column's text.
_MARK = 'KRELATIONK'
# Where an input can be placed as text: every dialect prints these nodes the same whatever their
# operand is. Elsewhere (MOD in BigQuery, INTERVAL, ANY, boolean operators in T-SQL, string
# functions in DuckDB) the printer looks at the operand, so the column's tree is composed.
_TEXT_CONTEXTS: tuple[type[exp.Expr], ...] = (
    exp.Add,
    exp.Sub,
    exp.Mul,
    exp.Div,
    exp.EQ,
    exp.NEQ,
    exp.GT,
    exp.GTE,
    exp.LT,
    exp.LTE,
    exp.Coalesce,
    exp.Case,
    exp.If,
    exp.Sum,
    exp.Avg,
    exp.Min,
    exp.Max,
    exp.Count,
    exp.Nullif,
    exp.Round,
    exp.Abs,
    exp.Anonymous,
    exp.Cast,
    exp.Neg,
    exp.Is,
    exp.In,
    exp.Between,
    exp.Like,
    exp.DPipe,
    exp.Distinct,
    exp.Window,
    exp.Dot,
)


def _prints_alike(column: exp.Expr) -> bool:
    """Whether an input in ``column``'s place prints the same as text as within the tree."""
    child, parent = column, column.parent
    while isinstance(parent, exp.Paren):
        child, parent = parent, parent.parent
    if isinstance(parent, exp.If) and child.arg_key == 'this':
        return False  # a condition: T-SQL prints a non-boolean one as `x <> 0`
    return parent is None or type(parent) in _TEXT_CONTEXTS


class _Ref:
    """A column in a composed formula's text: how it prints, and the text before and after its
    relation's name, which is all that reading the formula through another relation renames."""

    __slots__ = ('after', 'before', 'key', 'read', 'reading', 'relation', 'text')

    def __init__(
        self, text: str, before: str, after: str, key: tuple[str, str, str], relation: str, reading: str
    ) -> None:
        self.text = text
        self.before = before
        self.after = after
        self.key = key
        """The catalog, schema and relation it names, as :meth:`Explainer._read_through` matches."""
        self.relation = relation
        self.reading = reading
        self.read: dict[str, _Ref] = {}
        """This column read through each path it has been read through, made once."""


def _render(fragments: tuple[str, ...] | list[str], refs: tuple[_Ref, ...] | list[_Ref]) -> str:
    """The text of a formula held as the text between its columns and the columns."""
    pieces: list[str] = [''] * (2 * len(refs) + 1)
    pieces[0::2] = fragments
    pieces[1::2] = [ref.text for ref in refs]
    return ''.join(pieces)


@dataclass
class _Text:
    """A column's composed formula as text, with what substitution needs to place it in another
    formula: the kind of node its formula starts with before brackets are tidied (``root``), and
    the first that is not a bracket (``core``)."""

    text: str | None
    sources: frozenset[str]
    complete: bool
    size: int = 0
    original: str | None = None
    root: type[exp.Expr] = exp.Column
    core: type[exp.Expr] = exp.Column
    deep: bool = False
    """Cut short by :data:`MAX_DEPTH` somewhere below: it holds only at the depth it was composed at."""
    fragments: tuple[str, ...] | None = None
    """The text between the columns of the formula, one more than ``refs``: what lets a formula
    read through another relation be renamed by its columns rather than composed again as a tree.
    None where some column in it is not a :class:`_Ref`."""
    refs: tuple[_Ref, ...] = ()

    @property
    def atomic(self) -> bool:
        """Whether substitution places it without brackets of its own."""
        return issubclass(self.root, (exp.Column, exp.Literal, exp.Paren)) or _call(self.root())


@dataclass
class _Composed:
    """A column's formula with its inputs substituted, the source columns it reached, and whether
    every column on the way had an expression."""

    tree: exp.Expr | None
    """The composed formula, already with short names."""
    sources: frozenset[str]
    complete: bool
    size: int = 0
    """Approximate length of the composed formula as SQL, to keep substitution within budget."""
    original: str | None = None
    """The column's own expression with short names, before substitution."""
    deep: bool = False
    """Cut short by :data:`MAX_DEPTH` somewhere below: it holds only at the depth it was composed at."""


class Explainer:
    """Explains columns of one graph, composing each column once however many ask for it."""

    def __init__(
        self,
        graph: Graph,
        max_composed: int = MAX_COMPOSED,
        *,
        qualified: bool = False,
        boundary: Iterable[str] = (),
    ) -> None:
        self.graph = graph
        self.boundary = frozenset(boundary)
        """Columns composed as sources whatever their formula: where another build's view stopped."""
        self.max_composed = max_composed
        dialect = graph.meta.get('dialect')
        self.namer = _Namer(graph, dialect if isinstance(dialect, str) else None)
        self.namer.qualified = qualified
        self.memo: dict[str, _Composed] = {}
        self.active: set[str] = set()
        self.texts: dict[str, _Text] = {}
        self.writing: set[str] = set()
        # A formula cut short by the depth limit is kept for the depth it was composed at only:
        # composed nearer the top, the same column goes further.
        self.deep_memo: dict[tuple[str, int], _Composed] = {}
        self.deep_texts: dict[tuple[str, int], _Text] = {}
        self.shared: dict[str, dict[str, frozenset[str]]] = {}
        self.upstream: dict[str, frozenset[str]] = {}
        self.named: dict[frozenset[str], frozenset[tuple[str, str, str]]] = {}

    def _keep_text(self, node: Node, depth: int, result: _Text) -> _Text:
        if result.deep:
            self.deep_texts[node.id, depth] = result
        else:
            self.texts[node.id] = result
        return result

    def _keep(self, node: Node, depth: int, result: _Composed) -> _Composed:
        if result.deep:
            self.deep_memo[node.id, depth] = result
        else:
            self.memo[node.id] = result
        return result

    def composed_text(self, node: Node) -> str | None:
        """The composed formula of ``node`` with short names, rendered once per column."""
        return self.compose_text(node).text

    def compose_text(self, node: Node, depth: int = 0) -> _Text:
        """What :meth:`compose` gives, tidied and printed, built as text: each column's own
        formula is printed once with its inputs left as placeholders, and their composed texts
        are put in their places, with the brackets the composed tree would keep. This gives the
        same text without copying and printing ever larger trees."""
        found = self.texts.get(node.id) or self.deep_texts.get((node.id, depth))
        if found is not None:
            return found
        if node.id in self.writing or depth > MAX_DEPTH:
            return _Text(None, frozenset(), False, deep=depth > MAX_DEPTH)
        graph = self.graph
        if node.id in self.boundary:
            return self._keep_text(node, depth, _Text(None, frozenset({node.id}), True))
        builder = same_relation(graph, node)
        if builder is not None:
            self.writing.add(node.id)
            found = self.compose_text(builder, depth + 1)
            self.writing.discard(node.id)
            return self._keep_text(node, depth, found)
        expression = recorded(node)
        upstream = composed_from(graph, node)
        if expression is None:
            leaf = _Text(
                None,
                frozenset() if upstream else frozenset({node.id}),
                not upstream and not _partial(graph, node),
            )
            self.texts[node.id] = leaf
            return leaf
        parsed = self.namer.parse(expression)
        if parsed is None:
            failed = _Text(None, frozenset(), False)
            self.texts[node.id] = failed
            return failed
        if _TOKEN.search(expression):
            return self._tree_text(node, depth)
        tree: exp.Expr = parsed
        self.writing.add(node.id)
        unsafe = False
        shared = self._shared(graph.parent_of(node))
        by_name = {(u.parent or '', u.name.lower()): u for u in upstream}
        by_relation = {}
        for u in upstream:
            owner = graph.parent_of(u)
            if owner is not None and owner.relation:
                by_relation[(owner.relation.lower(), u.name.lower())] = u
        sources: set[str] = set()
        complete = True
        deep = False
        size = len(expression)
        slots: dict[str, _Text] = {}
        # Each input's formula as fragments and columns, renamed where it is read through another
        # relation; and each column the formula keeps, in its own place. Both are placeholders in
        # the printed formula, so its text is the fragments put together.
        parts: dict[str, tuple[tuple[str, ...] | None, tuple[_Ref, ...]]] = {}
        leaves: dict[str, _Ref] = {}

        def kept(name: str, relation: Node, reading: str) -> exp.Expr:
            ref = self.namer.short_ref(name, relation, reading)
            if ref is None:
                return self.namer.column(name, relation, reading)
            token = f'KSLOT{len(slots) + len(leaves)}KSLOT'
            leaves[token] = ref
            # Still a column, so whatever prints around it prints as it would around the column.
            return exp.Column(this=exp.Identifier(this=token, quoted=False))

        def substitute(item: exp.Expr) -> exp.Expr:
            nonlocal complete, deep, size, unsafe
            if not isinstance(item, exp.Column):
                return item
            found = self.namer.locate(item)
            if found is None:
                return item
            relation, name, reading = found
            target = (
                by_name.get((relation.id, name.lower()))
                or (by_relation.get((relation.relation.lower(), name.lower())) if relation.relation else None)
                or graph.nodes.get(f'{relation.id}#{name}')
            )
            if target is None:
                return kept(name, relation, reading)
            inner = self.compose_text(target, depth + 1)
            sources.update(inner.sources)
            complete = complete and inner.complete
            deep = deep or inner.deep
            if inner.text is None:
                return kept(name, relation, reading)
            if size + inner.size > self.max_composed:
                complete = False
                return kept(name, relation, reading)
            size += inner.size
            unsafe = unsafe or not _prints_alike(item)
            refs = inner.refs
            through = None if reading else shared.get(_relation_key(relation))
            if reading or through is not None:
                # A reading of a relation read more than once, or one reached another way too,
                # names its inputs as read through it, as _read_as and _read_through do the tree.
                if inner.fragments is None:
                    unsafe = True
                    return item
                path = self.namer.path(relation, reading)
                reread = self.namer.reread
                if through is None:
                    refs = tuple(reread(ref, path) for ref in refs)
                else:
                    named = self._named(through)
                    refs = tuple(reread(ref, path) if ref.key in named else ref for ref in refs)
            token = f'KSLOT{len(slots) + len(leaves)}KSLOT'
            slots[token] = inner
            parts[token] = (inner.fragments, refs)
            return exp.Var(this=token)

        original = self.namer.text(expression)
        tree = tree.transform(substitute, copy=False)
        if unsafe:
            # An input sits where a dialect prints by the kind of its operand: compose the tree.
            self.writing.discard(node.id)
            return self._tree_text(node, depth)
        # What the composed tree's formula would start with, before its brackets are tidied.
        first: _Text | None = slots.get(tree.name) if isinstance(tree, exp.Var) else None
        if first is not None:
            root, core = (first.root if first.atomic else exp.Paren), first.core
        else:
            root = type(tree)
            below: exp.Expr = tree
            while isinstance(below, exp.Paren):
                below = below.this
            held = slots.get(below.name) if isinstance(below, exp.Var) else None
            core = held.core if held is not None else type(below)
        wrap: dict[str, bool] = {}
        # A bracket of the column's own around an input: the input's own bracket, if it has
        # one, goes, and this one stays where the input's first node needs it.
        # Innermost first, so of several brackets around one input the outermost decides.
        for paren in [n for n in reversed(list(tree.dfs())) if isinstance(n, exp.Paren)]:
            inside = paren.this
            held = slots.get(inside.name) if isinstance(inside, exp.Var) else None
            if held is None:
                continue
            parent = paren.parent
            field_of = isinstance(parent, exp.Dot) and parent.this is paren
            wrap[inside.name] = not _droppable(held.core(), parent, field_of)
            if parent is None:
                inside.pop()
                tree = inside
            else:
                paren.replace(inside)
        for token, held in slots.items():
            if token in wrap:
                continue
            place = next((v for v in tree.find_all(exp.Var) if v.name == token), None)
            parent = place.parent if place is not None else None
            field_of = isinstance(parent, exp.Dot) and place is not None and parent.this is place
            bracketed = issubclass(held.root, exp.Paren) or not held.atomic
            wrap[token] = bracketed and not _droppable(held.core(), parent, field_of)
        tree = _unparen(tree)
        # Brackets go in as nodes, so the dialect prints them as it would the composed tree's.
        for place in [v for v in tree.find_all(exp.Var) if v.name in slots and wrap[v.name]]:
            if place is tree:
                tree = exp.Paren(this=place)
            else:
                place.replace(exp.Paren(this=exp.Var(this=place.name)))
        # A column the formula keeps that is not a placeholder (one of no relation the graph has)
        # cannot be renamed by its relation, so the text is not kept in fragments.
        whole = all(c.name in leaves for c in tree.find_all(exp.Column))
        text = tree.sql(dialect=self.namer.sqlglot, copy=False)
        self.writing.discard(node.id)
        if sorted(_TOKEN.findall(text)) != sorted([*slots, *leaves]):
            # A dialect printed a placeholder twice or not at all: compose the tree instead.
            return self._tree_text(node, depth)
        pieces = _TOKENS.split(text)
        fragments: list[str] | None = [pieces[0]]
        refs: list[_Ref] = []
        if whole and all(held[0] is not None for held in parts.values()):
            assert fragments is not None
            for index in range(1, len(pieces), 2):
                ref = leaves.get(pieces[index])
                if ref is not None:
                    refs.append(ref)
                    fragments.append(pieces[index + 1])
                    continue
                inner_fragments, inner_refs = parts[pieces[index]]
                assert inner_fragments is not None
                fragments[-1] += inner_fragments[0]
                fragments.extend(inner_fragments[1:])
                refs.extend(inner_refs)
                fragments[-1] += pieces[index + 1]
            text = _render(fragments, refs)
        else:
            fragments = None

            def put(token: str) -> str:
                ref = leaves.get(token)
                if ref is not None:
                    return ref.text
                held_fragments, held_refs = parts[token]
                if held_fragments is None:
                    return slots[token].text or ''
                return _render(held_fragments, held_refs)

            text = ''.join(put(piece) if index % 2 else piece for index, piece in enumerate(pieces))
        result = _Text(
            text,
            frozenset(sources),
            complete,
            size,
            original,
            root,
            core,
            deep,
            tuple(fragments) if fragments is not None else None,
            tuple(refs),
        )
        return self._keep_text(node, depth, result)

    def _tree_text(self, node: Node, depth: int) -> _Text:
        """A column's composed text by composing and printing its tree, as :meth:`compose` does."""
        # Columns being composed as text further up are where a cycle stops, for the tree as well.
        added = self.writing - self.active
        self.active |= added
        try:
            composed = self.compose(node, depth)
        finally:
            self.active -= added
        if composed.tree is None:
            result = _Text(
                None,
                composed.sources,
                composed.complete,
                composed.size,
                composed.original,
                deep=composed.deep,
            )
        else:
            tree = composed.tree.copy()
            below = tree
            while isinstance(below, exp.Paren):
                below = below.this
            result = _Text(
                _unparen(tree).sql(dialect=self.namer.sqlglot, copy=False),
                composed.sources,
                composed.complete,
                composed.size,
                composed.original,
                type(composed.tree),
                type(below),
                composed.deep,
            )
        return self._keep_text(node, depth, result)

    def compose(self, node: Node, depth: int = 0) -> _Composed:
        """``node``'s expression with every input column replaced by that column's own composed
        expression; a column without an expression is a source (or, if it has inputs, a gap)."""
        found = self.memo.get(node.id) or self.deep_memo.get((node.id, depth))
        if found is not None:
            return found
        if node.id in self.active or depth > MAX_DEPTH:
            return _Composed(None, frozenset(), False, deep=depth > MAX_DEPTH)
        graph = self.graph
        if node.id in self.boundary:
            return self._keep(node, depth, _Composed(None, frozenset({node.id}), True))
        builder = same_relation(graph, node)
        if builder is not None:
            self.active.add(node.id)
            found = self.compose(builder, depth + 1)
            self.active.discard(node.id)
            return self._keep(node, depth, found)
        expression = recorded(node)
        upstream = composed_from(graph, node)
        if expression is None:
            leaf = _Composed(
                None,
                frozenset() if upstream else frozenset({node.id}),
                not upstream and not _partial(graph, node),
            )
            self.memo[node.id] = leaf
            return leaf
        parsed = self.namer.parse(expression)
        if parsed is None:
            failed = _Composed(None, frozenset(), False)
            self.memo[node.id] = failed
            return failed
        # The column's own expression is named before substitution, so the parsed tree, which
        # nothing else holds, can then be rewritten in place.
        original = self.namer.text(expression)
        self.active.add(node.id)
        result = self._substituted(
            parsed, self.inputs(node, upstream), depth, len(expression), owner=self.graph.parent_of(node)
        )
        self.active.discard(node.id)
        result.original = original
        return self._keep(node, depth, result)

    def _shared(self, owner: Node | None) -> dict[str, frozenset[str]]:
        """For each relation ``owner`` is built from, the relations upstream of it that ``owner``
        also reaches another way: read directly, or through another relation. A formula composed
        through it names their columns as read through it (``"orders#(main.m)"``), apart from the
        same columns reached the other way, which are other rows."""
        if owner is None:
            return {}
        found = self.shared.get(owner.id)
        if found is None:
            inputs = {
                _relation_key(self.graph.nodes[e.source])
                for e in self.graph.in_edges(owner.id, 'feeds')
                if e.source in self.graph.nodes and self.graph.nodes[e.source].kind in RELATION_KINDS
            }
            found = {}
            if len(inputs) > 1:
                reach = {key: self._upstream(key) | {key} for key in inputs}
                counts = Counter(r for reached in reach.values() for r in reached)
                for key, reached in reach.items():
                    both = frozenset(r for r in reached if counts[r] > 1 and r != key)
                    if both:
                        found[key] = both
            self.shared[owner.id] = found
        return found

    def _upstream(self, key: str) -> frozenset[str]:
        """The relations upstream of the relation ``key``, by the relations each is built from."""
        found = self.upstream.get(key)
        if found is not None:
            return found
        graph = self.graph
        seen: set[str] = set()
        stack = [key]
        while stack:
            current = stack.pop()
            nodes = graph.nodes_for_relation(current) or (
                [graph.nodes[current]] if current in graph.nodes else []
            )
            for node in nodes:
                for edge in graph.in_edges(node.id, 'feeds'):
                    source = graph.nodes.get(edge.source)
                    if source is None or source.kind not in RELATION_KINDS:
                        continue
                    upstream = _relation_key(source)
                    if upstream not in seen and upstream != key:
                        seen.add(upstream)
                        known = self.upstream.get(upstream)
                        if known is not None:
                            seen |= known
                        else:
                            stack.append(upstream)
        self.upstream[key] = frozenset(seen)
        return self.upstream[key]

    def _named(self, through: frozenset[str]) -> frozenset[tuple[str, str, str]]:
        """The catalog, schema and relation each relation in ``through`` is named by in a formula,
        worked out once for each set: what :meth:`_read_through` renames."""
        found = self.named.get(through)
        if found is None:
            named = set()
            for key in through:
                node = self.graph.node_for_relation(key) or self.graph.nodes.get(key)
                if node is not None:
                    short = self.namer.column('_', node)
                    named.add((short.catalog, short.db, split_reading(short.table)[0]))
            found = self.named[through] = frozenset(named)
        return found

    def _read_through(self, tree: exp.Expr, path: str, through: frozenset[str]) -> exp.Expr:
        """``tree`` with each column of a relation in ``through`` named as read through ``path``."""
        named = self._named(through)
        for column in tree.find_all(exp.Column):
            table = column.args.get('table')
            if table is None:
                continue
            relation, reading = split_reading(table.name)
            if (column.catalog, column.db, relation) in named:
                column.set('table', exp.to_identifier(reading_key(relation, reading + path), quoted=True))
        return tree

    def compose_sql(
        self, tree: exp.Expr, reads: Callable[[Node], None] | None = None, owner: Node | None = None
    ) -> exp.Expr:
        """A free expression, such as one of a relation's conditions, with every column in it
        replaced by that column's composed formula, as :meth:`compose` replaces a column's
        inputs, with brackets tidied. ``tree`` is rewritten in place; ``reads`` is called with
        each column of the graph it refers to; ``owner`` is the relation whose expression it is."""
        size = len(tree.sql(dialect=self.namer.sqlglot))
        composed = self._substituted(tree, self._resolver([]), -1, size, reads, owner)
        return _unparen(composed.tree) if composed.tree is not None else tree

    def _substituted(
        self,
        tree: exp.Expr,
        resolve: Callable[[exp.Column], tuple[Node, str, Node | None] | None],
        depth: int,
        size: int,
        reads: Callable[[Node], None] | None = None,
        owner: Node | None = None,
    ) -> _Composed:
        """``tree``, the expression of a column at ``depth`` of the relation ``owner``, with each
        column ``resolve`` finds in the graph replaced by its composed formula. ``size`` is the
        expression's length: formulas roughly double at each join, so the budget is checked
        before substituting, not after, and an input too large to inline stays a column
        reference."""
        shared = self._shared(owner)
        sources: set[str] = set()
        complete = True
        deep = False

        def substitute(item: exp.Expr) -> exp.Expr:
            nonlocal complete, deep, size
            if not isinstance(item, exp.Column):
                return item
            found = resolve(item)
            if found is None:
                return item
            relation, name, target = found
            located = self.namer.locate(item)
            reading = located[2] if located is not None else ''
            # Whatever happens next, a column that stays in the formula gets its short name.
            short = self.namer.column(name, relation, reading)
            if target is None:
                return short
            if reads is not None:
                reads(target)
            inner = self.compose(target, depth + 1)
            sources.update(inner.sources)
            complete = complete and inner.complete
            deep = deep or inner.deep
            if inner.tree is None:
                return short
            if size + inner.size > self.max_composed:
                complete = False
                return short
            size += inner.size
            tree = inner.tree.copy()
            if reading:
                tree = _read_as(tree, self.namer.path(relation, reading))
            elif (through := shared.get(_relation_key(relation))) is not None:
                tree = self._read_through(tree, self.namer.path(relation, ''), through)
            if isinstance(tree, (exp.Column, exp.Literal, exp.Paren)) or _call(tree):
                return tree
            return exp.Paren(this=tree)

        composed = tree.transform(substitute, copy=False)
        return _Composed(composed, frozenset(sources), complete, size, deep=deep)

    def inputs(
        self, node: Node, upstream: list[Node] | None = None
    ) -> Callable[[exp.Column], tuple[Node, str, Node | None] | None]:
        """How the columns in ``node``'s expression resolve: for each, the relation and column
        name it names, and the column node it reads when the graph has one."""
        return self._resolver(composed_from(self.graph, node) if upstream is None else upstream)

    def _resolver(self, upstream: list[Node]) -> Callable[[exp.Column], tuple[Node, str, Node | None] | None]:
        """How columns resolve given the input columns ``upstream``: first among them, by
        relation or by relation name, and then to any column of the graph."""
        graph = self.graph
        by_name = {(u.parent or '', u.name.lower()): u for u in upstream}
        # Needed only when a name does not match an input directly, so built on first use.
        by_relation: dict[tuple[str, str], Node] | None = None

        def relations() -> dict[tuple[str, str], Node]:
            nonlocal by_relation
            if by_relation is None:
                by_relation = {}
                for u in upstream:
                    owner = graph.parent_of(u)
                    if owner is not None and owner.relation:
                        by_relation[(owner.relation.lower(), u.name.lower())] = u
            return by_relation

        def resolve(item: exp.Column) -> tuple[Node, str, Node | None] | None:
            found = self.namer.resolve(item)
            if found is None:
                return None
            relation, name = found
            target = (
                by_name.get((relation.id, name.lower()))
                or (relations().get((relation.relation.lower(), name.lower())) if relation.relation else None)
                or graph.nodes.get(f'{relation.id}#{name}')
            )
            return relation, name, target

        return resolve

    def steps(self, column: Node) -> list[Step]:
        """Every column from ``column`` upstream, nearest first, with its formula and conditions."""
        graph = self.graph
        seen = {column.id}
        queue = [column]
        steps = []
        while queue:
            node = queue.pop(0)
            expression = recorded(node)
            owner = graph.parent_of(node)
            edges = graph.out_edges(node.id, 'derived_from')
            steps.append(
                Step(
                    column=node.id,
                    label=graph.label(node),
                    relation_kind=owner.kind if owner else 'column',
                    expression=self.namer.text(expression) if isinstance(expression, str) else None,
                    conditions=[self.namer.condition(c) for c in owner.attrs.get('conditions', [])]
                    if owner
                    else [],
                    inputs=[graph.label(graph.nodes[e.target]) for e in edges],
                    verified=[str(e.attrs['verified']) for e in edges if e.attrs.get('verified')],
                )
            )
            for edge in edges:
                if edge.target not in seen:
                    seen.add(edge.target)
                    queue.append(graph.nodes[edge.target])
        return steps

    def explain(self, column: Node) -> Explanation:
        """The formula behind ``column`` and how it composes down to sources (see :func:`explain`)."""
        raw = recorded(column)
        result = Explanation(
            column=column.id,
            label=self.graph.label(column),
            data_type=column.data_type,
            description=column.description,
            expression=self.namer.text(raw) if raw is not None else None,
            composed=None,
            terms=self.terms(column),
            documented_only=bool(column.attrs.get('documented_only')),
        )
        if raw is None:
            owner = self.graph.parent_of(column)
            if owner is not None and not result.documented_only:
                reason, warning = owner.attrs.get('partial_lineage'), owner.attrs.get('lineage_warning')
                result.partial_lineage = reason if isinstance(reason, str) else None
                result.lineage_warning = (
                    warning if result.partial_lineage and isinstance(warning, str) else None
                )
                # The lineage stops at a column its SQL builds from what Konstruct could not follow.
                result.complete = not result.partial_lineage
            return result
        composed = self.compose(column)
        result.composed = self.composed_text(column)
        result.sources = sorted(self.graph.label(self.graph.nodes[s]) for s in composed.sources)
        result.complete = composed.complete
        result.steps = self.steps(column)
        return result

    def terms(self, column: Node) -> list[dict[str, str]]:
        """The business terms defined on ``column`` (see :attr:`Explanation.terms`)."""
        found = []
        for edge in self.graph.in_edges(column.id, 'defines'):
            term = self.graph.nodes.get(edge.source)
            if term is None:
                continue
            source = term.attrs.get('declared_in') or (term.origins[0] if term.origins else 'definitions')
            found.append(
                {
                    'name': term.name,
                    'role': 'input' if edge.attrs.get('role') == 'input' else 'holds',
                    'source': str(source),
                    'path': term.path or '',
                }
            )
        return sorted(found, key=lambda t: (t['name'].lower(), t['role']))

    def fingerprints(self) -> dict[str, str]:
        """A hash per column of everything its summary depends on: its expression, its label and
        the fingerprints of the columns it is derived from (a Merkle hash over the lineage), so a
        cached summary is reused exactly when nothing upstream of the column changed."""
        graph = self.graph
        found: dict[str, str] = {}
        for start in graph.nodes.values():
            if start.kind != 'column' or start.id in found:
                continue
            stack: list[tuple[Node, bool]] = [(start, False)]
            on_stack = {start.id}
            while stack:
                node, expanded = stack.pop()
                upstream = composed_from(graph, node)
                if not expanded:
                    stack.append((node, True))
                    for other in upstream:
                        if other.id not in found and other.id not in on_stack:
                            on_stack.add(other.id)
                            stack.append((other, False))
                    continue
                parts = [
                    node.id,
                    graph.label(node),
                    str(node.attrs.get('expression', '')),
                    *sorted(f'{u.id}={found.get(u.id, "cycle")}' for u in upstream),
                ]
                found[node.id] = hashlib.sha256('\x00'.join(parts).encode('utf-8')).hexdigest()
                on_stack.discard(node.id)
        return found

    def summary(self, node: Node) -> dict[str, Any]:
        composed = self.compose_text(node)
        entry: dict[str, Any] = {'e': composed.original or self.namer.text(node.attrs['expression'])}
        text = self.composed_text(node)
        if text is not None and text != entry['e']:
            entry['c'] = text
            entry['s'] = sorted(self.graph.label(self.graph.nodes[s]) for s in composed.sources)
        if not composed.complete:
            entry['p'] = 1
        return entry

    def summaries(self, limit: int = 50_000, cache: _Cache | None = None) -> dict[str, Any]:
        """Formulas for every column that has one, and conditions for every relation, compactly:
        ``{"columns": {id: {"e": expression, "c": composed, "s": sources, "p": partial}},
        "conditions": {relation id: [condition, ...]}}``. Used by graph.html.

        With ``cache`` (the build cache), each column's summary is keyed by its fingerprint and
        each relation's conditions by their text and the names in the graph, so an update only
        recomputes what changed."""
        columns: dict[str, dict[str, Any]] = {}
        conditions: dict[str, list[str]] = {}
        dialect = self.namer.dialect
        prints = self.fingerprints() if cache is not None else {}
        names = (
            hashlib.sha256(
                '\x00'.join(
                    sorted(
                        f'{n.relation}={self.graph.label(n)}' for n in self.graph.nodes.values() if n.relation
                    )
                ).encode('utf-8')
            ).hexdigest()
            if cache is not None
            else ''
        )
        for node in self.graph.nodes.values():
            if node.kind == 'column' and recorded(node) is not None:
                if len(columns) >= limit:
                    continue
                if cache is None:
                    columns[node.id] = self.summary(node)
                else:
                    key = _cache_key('explain', prints[node.id], self.max_composed, dialect)
                    columns[node.id] = cache.get_or_compute(key, functools.partial(self.summary, node))
            elif node.attrs.get('conditions'):
                raw = [str(c) for c in node.attrs['conditions']]

                def shorten(raw: list[str] = raw) -> list[str]:
                    return [self.namer.condition(c) for c in raw]

                if cache is None:
                    conditions[node.id] = shorten()
                else:
                    conditions[node.id] = cache.get_or_compute(
                        _cache_key('conditions', raw, names, dialect), shorten
                    )
        return {'columns': columns, 'conditions': conditions}


def _cache_key(*parts: Any) -> str:
    return hashlib.sha256(jsonio.dumps(parts, sort_keys=True).encode('utf-8')).hexdigest()


class _Cache(Protocol):
    def get_or_compute(self, key: str, compute: Callable[[], Any]) -> Any: ...


def explain(graph: Graph, column: Node) -> Explanation:
    """The formula behind ``column`` and how it composes down to sources."""
    return Explainer(graph).explain(column)

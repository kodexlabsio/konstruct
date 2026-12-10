"""Every result as text: the CLI's output on a terminal, and ``str(result)`` everywhere else.

Each renderer turns one result type into lines of :class:`~konstruct.interfaces.layout.Text`
with the same shape: a header line naming what the result is about, a one-line summary, then
sections of aligned tables, trees and key and value blocks. Each result's ``text(style)`` calls
:func:`show` with its renderer: with no style it gives the stable ASCII text that pipes,
``grep``, coding agents and the golden files read, and with a terminal's style the drawn output.

This module imports no result type at run time, so loading it loads no analysis.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any, TypeVar

from konstruct.interfaces.layout import (
    Branch,
    Cell,
    Part,
    Style,
    Text,
    bar,
    blank,
    command,
    formula,
    header,
    pad,
    pairs,
    paragraph,
    printable,
    section,
    sql,
    table,
    tree,
    width_of,
    wrap,
)

if TYPE_CHECKING:
    from konstruct.analysis.atlas import Benchmark, Matched
    from konstruct.analysis.checksql import HistoryCheck, SqlCheck
    from konstruct.analysis.compile import Compiled
    from konstruct.analysis.conflict_data import ConflictsOnData
    from konstruct.analysis.conflicts import Conflicts
    from konstruct.analysis.contract import ContractCheck
    from konstruct.analysis.diff import Diff
    from konstruct.analysis.english import English
    from konstruct.analysis.erasure import ErasureMap
    from konstruct.analysis.explain import Explanation
    from konstruct.analysis.findings import TopFindings
    from konstruct.analysis.gate import Gate
    from konstruct.analysis.heal import Heal
    from konstruct.analysis.history import History
    from konstruct.analysis.integrity import KeyCheck, LinkCheck
    from konstruct.analysis.laws import Laws
    from konstruct.analysis.lock import LockCheck, LockResult
    from konstruct.analysis.mutation import MutationTesting
    from konstruct.analysis.proofs import Audited, Opened, Proved
    from konstruct.analysis.query import (
        Definitions,
        Description,
        EdgeItem,
        Item,
        Listing,
        PathResult,
        QueryResult,
        SearchResult,
        TermDefinition,
        Walk,
    )
    from konstruct.analysis.question import Brief
    from konstruct.analysis.receipts import Receipt, ReceiptCheck
    from konstruct.analysis.release_notes import ReleaseNotes
    from konstruct.analysis.semantic import SimilarResult
    from konstruct.analysis.sensitivity import Sensitivity
    from konstruct.analysis.simulate import Simulation
    from konstruct.analysis.timeline import Timeline
    from konstruct.analysis.twin import Twin
    from konstruct.analysis.verify import Verification
    from konstruct.analysis.why import Why
    from konstruct.analysis.whymoved import WhyMoved
    from konstruct.engine.trust import Trust
    from konstruct.interfaces.status import Status
    from konstruct.semantics.ontology import Ontology
    from konstruct.semantics.world import Connection, EntityDetail, Metric, Metrics

Lines = list[Text]

STATUS_ROLES = {'approved': 'ok', 'agreed': 'accent', 'draft': 'warn', 'retired': 'dim'}
CONFIDENCE_ROLES = {'verified': 'ok', 'declared': '', 'inferred': 'dim'}
EDGE_ROLES = {'transformed': 'accent', 'direct': 'dim', 'reference': '', 'run': 'dim', 'seed': 'dim'}


Result = TypeVar('Result')


def show(lines: Callable[[Result, Style], Lines], result: Result, style: Style | None = None) -> str:
    """``result`` drawn by its renderer ``lines``: plain text with no style, else for a terminal."""
    style = style or Style()
    return style.render(lines(result, style))


# Shared pieces


def _plural(count: int, word: str, plural: str | None = None) -> str:
    return f'{count} {word if count == 1 else plural or word + "s"}'


def _note(style: Style, value: str | None, *, indent: int = 2) -> Lines:
    """A description under a heading: dim, on one line in plain text and wrapped on a terminal."""
    if not value:
        return []
    return paragraph(style, Text((' '.join(value.split()), 'dim')), indent=indent)


def _summary(style: Style, value: str | Text) -> Lines:
    """A summary sentence, wrapped on a terminal rather than cut."""
    return paragraph(style, value, indent=0)


def _commands(value: str, role: str = '') -> Text:
    """Text in ``role`` with each command in backticks picked out in the accent colour."""
    if value.count('`') % 2:
        return Text((value, role))
    out = Text()
    for index, piece in enumerate(value.split('`')):
        out.append(('`' + piece + '`', 'accent') if index % 2 else (piece, role))
    return out


def _status(value: str | None) -> Part:
    return (value or '', STATUS_ROLES.get(value or '', ''))


def _confidence(value: str, check: str | None = None) -> Text:
    """A fact's confidence, and a failed check of it beside it, so a failure is never missed."""
    text = Text((value, CONFIDENCE_ROLES.get(value, '')))
    if check == 'failed':
        text.append(('  check failed', 'error'))
    return text


def _edge(entry: Item) -> Cell:
    word = entry.transform or entry.role or entry.command or ''
    return (word, EDGE_ROLES.get(word, ''))


def _place(entry: Item) -> Cell:
    """Where a node lives: its file, and the task whose SQL made the edge."""
    if entry.through:
        return (f'{entry.path}  via {entry.through}' if entry.path else f'via {entry.through}', 'dim')
    return (entry.path or '', 'dim')


def _facts(entry: Item, style: Style) -> list[Cell]:
    """How a node was reached and what it is: edge, verification, kind, type and place. One call
    per node, as a walk can reach tens of thousands of them, and plain strings when nothing is
    coloured."""
    edge = entry.transform or entry.role or entry.command or ''
    verified = entry.verified or ''
    through = entry.through
    path = entry.path or ''
    place = (f'{path}  via {through}' if path else f'via {through}') if through else path
    if not style.colour:
        return [edge, verified, entry.relation_kind or entry.kind, entry.data_type or '', place]
    return [
        (edge, EDGE_ROLES.get(edge, '')),
        (verified, 'ok' if verified == 'confirmed' else 'warn'),
        (entry.relation_kind or entry.kind, 'dim'),
        (entry.data_type or '', 'dim'),
        (place, 'dim'),
    ]


def _verified(entry: Item) -> Cell:
    return (entry.verified or '', 'ok' if entry.verified == 'confirmed' else 'warn')


def _kind(entry: Item) -> Cell:
    return (entry.relation_kind or entry.kind, 'dim')


def _type(entry: Item) -> Cell:
    return (entry.data_type or '', 'dim')


def _conditions(style: Style, values: Sequence[str], *, indent: int = 2) -> Lines:
    """Join, filter and grouping conditions, the clause in words and aligned, the SQL highlighted,
    and the steps of the query it comes before after it."""
    from konstruct.analysis.explain import clause_words, split_condition

    split = [
        (clause_words(clause) if clause else ('', ''), rest) for clause, rest in map(split_condition, values)
    ]
    width = max((width_of(words) for (words, _), _ in split), default=0)
    lines: Lines = []
    for (words, after), rest in split:
        lead = Text(' ' * indent, (words.ljust(width), 'keyword'), '  ' if words else '')
        body = sql(rest)
        if after:
            body.append('  ').append((f'({after})', 'dim'))
        lines += wrap(style, body, first=lead, hanging=indent + width + 2)
    return lines


def _condition(condition: str) -> Text:
    """One recorded condition on a line: its clause in words, its SQL, and the steps of the query it
    comes before (``grouped by orders.id  (before the window functions)``)."""
    from konstruct.analysis.explain import clause_words, split_condition

    clause, rest = split_condition(condition)
    words, after = clause_words(clause) if clause else ('', '')
    text = Text((words, 'keyword'), ' ') if words else Text()
    text.append(sql(rest))
    if after:
        text.append('  ').append((f'({after})', 'dim'))
    return text


def _items(style: Style, entries: Sequence[Item], *, depth: bool = True) -> Lines:
    rows: list[list[Cell]] = []
    for entry in entries:
        hop: Cell = (str(entry.depth), 'dim') if depth and entry.depth is not None else None
        extra = (entry.command or entry.status or '', STATUS_ROLES.get(entry.status or '', 'dim'))
        rows.append([hop, entry.label, extra, _place(entry)])
    return table(style, rows, right=[0], flex=3)


def item_line(entry: Item) -> str:
    """One node on one line, as the tables show it: hops, name, edge, kind, type and file."""
    cells = [
        str(entry.depth) if entry.depth is not None else '',
        entry.label,
        entry.transform or entry.role or '',
        entry.verified or '',
        entry.relation_kind or entry.kind,
        entry.data_type or '',
        entry.status or entry.command or '',
        _place(entry)[0],  # type: ignore[index]
    ]
    return '  '.join(c for c in cells if c)


def edge_line(edge: EdgeItem) -> str:
    """One edge on one line, as the Connections section shows it."""
    extra = edge.transform or edge.role
    return f'{edge.source_label}  {edge.kind} ->  {edge.target_label}' + (f'  {extra}' if extra else '')


# Impact and trace


def walk_lines(walk: Walk, style: Style) -> Lines:
    target = walk.target
    title = 'Downstream of' if walk.direction == 'downstream' else 'Upstream of'
    lines = [header(title, target.label, target.relation_kind or target.kind, target.data_type)]
    lines += _note(style, target.description)
    lines += _summary(style, walk.summary())
    joining = len(walk.joins_and_filters)
    if joining:
        # Counted among the relations by the summary, which --json and the MCP tool give as it is;
        # a relation that also derives a column from it is one of them.
        verb = 'reads' if joining == 1 else 'read'
        lines += _summary(style, f'{joining} of the relations {verb} the column in a join or filter.')
    lineage = _lineage(walk, style)
    if lineage:
        lines += [blank(), section('Lineage'), *lineage]
    column = target.kind == 'column'
    # Every relation the summary counts, those the tree shows too: its count is the summary's.
    reached = walk.reached_relations
    if column and reached:
        joined = {r.id for r in walk.joins_and_filters}
        rows: list[list[Cell]] = [[r.label, _kind(r), _place(r)] for r in reached]
        if joined:
            for row, relation in zip(rows, reached, strict=True):
                row.insert(2, ('joins or filters' if relation.id in joined else '', 'dim'))
        lines += [blank(), section('Relations', len(reached)), *table(style, rows, flex=len(rows[0]) - 1)]
    if not column and walk.columns:
        lines += [blank(), section('Columns', len(walk.columns))]
        rows = [[(str(c.depth), 'dim'), c.label, *_facts(c, style)] for c in walk.columns]
        lines += table(style, rows, right=[0], flex=6, drop=[4, 5, 3])
    if walk.filtered_by:
        lines += [blank(), section('Columns that filter or join its relation', len(walk.filtered_by))]
        rows = [[c.label, _kind(c), _type(c), _place(c)] for c in walk.filtered_by]
        lines += table(style, rows, flex=3)
    for key, heading in (('tests', 'Tests'), ('exposures', 'Exposures'), ('tasks', 'Orchestration')):
        entries: list[Item] = getattr(walk, key)
        if entries:
            lines += [blank(), section(heading, len(entries)), *_items(style, entries)]
    if walk.terms:
        lines += [blank(), section('Business terms', len(walk.terms))]
        lines += table(style, [[t.label, _status(t.status), _place(t)] for t in walk.terms], flex=2)
    if walk.entities:
        lines += [blank(), section('Business entities', len(walk.entities))]
        rows = [[name, (', '.join(relations), 'dim')] for name, relations in walk.entities.items()]
        lines += table(style, rows, flex=1)
    return lines


def _lineage(walk: Walk, style: Style) -> Lines:
    """The walk as a tree from the target: columns for a column, relations for a relation."""
    target = walk.target
    if target.kind == 'column':
        shown = [*walk.columns, *walk.joins_and_filters, *(r for r in walk.relations if r.depth is not None)]
    else:
        shown = [r for r in (*walk.relations, *walk.joins_and_filters) if r.depth is not None]
    if not shown:
        return []
    shown.sort(key=lambda i: (i.depth or 0, i.label))
    ids = {i.id for i in shown}
    start = set(walk.start)
    branches = {i.id: Branch(i.label, _facts(i, style)) for i in shown}
    root = Branch((target.label, 'subject'), ['', '', _kind(target), _type(target), _place(target)])

    def parent(node_id: str) -> str | None:
        seen: set[str] = set()
        current = walk.parents.get(node_id)
        while current is not None and current not in seen:
            seen.add(current)
            if current in ids:
                return current
            if current in start:
                return None
            owner = walk.owners.get(current)
            if target.kind != 'column' and owner is not None and owner in ids:
                return owner
            current = walk.parents.get(current)
        return None

    for entry in shown:
        above = parent(entry.id)
        (branches[above] if above is not None else root).children.append(branches[entry.id])
    return tree(style, root, flex=5, drop=[3, 4, 2])


# Path, search, list and describe


def path_lines(result: PathResult, style: Style) -> Lines:
    if not result.found:
        return [Text(f'No path between {result.start.label} and {result.end.label}.')]
    steps = len(result.steps) - 1
    lines = [
        header(
            'Path from',
            Text((result.start.label, 'subject'), ' to ', (result.end.label, 'subject')),
            _plural(steps, 'step'),
        )
    ]
    rows = table(style, [[s.label, _kind(s), _place(s)] for s in result.steps], flex=2)
    for index, (step, row) in enumerate(zip(result.steps, rows, strict=True)):
        if index:
            arrow = style.glyph('down' if step.direction == 'forward' else 'up')
            lines.append(Text('  ', (f'{arrow} {step.via}', 'dim')))
        lines.append(row)
    return lines


def search_lines(result: SearchResult, style: Style) -> Lines:
    if not result.results:
        return [Text(f'Nothing matches {result.query!r}.')]
    return _matches(style, result.results, indent=0)


def _basis(entry: Item) -> Cell:
    """What a match by meaning rests on, when it is more than the node's own words."""
    return (f'by {entry.matched}', 'accent') if entry.matched not in (None, 'words') else ''


def _matches(style: Style, entries: Sequence[Item], *, indent: int) -> Lines:
    # A search by meaning says what each match rests on; a word search has no such column.
    by_meaning = any(_basis(entry) for entry in entries)
    rows: list[list[Cell]] = []
    for entry in entries:
        kind = entry.relation_kind or entry.kind
        facts = (f'{kind} {entry.data_type}' if entry.data_type else kind, 'dim')
        cells: list[Cell] = [entry.label, facts, _status(entry.status)]
        if by_meaning:
            cells.append(_basis(entry))
        rows.append([*cells, _place(entry)])
    lines: Lines = []
    for entry, row in zip(entries, table(style, rows, indent=indent, flex=3), strict=True):
        lines.append(row)
        lines += _note(style, entry.description, indent=indent + 4)
    return lines


def similar_lines(result: SimilarResult, style: Style) -> Lines:
    if not result.results:
        return [Text(f'Nothing is like {result.node.label}.')]
    lines = [header('Like', result.node.label, _plural(len(result.results), 'node'))]
    return lines + _matches(style, result.results, indent=2)


def listing_lines(result: Listing, style: Style) -> Lines:
    if not result.items:
        return [Text(f'No {" or ".join(result.kinds)} nodes.')]
    rows: list[list[Cell]] = [[i.label, (i.kind, 'dim'), (i.path or '', 'dim')] for i in result.items]
    # Column headings only on a terminal: piped, every line is a record.
    headings = ['name', 'kind', 'path'] if style.width is not None else None
    return table(style, rows, indent=0, flex=2, headers=headings)


HIDDEN_ATTRS = frozenset(
    {
        'fqn',
        'dbt_name',
        'checksum',
        'view_sql',
        'expression',
        'conditions',
        'description',
        'nullable',
        'read_before',
        'star_reads',
        'keyed_joins',
        'makes_rows',
    }
)


def description_lines(result: Description, style: Style) -> Lines:
    from konstruct.analysis.query import _attr_text

    node = result.node
    lines = [header('', node.label, node.relation_kind or node.kind, node.data_type)]
    lines += _note(style, node.description)
    facts: list[tuple[str, Cell]] = [
        ('id', Text((node.id, 'dim'))),
        ('relation', result.relation),
        ('path', node.path),
        ('formula', sql(result.expression) if result.expression else None),
        ('from', ', '.join(result.origins)),
    ]
    for key, value in result.attrs.items():
        if key not in HIDDEN_ATTRS and value not in (None, '', [], {}):
            facts.append((key.replace('_', ' '), _attr_text(value)))
    lines += [blank(), *pairs(style, facts)]
    if result.columns:
        lines += [blank(), section('Columns', len(result.columns))]
        rows = [[c.name, _type(c), (' '.join((c.description or '').split()), 'dim')] for c in result.columns]
        lines += table(style, rows, flex=2)
    if result.categories:
        lines += [blank(), section('Values', len(result.categories['values']))]
        lines += _values(style, result.categories)
    for key, heading in result.LISTS:
        values: list[str] = getattr(result, key)
        if not values:
            continue
        lines += [blank(), section(heading, len(values))]
        if key == 'conditions':
            lines += _conditions(style, values)
        elif key == 'terms':
            lines += table(style, [[t.name, _status(t.status)] for t in result.neighbours[key]], flex=1)
        elif key in ('upstream', 'downstream'):
            lines += table(style, [[n.label, (n.kind, 'dim')] for n in result.neighbours[key]], flex=1)
        else:
            lines += table(style, [[v] for v in values])
    return lines


def _values(style: Style, categories: dict[str, Any]) -> Lines:
    """The values of a category column and how often each occurs, with how many rows were read."""
    rows: list[list[Cell]] = [[str(c['value']), (f'{c["count"]:,}', 'dim')] for c in categories['values']]
    lines = table(style, rows, flex=1)
    read = f'{categories["rows"]:,} rows read' + (
        ', the first of the table' if categories.get('sampled') else ''
    )
    nulls = f', {categories["nulls"]:,} null' if categories.get('nulls') else ''
    return [*lines, Text(('  ', ''), (read + nulls, 'dim'))]


# Definitions


def term_lines(term: TermDefinition, style: Style, *, indent: int = 0) -> Lines:
    from konstruct.analysis.query import _attr_text, _where

    lines = [Text(' ' * indent, (term.name, 'subject'), '  ', _status(term.status))]
    if term.definition:
        lines += [*paragraph(style, term.definition, indent=indent + 2), blank()]
    columns = [c.label for c in term.columns]
    width = max((width_of(c) for c in columns), default=0)
    facts: list[tuple[str, Cell]] = [
        (
            'owner',
            _attr_text(term.owner)
            if term.owner
            else Text(('no owner', 'warn' if term.status == 'approved' else 'dim')),
        ),
        ('approved', term.approved),
        ('also called', ', '.join(term.synonyms)),
        ('declared in', ' '.join(v for v in (term.source, term.metric_type) if v)),
        (
            'formula',
            sql(term.formula)
            if term.formula
            else Text((f'none: it reads {", ".join(term.lacking)}, which its model does not have', 'warn'))
            if term.lacking
            else None,
        ),
        ('grain', term.grain),
        ('unit', ' '.join(v for v in (term.unit, term.currency) if v)),
        ('required filters', sql('; '.join(term.filters)) if term.filters else None),
        ('exceptions', term.exceptions),
        ('related', ', '.join(term.related)),
        ('a kind of', ', '.join(term.broader)),
        ('kinds', ', '.join(term.narrower)),
        ('built from', ', '.join(term.uses)),
        ('and so from', ', '.join(n for n in term.built_from if n not in term.uses)),
        ('defined in', _where(term.path, term.line, term.iri)),
    ]
    if term.columns:
        for index, column in enumerate(term.columns):
            facts.append(
                (
                    'columns' if index == 0 else '',
                    Text(pad(column.label, width), '  ', (column.data_type or '', 'dim')),
                )
            )
    else:
        facts.append(('columns', Text(('none bound', 'warn'))))
    key_width = max(len(k) for k, v in facts if v)
    return [*lines, *pairs(style, facts, indent=indent + 2, width=key_width)]


def definitions_lines(result: Definitions, style: Style) -> Lines:
    if not result.terms:
        target = result.column.label if result.column else repr(result.query)
        return [Text(f'No business term defines {target}. Add one to definitions.yml.')]
    lines: Lines = []
    if result.column:
        lines += [header('Terms defining', result.column.label), blank()]
    for index, term in enumerate(result.terms):
        if index:
            lines.append(blank())
        lines += term_lines(term, style)
    return lines


# Free-text query


def query_lines(result: QueryResult, style: Style) -> Lines:
    if not result.matches:
        return [
            Text(
                f'Nothing in the graph matches {result.question!r}. Try `konstruct search` with a table or column name.'
            )
        ]
    lines: Lines = []
    if result.definitions:
        lines.append(section('Definitions'))
        for index, term in enumerate(result.definitions):
            if index:
                lines.append(blank())
            lines += term_lines(term, style, indent=2)
        lines.append(blank())
    lines += [section('Best matches'), *_matches(style, result.matches, indent=2)]
    if result.edges:
        shown = result.edges[: result.EDGE_LIMIT]
        arrow = style.glyph('arrow')
        rows: list[list[Cell]] = [
            [
                e.source_label,
                Text((f'{e.kind} {arrow}', 'dim')),
                e.target_label,
                Text((e.transform or e.role or '', EDGE_ROLES.get(e.transform or e.role or '', ''))),
            ]
            for e in shown
        ]
        lines += [blank(), section('Connections', len(result.edges)), *table(style, rows, flex=2)]
        if len(result.edges) > len(shown):
            lines.append(Text((f'  and {len(result.edges) - len(shown)} more', 'dim')))
    for walk in (result.impact, result.lineage):
        if walk is not None:
            lines += [blank(), *walk_lines(walk, style)]
    return lines


# Formulas


def _no_expression(result: Explanation) -> str:
    """Why ``result``'s column has no expression, as far as the graph says."""
    from konstruct.analysis.findings import GAP_REASONS

    if result.documented_only:
        return (
            "No expression recorded: this column is described in dbt's YAML, and the model does not build it."
        )
    if result.partial_lineage in GAP_REASONS:
        return f'No expression recorded: the SQL that builds it {GAP_REASONS[result.partial_lineage]}.'
    return (
        'No expression recorded: this column is read from a source, or the SQL that builds it could not '
        'be analysed.'
    )


def explanation_lines(result: Explanation, style: Style) -> Lines:
    lines = [header('Formula of', result.label, result.data_type)]
    lines += _note(style, result.description)
    if result.terms:
        lines += [blank(), section('Business terms', len(result.terms))]
        lines += table(
            style,
            [
                [t['name'], 'holds it' if t['role'] == 'holds' else 'reads it', t['source'], t['path']]
                for t in result.terms
            ],
        )
    if result.expression is None:
        lines += [
            blank(),
            *paragraph(style, _no_expression(result)),
            *([blank(), *paragraph(style, result.lineage_warning)] if result.lineage_warning else []),
        ]
        return lines
    lines += [blank(), *formula(style, result.expression)]
    if result.composed and result.composed != result.expression:
        lines += [blank(), section('In terms of sources'), *formula(style, result.composed)]
    if not result.complete:
        lines.append(Text(('  partial: some columns on the way have no recorded expression', 'warn')))
    if result.sources:
        lines += [
            blank(),
            section('Sources', len(result.sources)),
            *table(style, [[s] for s in result.sources]),
        ]
    derived = [s for s in result.steps if s.expression is not None]
    if derived:
        lines += [blank(), section('Step by step', len(derived))]
        for step in derived:
            checked = bool(step.verified) and all(v == 'confirmed' for v in step.verified)
            lead = Text('  ', (step.label, 'strong'), (' = ', 'dim'))
            body = sql(step.expression or '')
            if checked:
                body.append('  ').append(('verified', 'ok'))
            lines += wrap(style, body, first=lead, hanging=6)
            lines += _conditions(style, step.conditions, indent=6)
    return lines


def english_lines(result: English, style: Style) -> Lines:
    lines = [header('In plain English', result.label)]
    if result.formula:
        lines += formula(style, result.formula)
    return [*lines, *_english(result, style)]


def english_section(result: English, style: Style) -> Lines:
    """The English under an explanation, as ``explain --english`` prints it."""
    return [section('In plain English'), *_english(result, style)]


def _english(result: English, style: Style) -> Lines:
    """The sentence, the rows each relation keeps, the grain, the terms and the names."""
    if result.sentence:
        lines = paragraph(style, result.sentence)
    elif result.english:
        lines = paragraph(style, f'{result.label} is {result.english}.')
    else:
        lines = paragraph(style, f'{result.label} is read from a source: it has no formula.')
    if not result.complete:
        lines.append(Text(('  partial: some columns on the way have no recorded expression', 'warn')))
    for rows in result.rows:
        lines += [blank(), Text('  ', ('In ', 'dim'), (rows.relation, 'strong'))]
        for text in rows.english:
            lines += wrap(style, Text(text), first=Text('    - '), hanging=6)
    if result.grain:
        lines += [blank(), *pairs(style, [('grain', result.grain)])]
    for term in result.terms:
        facts = [term.status or '', f'owner {term.owner}' if term.owner else '']
        if term.unit:
            facts.append(f'unit {term.unit}' + (f' ({term.currency})' if term.currency else ''))
        lead = Text('  ', ('term ', 'dim'), (repr(term.name), 'strong'))
        lines += [blank(), lead.append(('  ' + ', '.join(f for f in facts if f), 'dim'))]
        for text in term.english:
            lines += wrap(style, Text(('requires ', 'dim'), text), first=Text('    - '), hanging=6)
    if result.names:
        lines += [blank(), section('Names', len(result.names))]
        lines += table(style, [[n.wording, Text((n.column, 'dim'))] for n in result.names])
    if result.verbatim:
        lines += [blank(), section('Quoted as SQL', len(result.verbatim))]
        lines += _note(style, 'These parts have no wording in the grammar, so they are given as SQL.')
    return lines


# Changes


_CHANGE_ROLES = {'added': 'ok', 'removed': 'error', 'changed': 'warn'}


def diff_lines(result: Diff, style: Style) -> Lines:

    files = len(result.source_files)
    lines = [
        header('Diff', f'{result.shown_base}..{result.shown_head}', _plural(files, 'file') + ' changed'),
        *_summary(style, result.summary()),
    ]
    width = 9

    def label(word: str, role: str = '') -> Text:
        return Text('  ', (word.ljust(width), role))

    def impact(data: dict[str, Any] | None) -> Lines:
        shown = result._impact_line(data)
        if not shown:
            return []
        return wrap(style, Text(('affects ', 'dim'), shown), first=label(''), hanging=width + 2)

    for relation in result.relations:
        if not relation.changed and not relation.note:
            continue
        lines += [
            blank(),
            Text(
                (relation.path, 'strong'), (f'  ({relation.kind} {relation.label}, {relation.status})', 'dim')
            ),
        ]
        if relation.note:
            lines += paragraph(style, Text((relation.note, 'warn')))
        for change in relation.columns:
            lines.append(
                Text(label(change.change, _CHANGE_ROLES.get(change.change, '')), (change.column, 'strong'))
            )
            if change.change == 'changed':
                for word, value in (('was', change.before), ('now', change.after)):
                    lines += formula(style, value or '', indent=width + 4, lead=f'{word}  ')
            for consumer in change.breaks:
                lines.append(Text(label(''), ('BREAKS', 'bad'), f' {consumer}, which still reads it'))
            lines += impact(change.impact)
        for sign, conditions in (('+', relation.conditions_added), ('-', relation.conditions_removed)):
            for condition in conditions:
                lead = Text(label('rows', 'accent'), (f'{sign} ', 'ok' if sign == '+' else 'error'))
                lines += wrap(style, _condition(condition), first=lead, hanging=width + 4)
        if relation.conditions_added or relation.conditions_removed:
            lines += impact(relation.rows_impact)
    for dag in result.dags:
        lines += [blank(), Text((dag.path, 'strong'), (f'  (DAG {dag.dag}, {dag.status})', 'dim'))]
        for word, entries, role in (
            ('task +', dag.tasks_added, 'ok'),
            ('task -', dag.tasks_removed, 'error'),
            ('after +', dag.dependencies_added, 'ok'),
            ('after -', dag.dependencies_removed, 'error'),
            ('runs', dag.runs_changed, 'warn'),
            ('sql', dag.sql_changed, 'warn'),
        ):
            lines += [label(word, role) + entry for entry in entries]
    for yaml_change in result.yaml:
        lines += [blank(), Text((yaml_change.path, 'strong'), ('  (dbt YAML)', 'dim'))]
        lines += [Text('  ', line) for line in yaml_change.lines()]
    for definitions_change in result.definitions:
        lines += [blank(), Text((definitions_change.path, 'strong'), ('  (business definitions)', 'dim'))]
        lines += [Text('  ', line) for line in definitions_change.lines()]
    if result.selection.modified_plus:
        lines += [blank(), Text(('dbt', 'title'), '  ', result.selection.summary())]
        lines += command(style, result.selection.command())
    if result.other:
        lines += [
            blank(),
            *paragraph(style, Text(('Not analysed: ', 'dim'), ', '.join(result.other)), indent=0),
        ]
    return lines


def gate_lines(result: Gate, style: Style) -> Lines:
    lines = _summary(
        style, Text((result.verdict, 'good' if result.passed else 'bad'), f': {result.detail()}')
    )
    for finding in result.findings:
        role = 'error' if finding.rule == 'breaking' else 'warn'
        lines += [
            blank(),
            *wrap(style, Text(finding.message), first=Text((finding.rule, role), ': '), hanging=2),
        ]
        facts: list[tuple[str, Cell]] = [('file', finding.path), ('fix', finding.fix)]
        lines += pairs(style, facts, width=4)
    if result.base_unread:
        said = f'Every conflicting definition is counted: {result.base_unread}.'
        lines += [blank(), *paragraph(style, said, indent=0, role='dim')]
    if result.laws_from:
        lines += [blank(), *paragraph(style, f'Data laws: {result.laws_from}.', indent=0, role='dim')]
    return lines


def verification_lines(result: Verification, style: Style) -> Lines:
    facts = [f'seed {result.seed}', ', '.join(result.strategies), f'up to {result.max_rows} rows per input']
    lines = [header('Verified against', result.warehouse, *facts)]
    for line in result.summary().splitlines():
        lines += _summary(style, line)
    rows: list[list[Cell]] = []
    for m in result.models:
        if m.skipped:
            rows.append([m.label, Text((f'skipped: {m.skipped}', 'warn'))])
            continue
        confirmed = len(m.confirmed)
        rows.append(
            [
                m.label,
                str(m.claimed),
                Text((str(confirmed), 'ok' if confirmed == m.claimed else '')),
                _count(len(m.not_exercised), 'warn'),
                _count(len(m.through_references), ''),
                _count(len(m.unexplained), 'error'),
            ]
        )
    headings = ['model', 'claimed', 'confirmed', 'not exercised', 'via joins/filters', 'unexplained']
    lines += [blank(), *table(style, rows, right=[1, 2, 3, 4, 5], headers=headings, cap=None)]
    details: list[list[Cell]] = []
    for m in result.checked:
        for kind, entries in (('unexplained', m.unexplained), ('not exercised', m.not_exercised)):
            for output, source in entries:
                arrow = '<-' if not style.unicode else '←'
                details.append(
                    [
                        f'{m.label}.{output}',
                        Text((arrow, 'dim')),
                        source,
                        Text((kind, 'error' if kind == 'unexplained' else 'warn')),
                    ]
                )
    if details:
        lines += [blank(), *table(style, details[:40])]
        if len(details) > 40:
            lines.append(Text((f'  and {len(details) - 40} more in VERIFY.md', 'dim')))
    every: list[KeyCheck | LinkCheck] = [*result.keys, *result.links]
    checks = [c for c in every if c.state != 'confirmed']
    if checks:
        roles = {'failed': 'error', 'skipped': 'warn'}
        lines += [blank(), *table(style, [[Text((c.state, roles[c.state])), c.detail] for c in checks[:40]])]
        if len(checks) > 40:
            lines.append(Text((f'  and {len(checks) - 40} more in VERIFY.md', 'dim')))
    return lines


def mutation_lines(result: MutationTesting, style: Style) -> Lines:
    from konstruct.analysis.mutation import suggestion_name, where

    facts = [
        f'seed {result.seed}',
        f'up to {result.max_mutants} mutants per model',
        f'up to {result.max_rows} rows per input',
    ]
    lines = [header('Mutation testing against', result.warehouse, *facts)]
    for line in result.summary().splitlines():
        lines += _summary(style, line)
    rows: list[list[Cell]] = []
    for m in result.models:
        if m.skipped:
            rows.append([m.label, Text((f'skipped: {m.skipped}', 'warn'))])
            continue
        score = '-' if m.score is None else f'{100 * m.score:.0f}%'
        rows.append(
            [
                m.label,
                str(len(m.mutants)),
                _count(m.count('killed'), 'ok'),
                _count(m.count('survived'), 'warn'),
                _count(m.count('equivalent'), ''),
                _count(m.count('indistinguishable'), ''),
                _count(m.count('invalid'), 'error'),
                score,
            ]
        )
    headings = [
        'model',
        'mutants',
        'killed',
        'survived',
        'equivalent',
        'indistinguishable',
        'invalid',
        'score',
    ]
    if rows:
        lines += [blank(), *table(style, rows, right=[1, 2, 3, 4, 5, 6, 7], headers=headings, cap=None)]
    survivors = sorted(((m, s) for m in result.checked for s in m.survivors), key=lambda pair: -pair[1].reach)
    if survivors:
        lines += [blank(), section('Survivors, by downstream reach', len(survivors))]
        for model, survivor in survivors[:20]:
            changes = ', '.join(survivor.changed)
            lines += wrap(
                style,
                Text(f'{where(survivor.mutant)}; changes {changes}'),
                first=Text(f'  {model.label}: '),
                hanging=4,
            )
            if survivor.suggestions:
                best = survivor.suggestions[0]
                lines += _note(style, f'would be killed by {suggestion_name(best)}: {best.reason}', indent=4)
        if len(survivors) > 20:
            lines.append(Text((f'  and {len(survivors) - 20} more in MUTATION.md', 'dim')))
    unused = [(m, t) for m in result.checked for t in m.tests if t.state != 'used']
    if unused:
        lines += [blank(), section('Tests not used', len(unused))]
        for model, test in unused[:20]:
            reason = f': {test.reason}' if test.reason else ''
            lines += wrap(
                style,
                Text((f'({test.state}{reason})', 'dim')),
                first=Text(f'  {model.label}: {test.name} '),
                hanging=4,
            )
        if len(unused) > 20:
            lines.append(Text((f'  and {len(unused) - 20} more in MUTATION.md', 'dim')))
    return lines


def why_lines(result: Why, style: Style) -> Lines:
    from konstruct.analysis.why import key_text, show_value

    head = Text((f'{result.label} where {key_text(result.where)}', 'subject'), ': ')
    head.append((show_value(result.value), 'accent') if result.matches else ('no such row', 'warn'))
    lines = [head]
    if result.expression:
        lines += formula(style, result.expression)
    if result.composed and result.composed != result.expression:
        lines += formula(style, result.composed)
        lines[-1].append(('  (in terms of sources)', 'dim'))
    lines.append(blank())
    for line in result.explanation():
        lines += _summary(style, line)
    if result.contributions:
        heading = '/'.join(a.function for a in result.aggregates) or 'value'
        rows: list[list[Cell]] = [
            [
                ('* ' if c.chosen else '') + ', '.join(show_value(v) for v in c.values),
                '; '.join(r.text() for r in c.rows),
            ]
            for c in result.contributions
        ]
        lines += [blank(), section('Contributing rows', result.contributors)]
        lines += table(style, rows, right=[0], headers=[heading, 'rows'], cap=None)
        if result.contributors > len(result.contributions):
            shown = (
                f'  showing {len(result.contributions)} of {result.contributors}; raise the limit to see more'
            )
            lines.append(Text((shown, 'dim')))
    if result.excluded:
        left: list[list[Cell]] = [[e.row.text(), Text((e.reason, 'warn'))] for e in result.excluded]
        lines += [blank(), section('Left out', result.exclusions), *table(style, left, cap=None)]
        if result.exclusions > len(result.excluded):
            shown = f'  showing {len(result.excluded)} of {result.exclusions}; raise the limit to see more'
            lines.append(Text((shown, 'dim')))
    lines += [blank(), Text((f'Run read-only against {result.warehouse} in {result.seconds:.2f}s.', 'dim'))]
    return lines


def _amount(value: float) -> str:
    """A number as the waterfall shows it: grouped digits, two decimals unless a whole number."""
    if value == int(value) and abs(value) < 1e15:
        return f'{int(value):,}'
    return f'{value:,.2f}'


def _rate(value: float | None) -> str:
    return '-' if value is None else _amount(round(value, 4))


def _percent(value: float | None) -> str:
    return '-' if value is None else f'{value * 100:.1f}%'


def _signed(value: float) -> str:
    return ('+' if value > 0 else '-' if value < 0 else ' ') + _amount(abs(value))


def _waterfall(result: WhyMoved, width: int = 28) -> list[list[Cell]]:
    """The rows of the waterfall from the first period to the second: each bar starts where the one
    before ended, so the steps add up to the second period's bar."""
    steps = [(c.label(), c.contribution) for c in result.contributors]
    # What is left is shown as it moved: a residual that nets to little can be a rise and a fall.
    if result.residual_up and result.residual_down:
        steps += [('other segments up', result.residual_up), ('other segments down', result.residual_down)]
    else:
        steps.append(('other segments', result.residual))
    running = result.value_a
    stops = [0.0, result.value_a, result.value_b]
    levels = []
    for _, amount in steps:
        levels.append((running, running + amount))
        running += amount
        stops.append(running)
    low, high = min(stops), max(stops)
    span = (high - low) or 1.0

    def column(value: float) -> int:
        return min(width, max(0, round((value - low) / span * width)))

    def draw(start: float, end: float, mark: str) -> str:
        a, b = sorted((column(start), column(end)))
        b = max(b, a + 1) if start != end else b
        return ' ' * a + mark * (b - a) + ' ' * (width - b)

    rows: list[list[Cell]] = [[str(result.period_a), _amount(result.value_a), draw(0.0, result.value_a, '#')]]
    for (label, amount), (start, end) in zip(steps, levels, strict=True):
        if label.startswith('other segments') and abs(amount) < 1e-9 * max(1.0, abs(result.change)):
            continue
        rows.append([label, _signed(amount), draw(start, end, '+' if amount > 0 else '-')])
    rows.append([str(result.period_b), _amount(result.value_b), draw(0.0, result.value_b, '#')])
    return rows


def whymoved_lines(result: WhyMoved, style: Style) -> Lines:
    from konstruct.analysis.whymoved import CHANGED_READS

    relative = result.relative
    verb = 'rose' if result.change > 0 else 'fell' if result.change < 0 else 'did not move'
    head = Text((result.label, 'subject'), ' ')
    if result.change:
        head.append((f'{verb} {abs(relative) * 100:.1f}%' if relative is not None else verb, 'accent'))
        head.append(f' ({_amount(result.value_a)} to {_amount(result.value_b)}, {_signed(result.change)})')
    else:
        head.append((verb, 'accent'))
    lines = [head]
    if result.base:
        lines.append(
            Text((f'  the definition at {result.base} against the definition now, on the same data', 'dim'))
        )
    else:
        lines.append(Text((f'  {result.period_a} to {result.period_b}, on {result.time}', 'dim')))
    if result.expression:
        lines += formula(style, result.expression)
    if result.composed and result.composed != result.expression:
        lines += formula(style, result.composed)
        lines[-1].append(('  (in terms of sources)', 'dim'))
    # What changed between two definitions is the cause, so it comes before the segments it splits.
    changed = [n for n in result.notes if n.startswith(CHANGED_READS)]
    for note in changed:
        lines += [blank(), *_summary(style, Text((note, 'warn')))]
    lines += [blank(), section('Waterfall')]
    lines += table(style, _waterfall(result), right=[1], cap=None)
    lines += [blank(), *_summary(style, f'Method: {result.method_text}.')]
    if result.rate_effect is not None and result.mix_effect is not None:
        lines += _summary(
            style,
            f'Within segments (rate) {_signed(result.rate_effect)}; between segments (mix) {_signed(result.mix_effect)}.',
        )
    if len(result.factors) > 1:
        rows: list[list[Cell]] = [
            [f.sql, _amount(f.value_a), _amount(f.value_b), _signed(f.effect)] for f in result.factors
        ]
        lines += [
            blank(),
            section('Factors'),
            *table(style, rows, right=[1, 2, 3], headers=['sum', 'from', 'to', 'effect'], cap=None),
        ]
    share = result.explained_share
    lines += [blank(), section('Top contributors', len(result.contributors))]
    for number, contributor in enumerate(result.contributors, start=1):
        percent = (
            f', {contributor.percent:+.1f}% of the first value' if contributor.percent is not None else ''
        )
        title = Text(f'  {number}. ', (contributor.label(), 'strong'))
        title.append((f'  {_signed(contributor.contribution)}{percent}', 'accent'))
        lines.append(title)
        rows_moved = f'{contributor.rows_a} to {contributor.rows_b} rows'
        if contributor.rate_a is not None or contributor.weight_a is not None:
            parts = []
            if contributor.rate_a is not None or contributor.rate_b is not None:
                parts.append(f'rate {_rate(contributor.rate_a)} to {_rate(contributor.rate_b)}')
            parts.append(f'weight {_percent(contributor.weight_a)} to {_percent(contributor.weight_b)}')
            change = '; '.join([*parts, rows_moved])
        else:
            change = f'{_amount(contributor.value_a)} to {_amount(contributor.value_b)}; {rows_moved}'
        entries: list[tuple[str, Cell]] = [('moved', change)]
        many = len(contributor.paths) > 1
        for path, column in zip(contributor.paths, contributor.where, strict=False):
            entries.append((f'path {column[0]}' if many else 'path', ' > '.join(path)))
        entries += [
            ('filters', '; '.join(contributor.filters)),
            ('data', Text(('; '.join(contributor.facts), 'warn')) if contributor.facts else ''),
        ]
        lines += pairs(style, entries, indent=6, width=7)
    if share is not None:
        moved = abs(result.residual_up) + abs(result.residual_down)
        if moved <= 1e-9 * max(1.0, result.gross):
            left = 'nothing is left over'
        elif result.residual_up and result.residual_down:
            left = (
                f'the rest moved {_signed(result.residual_up)} and {_signed(result.residual_down)} '
                f'(net {_signed(result.residual)})'
            )
        else:
            left = f'the rest is spread over the other segments ({_signed(result.residual)})'
        lines += [
            blank(),
            *_summary(
                style,
                f'These carry {share * 100:.1f}% of the movement of the cells (their absolute changes '
                f'added up, {_amount(result.gross)}); {left}. Searched '
                f'{_plural(result.cells, "cell")} over {_plural(len(result.dimensions), "source column")}.',
            ),
        ]
    for fact in result.facts:
        lines += _note(style, fact)
    for note in result.notes:
        if note not in changed:
            lines += _note(style, note)
    lines += [blank(), Text((f'Run read-only against {result.warehouse} in {result.seconds:.2f}s.', 'dim'))]
    return lines


# Receipts

_RECEIPT_ROLES = {
    'holds': 'good',
    'stale': 'bad',
    'unchecked': 'warn',
    'tampered': 'bad',
    'unreadable': 'warn',
}


def receipt_lines(result: Receipt, style: Style) -> Lines:
    from konstruct.analysis.receipts import term_summary, verification

    build = result.build
    facts = [f'issued {result.issued}', f'commit {build.commit[:7]}' if build.commit else 'outside git']
    lines = [header('Receipt', result.id, *facts, f'graph {build.graph[:19]}')]
    lines += pairs(style, [('question', result.question or ''), ('answer', result.answer or '')], indent=2)
    lines += [blank(), *_summary(style, result.citation)]
    for pin in result.pins:
        lines += [blank(), Text((pin.column, 'strong'))]
        if pin.formula:
            lines += formula(style, pin.formula)
        facts_: list[tuple[str, Cell]] = [('rows', _condition(c)) for c in pin.conditions]
        facts_ += [
            ('sources', ', '.join(pin.sources)),
            ('type', pin.type or ''),
            ('verified', verification(pin)),
        ]
        if not pin.complete:
            facts_.append(
                ('formula', Text(('incomplete: a column on the way has no recorded expression', 'warn')))
            )
        facts_ += [('term', term_summary(t)) for t in pin.terms]
        lines += pairs(style, facts_, width=7)
    for term in result.terms:
        lines += [blank(), Text(('term ', 'dim'), (term_summary(term), 'strong'))]
        lines += _note(style, term.definition)
    notes = []
    if build.changed_inputs:
        notes.append(
            f'The graph was older than {_plural(len(build.changed_inputs), "changed input")} when it was '
            f'issued: {", ".join(build.changed_inputs[:5])}.'
        )
    if build.uncommitted:
        notes.append('Tracked files had uncommitted changes when it was issued.')
    if notes:
        lines.append(blank())
        for note in notes:
            lines += _summary(style, Text((note, 'warn')))
    return lines


def receipt_check_lines(result: ReceiptCheck, style: Style) -> Lines:
    lines = _summary(style, Text((result.summary(), 'good' if result.passed else 'bad')))
    for receipt in result.receipts:
        lead = Text((receipt.id, 'strong'), '  ', (receipt.status, _RECEIPT_ROLES[receipt.status]))
        if receipt.problem:
            lines += [blank(), *wrap(style, Text((receipt.problem, 'dim')), first=lead + '  ', hanging=4)]
            where = f'{receipt.file}, line {receipt.line}' if receipt.line else receipt.file
            lines.append(Text('    ', (where, 'dim')))
            continue
        about = [f'issued {receipt.issued}', 'graph rebuilt since' if receipt.rebuilt else 'same graph']
        lines += [blank(), lead + Text((f'  ({", ".join(about)})', 'dim'))]
        rows: list[tuple[str, Cell]] = [
            ('question', receipt.question or ''),
            ('rests on', ', '.join(receipt.refs)),
        ]
        lines += pairs(style, rows, indent=4)
        for change in receipt.changes:
            lines += [Text('    ', (change.label, 'accent'), (f'  {", ".join(change.reasons)}', 'warn'))]
            if change.removed:
                lines += paragraph(style, Text(('removed  ', 'dim'), change.removed), indent=6)
            for word, value in (('was', change.formula_before), ('now', change.formula_after)):
                if value and ('formula' in change.reasons or word == 'was'):
                    lines += formula(style, value, indent=6, lead=f'{word}  ')
            facts: list[tuple[str, Cell]] = [('condition +', _condition(c)) for c in change.conditions_added]
            facts += [('condition -', _condition(c)) for c in change.conditions_removed]
            facts += [('source +', c) for c in change.sources_added]
            facts += [('source -', c) for c in change.sources_removed]
            facts += [
                ('file', f'{f} changed, and its columns have no formula to compare') for f in change.files
            ]
            if change.type_before:
                facts.append(('type', f'{change.type_before} -> {change.type_after}'))
            facts += [('definition', t) for t in change.terms]
            facts += [('changed by', str(a)) for a in change.changed_by]
            lines += pairs(style, facts, indent=6, width=11)
        lines += pairs(style, [('definition', t) for t in receipt.terms], indent=4, width=11)
        for note in receipt.notes:
            lines += paragraph(style, Text(('note: ', 'dim'), note), indent=4, hanging=6)
    return lines


_LAW_ROLES = {'holds': 'ok', 'broken': 'error', 'unchecked': 'warn', 'proposed': 'dim'}


def _quantity(value: float | None) -> str:
    if value is None:
        return 'not measured'
    return f'{value:,.0f}' if abs(value) >= 1000 or value == int(value) else f'{value:,.2f}'


def _measured(value: float | None) -> str:
    """A measured value of a simulation, where None is a metric that had no value (an average of no rows)."""
    return 'no value' if value is None else _quantity(value)


def twin_lines(result: Twin, style: Style) -> Lines:
    """The twin: where it is, each target against what the project's own SQL made of it, the
    checks, and what was built."""
    lines = [header('Twin', result.path, result.format, f'seed {result.seed}')]
    lines += _summary(
        style,
        f'{_plural(result.total_rows, "row")} in {_plural(len(result.rows), "table")}, '
        + (
            'shaped by aggregates of a warehouse, see Privacy.'
            if result.privacy
            else 'no row copied from any source.'
        ),
    )
    if result.targets:
        lines += [blank(), section('Targets', len(result.targets))]
        rows: list[list[Cell]] = []
        for item in result.targets:
            error = item.error
            shown = '' if error is None else f'{error:+.2%}'
            rows.append(
                [
                    item.label,
                    _quantity(item.requested),
                    _quantity(item.achieved),
                    shown,
                    Text(('met', 'ok') if item.met else ('missed', 'error')),
                ]
            )
        lines += table(style, rows, right=(1, 2, 3), headers=['target', 'requested', 'achieved', 'error', ''])
    lines += [blank(), section('Tables', len(result.rows))]
    lines += table(style, [[name, f'{count:,}'] for name, count in result.rows.items()], right=(1,))
    held = sum(1 for c in result.checks if c.holds)
    unchecked = len(result.unchecked)
    origins = {o: sum(1 for c in result.checks if c.origin == o) for o in ('generator', 'test', 'law')}
    lines += [blank(), section('Checks', len(result.checks))]
    lines += _summary(
        style,
        Text(
            (
                f'{held} held, {len(result.failed)} broken, {unchecked} not checked',
                'bad' if result.failed else 'good' if not unchecked else 'dim',
            ),
            (
                f' ({origins["generator"]} on the drawn tables, {origins["test"]} dbt tests, '
                f'{origins["law"]} data laws)',
                'dim',
            ),
        ),
    )
    for broken in result.failed[:20]:
        lines.append(
            Text('  ', ('broken', 'error'), ' ', (broken.where, 'subject'), ' ', (broken.detail, 'dim'))
        )
    for noted in [c for c in result.checks if c.note][:10]:
        lines.append(
            Text('  ', ('note', 'dim'), ' ', (noted.where, 'subject'), ' ', (noted.note or '', 'dim'))
        )
    if result.models:
        lines += [blank(), section('Models built over the twin', len(result.models))]
        lines += table(
            style, [[name, f'{count:,}'] for name, count in sorted(result.models.items())], right=(1,)
        )
        if result.built:
            lines.append(Text(('  in ', 'dim'), (result.built, 'dim')))
    cal = result.calibration
    if cal:
        lines += [blank(), section('Calibration')]
        lines += pairs(
            style,
            [
                ('solved', f'{cal["evaluations"]} measurements of the models, {cal["iterations"]} steps'),
                ('moved', ', '.join(cal.get('parameters', [])[:6])),
                ('converged', 'yes' if cal.get('converged') else 'no'),
            ],
        )
    if result.privacy:
        lines += [blank(), section('Privacy')]
        lines += pairs(style, [(k, str(v)) for k, v in result.privacy.items() if v not in (None, '', [])])
    for note in result.notes:
        lines.append(Text(('note:', 'dim'), ' ', note))
    taken = result.seconds.get('total')
    if taken is not None:
        lines.append(Text((f'{taken:.1f}s', 'dim')))
    return lines


def _relative(value: float | None) -> str:
    return '' if value is None else f'{value:+.2%}'


def _span(low: float | None, high: float | None, shown: Callable[[float], str]) -> str:
    return '' if low is None or high is None else f'{shown(low)} to {shown(high)}'


def simulate_lines(result: Simulation, style: Style) -> Lines:
    """A simulation: what was changed, each metric that moved with the path the change took,
    the effects that came through filters and rows, and what did not move and why."""
    lines = [header('Simulation', result.intervention, f'{_plural(result.runs, "run")}')]
    moved = result.moved
    lines += _summary(
        style,
        f'{_plural(len(result.metrics), "metric")} measured on {_plural(result.runs, "independent twin")}: '
        f'{len(moved)} moved, {len(result.unmoved)} did not'
        + (f', {len(result.second_order)} of them through filters or rows.' if result.second_order else '.'),
    )
    lines += [blank(), section('Changes made', len(result.steps))]
    for step in result.steps:
        where = f'{step["table"]}.{step["column"]}' if step.get('column') else step['table']
        if step.get('column'):
            done = (
                f'{step["matched"]:,} rows match, {step.get("selected", step["changed"]):,} chosen, '
                f'{step["changed"]:,} changed'
            )
        else:
            done = f'{step["changed"]:,} of {step["matched"]:,} rows matched'
        lines.append(Text(('  ', ''), (step['statement'], 'subject')))
        lines.append(Text(('    ', ''), (f'{where}: {done}', 'dim')))
        for dropped in step.get('dropped', []):
            lines.append(
                Text(('    ', ''), (f'{dropped["table"]}: {dropped["rows"]:,} rows taken out', 'dim'))
            )
        if step.get('note'):
            lines.append(Text(('    ', ''), (step['note'], 'dim')))
    if moved:
        lines += [blank(), section('Moved', len(moved))]
        rows: list[list[Cell]] = []
        for m in moved:
            rows.append(
                [
                    m.label,
                    _measured(m.baseline),
                    _measured(m.simulated),
                    _measured(m.change),
                    _relative(m.relative),
                    _span(m.relative_low, m.relative_high, lambda v: f'{v:+.2%}'),
                    m.via,
                ]
            )
        lines += table(
            style,
            rows,
            right=(1, 2, 3, 4),
            headers=['metric', 'baseline', 'simulated', 'change', '', '95% interval', 'through'],
        )
        for m in moved[:5]:
            lines.append(Text((m.label, 'subject')))
            for hop in m.path:
                lines.append(Text(('  ', ''), (hop, 'dim')))
    if result.second_order:
        lines += [blank(), section('Second-order effects', len(result.second_order))]
        lines += _note(
            style,
            'Metrics that moved because a filter, join or group reads the changed data, or because rows were taken out or added, ranked by size.',
        )
        lines += table(
            style,
            [
                [
                    m.label,
                    _relative(m.relative) or _measured(m.change),
                    m.via,
                    m.path[-2] if len(m.path) > 1 else '',
                ]
                for m in result.second_order
            ],
            right=(1,),
            headers=['metric', 'change', 'through', 'by'],
        )
    if result.unmoved:
        lines += [blank(), section('Did not move', len(result.unmoved))]
        shown = result.unmoved[:25]
        lines += table(style, [[m.label, m.reason or ''] for m in shown], headers=['metric', 'why'])
        if len(result.unmoved) > len(shown):
            lines.append(Text((f'and {len(result.unmoved) - len(shown)} more', 'dim')))
    if result.findings:
        lines += [blank(), section('Lineage findings', len(result.findings))]
        for finding in result.findings:
            lines.append(Text(('  ', ''), (finding.label, 'subject'), ' ', (finding.message, 'dim')))
    for note in result.notes:
        lines.append(Text(('note:', 'dim'), ' ', note))
    taken = result.seconds.get('total')
    if taken is not None:
        lines.append(Text((f'{taken:.1f}s', 'dim'), ('  written to ', 'dim'), (result.out, 'dim')))
    return lines


def heal_lines(result: Heal, style: Style) -> Lines:
    """A heal: what was rewritten and proved, what could not be and why, and where the patch is."""
    lines = [header('Heal', result.change, _plural(result.runs, 'twin'))]
    healed, unhealed, refused = result.healed, result.unhealed, result.refused
    lines += _summary(
        style,
        f'{_plural(len(healed), "relation")} rewritten and proved identical'
        + (f', {len(unhealed)} not healed' if unhealed else '')
        + (f', {_plural(len(refused), "statement")} refused' if refused else '')
        + f'; {result.identical} of {_plural(result.checked, "relation")} compared came out the same on every twin.',
    )
    if refused:
        lines += [blank(), section('Refused', len(refused))]
        lines += table(
            style,
            [[str(s.get('subject', '')), str(s['refused'])] for s in refused],
            headers=['statement', 'why not'],
        )
    if healed:
        lines += [blank(), section('Healed', len(healed))]
        lines += table(
            style,
            [[r.relation, r.path or '', str(r.edits)] for r in healed],
            right=(2,),
            headers=['relation', 'file', 'edits'],
        )
    if unhealed:
        lines += [blank(), section('Not healed', len(unhealed))]
        lines += table(
            style,
            [[r.relation, r.status, r.reason or ''] for r in unhealed],
            headers=['relation', 'why not', 'detail'],
        )
        lines += _note(
            style, 'Nothing is patched for these: a rewrite is written only when the proof clears it.'
        )
    if result.patch:
        lines += [blank(), Text(('  patch  ', 'dim'), (f'{result.out}/{result.patch}', 'subject'))]
    else:
        lines += [blank(), Text(('  no patch: nothing was proved', 'dim'))]
    if result.assumptions:
        lines += [blank(), section('Proved under', len(result.assumptions))]
        for assumption in result.assumptions[:10]:
            lines.append(Text(('  ', 'dim'), str(assumption['text'])))
    for note in result.notes[:10]:
        lines.append(Text(('note:', 'dim'), ' ', note))
    taken = result.seconds.get('total')
    if taken is not None:
        lines.append(Text((f'{taken:.1f}s', 'dim'), ('  written to ', 'dim'), (result.out, 'dim')))
    return lines


def laws_lines(result: Laws, style: Style) -> Lines:
    if result.warehouse is None:
        lines = [header('Data laws', 'proposed from the SQL', 'not checked')]
    else:
        lines = [header('Data laws checked against', result.warehouse, f'tolerance {result.tolerance:g}')]
    lines += _summary(style, result.summary())
    if result.laws:
        lines.append(blank())
    for law in result.laws:
        body = Text(law.statement)
        if law.detail:
            body.append((f'  ({law.detail})', 'dim'))
        lead = Text('  ', (law.status.ljust(9), _LAW_ROLES.get(law.status, '')), ' ')
        lines += wrap(style, body, first=lead, hanging=12)
        lines += [Text(' ' * 12, (failure.text(), 'dim')) for failure in law.failures[:3]]
        if law.kind == 'additivity' and law.evidence and law.status == 'broken':
            lines += paragraph(style, law.evidence, indent=12, role='dim')
    blocked = [b for b in result.blocked if b.measure and b.column]
    if blocked:
        lines += [blank(), section('Measures with no law', len(blocked))]
        rows: list[list[Cell]] = [
            [f'{b.model.rsplit(".", 1)[-1]}.{b.column}', Text((b.reason, 'dim'))] for b in blocked[:20]
        ]
        lines += table(style, rows)
        if len(blocked) > 20:
            lines.append(Text((f'  and {len(blocked) - 20} more; the JSON lists them all', 'dim')))
    return lines


def contract_check_lines(result: ContractCheck, style: Style) -> Lines:
    counts = f'{_plural(result.claims, "claim")} in {_plural(result.contracts, "contract")}'
    if not result.findings:
        lines = _summary(style, Text((f'No findings: {counts} tested against the graph.', 'good')))
    else:
        found = _plural(len(result.findings), 'finding')
        lines = _summary(style, Text((f'{found} in {counts}.', 'bad' if result.contradicted else 'warn')))
    for finding in result.findings:
        role = 'error' if finding.severity == 'contradicted' else 'warn'
        lines.append(
            Text(
                '  ',
                (finding.kind, role),
                ' ',
                (finding.where, 'subject'),
                ' ',
                (f'({finding.severity})', 'dim'),
            )
        )
        lines += paragraph(style, Text(finding.message), indent=4)
    if result.not_run:
        lines += [blank(), section('Quality rules, not run', len(result.not_run))]
        lines += [Text('  ', item) for item in result.not_run]
        lines += _summary(
            style, Text(('Konstruct runs no quality rule: they are text for the tools that do.', 'dim'))
        )
    for note in result.notes:
        lines.append(Text(('note:', 'dim'), ' ', note))
    return lines


def lock_lines(result: LockResult, style: Style) -> Lines:
    lines = _summary(style, result.summary())
    lines += [Text('  ', ('+', 'ok'), f' {c}') for c in result.added]
    lines += [Text('  ', ('~', 'warn'), f' {c}', (' (change accepted)', 'dim')) for c in result.updated]
    lines += [Text('  ', ('-', 'error'), f' {c}') for c in result.removed]
    lines += [
        Text('  ', ('!', 'warn'), f' {c} is read, but no longer built where it was') for c in result.missing
    ]
    if result.stale:
        lines += _summary(style, _commands(result.stale_advice(), 'warn'))
    return lines


def lock_check_lines(result: LockCheck, style: Style) -> Lines:
    lines = _summary(style, Text((result.summary(), 'good' if result.passed else 'bad')))
    lines += [Text(line) for line in result.relock_lines()]
    for change in result.changes:
        head, *rest = change.lines()
        lines += [blank(), Text((head, 'subject')), *(Text(line) for line in rest)]
    if result.notes:
        lines.append(blank())
        for note in result.notes:
            lines += paragraph(style, Text(('note:', 'dim'), ' ', _commands(note)), indent=0, hanging=6)
    if len(result.changes) > 1:
        lines += [blank(), Text('Accept every change: ', ('konstruct lock --update', 'accent'))]
    return lines


def sensitivity_lines(result: Sensitivity, style: Style) -> Lines:
    lines = [header('Sensitive data', result.subject or 'in the graph')]
    lines += _summary(style, result.summary())
    arrow = style.glyph('arrow')
    if result.columns:
        lines += [blank(), section('Columns', len(result.columns))]
        rows: list[list[Cell]] = []
        for column in result.columns:
            if column.marks:
                origin = Text(('marked by ', 'dim'), '; '.join(m.by for m in column.marks))
            else:
                origin = Text((f'{column.transform} from ', 'dim'), ', '.join(column.sources[:3]))
            if column.held:
                held = Text(('held: ', 'dim'), column.held)
            elif column.built:
                held = Text(('not marked to hold it', 'warn'))
            else:
                held = Text()
            rows.append([column.label, Text((', '.join(column.sensitivity), 'accent')), origin, held])
        lines += table(style, rows, flex=2)
        if result.subject and len(result.columns) == 1 and len(result.columns[0].path) > 1:
            path = Text(('path ', 'dim'), f' {arrow} '.join(result.columns[0].path))
            lines += paragraph(style, path, indent=2, hanging=4)
    if result.exposures:
        lines += [blank(), section('Exposures', len(result.exposures))]
        exposure_rows: list[list[Cell]] = [
            [
                e.exposure,
                Text((', '.join(e.sensitivity), 'accent')),
                Text(('reads ', 'dim'), ', '.join(e.columns[:4]) + (' ...' if len(e.columns) > 4 else '')),
                Text(('held: ', 'dim'), e.held) if e.held else Text(('not marked to hold it', 'warn')),
            ]
            for e in result.exposures
        ]
        lines += table(style, exposure_rows, flex=2)
    if result.sanitised:
        lines += [blank(), section('Stopped by a sanitiser', len(result.sanitised))]
        lines += table(
            style,
            [[s.column, Text((f'{arrow} ', 'dim'), s.source), Text((s.by, 'ok'))] for s in result.sanitised],
            flex=1,
        )
    if result.unmasked:
        lines += [blank(), section('Unmasked copies of masked columns', len(result.unmasked))]
        lines += table(
            style,
            [
                [u.column, Text((f'{arrow} ', 'dim'), u.source), Text((f'masked by {u.policy}', 'warn'))]
                for u in result.unmasked
            ],
            flex=1,
        )
    if result.references:
        lines += [blank(), section('Only joining, filtering or grouping', len(result.references))]
        lines += table(
            style, [[r.column, Text(('shapes the rows of ', 'dim'), r.relation)] for r in result.references]
        )
    if result.uncertain:
        lines += [blank(), section('Lineage not known', len(result.uncertain))]
        lines += table(
            style,
            [
                [
                    u.relation,
                    Text(('may hold ', 'dim'), ', '.join(u.sensitivity), (' data from ', 'dim'), u.source),
                ]
                for u in result.uncertain
            ],
        )
    return lines


def erasure_lines(result: ErasureMap, style: Style) -> Lines:
    lines = [header('Erasure map for', result.key, result.entity)]
    lines += _summary(style, result.summary())
    roles = {'delete': 'warn', 'full refresh': 'accent', 'rebuild': '', 'none': 'dim'}
    if result.holdings:
        rows: list[list[Cell]] = []
        for holding in result.holdings:
            keys = '; '.join(f'{k.column.rsplit(".", 1)[-1]} ({k.how})' for k in holding.keys[:3]) + (
                ' ...' if len(holding.keys) > 3 else ''
            )
            rows.append(
                [
                    holding.relation,
                    Text((holding.action, roles.get(holding.action, ''))),
                    keys,
                    Text((', '.join(holding.personal), 'accent')) if holding.personal else None,
                ]
            )
        lines += [
            blank(),
            *table(style, rows, headers=['relation', 'action', 'key', 'personal data'], flex=2),
        ]
    if result.exposures:
        lines += [
            blank(),
            *paragraph(style, Text(('Shown in: ', 'dim'), ', '.join(result.exposures)), indent=0),
        ]
    return lines


def _count(value: int, role: str) -> Text:
    return Text((str(value), role if value else 'dim'))


def history_lines(result: History, style: Style) -> Lines:
    from konstruct.analysis.history import Commit

    summary = result.findings()
    lines = [
        header('History of', result.label, result.path),
        *_summary(style, summary[:1].upper() + summary[1:] + '.'),
    ]
    events: dict[tuple[int, str], tuple[Commit, Lines]] = {}
    for change in result.formulas:
        body: Lines = []
        if change.before is None:
            body += formula(style, change.after or '', indent=4, lead='added  ')
        elif change.after is None:
            body += formula(style, change.before, indent=4, lead='removed  ')
        else:
            body += formula(style, change.before, indent=4, lead='was  ')
            body += formula(style, change.after, indent=4, lead='now  ')
        events.setdefault((change.commit.order, change.commit.sha), (change.commit, []))[1].extend(body)
    for term in result.terms:
        rows = [
            [
                Text(('term', 'dim')) if index == 0 else None,
                repr(term.term) if index == 0 else None,
                Text((key, 'dim')),
                Text(_shown(b), (f' {style.glyph("arrow")} ', 'dim'), _shown(a)),
            ]
            for index, (key, (b, a)) in enumerate(term.changes.items())
        ]
        events.setdefault((term.commit.order, term.commit.sha), (term.commit, []))[1].extend(
            table(style, rows, indent=4, flex=3)
        )
    for key in sorted(events):
        commit, body = events[key]
        lines += [blank(), style.fit(_commit(commit)), *body]
    if result.notes:
        lines.append(blank())
        for note in result.notes:
            lines += wrap(style, Text((note, 'dim')), first=Text('  ', ('note: ', 'dim')), hanging=8)
    return lines


def release_notes_lines(result: ReleaseNotes, style: Style) -> Lines:
    lines = [
        header(
            'Release notes', f'since {result.since}' if result.since else 'of the whole history', result.until
        ),
        *_summary(style, result.summary()[:1].upper() + result.summary()[1:] + '.'),
    ]
    for commit, changes in result.by_commit():
        lines += [blank(), style.fit(_commit(commit))]
        for change in changes:
            lines.append(Text('    ', (change.headline(), 'strong')))
            if change.kind == 'formula':
                if change.before is not None:
                    lines += formula(style, change.before, indent=6, lead='was  ')
                if change.after is not None:
                    lines += formula(style, change.after, indent=6, lead='now  ')
            for line in change.lines():
                lines += wrap(style, Text(line), first=Text('      - '), hanging=8)
    if result.warehouse:
        lines += [blank(), Text((f'Effects run read-only against {result.warehouse}.', 'dim'))]
    if result.notes:
        lines.append(blank())
        for note in result.notes:
            lines += wrap(style, Text((note, 'dim')), first=Text('  ', ('note: ', 'dim')), hanging=8)
    return lines


def timeline_lines(result: Timeline, style: Style) -> Lines:
    lines = [
        header('Timeline', f'since {result.since}' if result.since else 'of the history read', result.until),
        *_summary(style, result.summary()[:1].upper() + result.summary()[1:] + '.'),
    ]
    for entry in result.entries:
        lines += [blank(), style.fit(_commit(entry.commit))]
        if entry.compared_with is not None:
            lines.append(
                Text(
                    ('    compared with ', 'dim'),
                    (entry.compared_with.short, 'accent'),
                    (', the last commit before it that built', 'dim'),
                )
            )
        for change in entry.changes:
            lines.append(Text('    ', (change.headline(), 'strong')))
            for line in change.english:
                lines += wrap(style, Text(line), first=Text('      - '), hanging=8)
            if change.effect is not None:
                lines += wrap(style, Text(change.effect.summary()), first=Text('      - '), hanging=8)
    if result.warehouse:
        lines += [blank(), Text((f'Effects run read-only against {result.warehouse}.', 'dim'))]
    notes = result.notes + [f'the world could not be built at {c.short}' for c in result.unknown]
    if notes:
        lines.append(blank())
        for note in notes:
            lines += wrap(style, Text((note, 'dim')), first=Text('  ', ('note: ', 'dim')), hanging=8)
    return lines


def _commit(commit: Any) -> Text:
    if not commit.sha:
        return Text('  ', ('working tree', 'accent'), (' (uncommitted)', 'dim'))
    return Text(
        '  ',
        ((commit.authored or commit.date)[:10], 'dim'),
        '  ',
        (commit.short, 'accent'),
        '  ',
        commit.by,
        ('  ', ''),
        (commit.subject, 'strong'),
    )


def _shown(value: Any) -> str:
    return 'none' if value in (None, '') else str(value)


def conflicts_lines(result: Conflicts, style: Style) -> Lines:
    from konstruct.analysis.conflicts import _reach_text
    from konstruct.analysis.explain import split_condition

    lines = _summary(style, Text((result.overview(), 'ok' if not result.confident else '')))
    for conflict in result.shown():
        # Pairs come most likely first, so the ideas interleave: each pair is headed by its own.
        lines += [blank(), section(printable(conflict.title or conflict.idea))]
        pair = Text('  ', (conflict.a.label, 'strong'), ('  vs  ', 'dim'), (conflict.b.label, 'strong'))
        lines += wrap(style, pair, hanging=4)
        why = f'Compared because they {conflict.reason}; downstream weight {conflict.score}.'
        lines += paragraph(style, Text((why, 'dim')), indent=4)
        if conflict.kind == 'name':
            lines += paragraph(style, Text(('They read no source column in common.', 'warn')), indent=4)
        else:
            lines += paragraph(style, Text(f'{conflict.explanation()}.'), indent=4)
        for side, name in ((conflict.a, 'a'), (conflict.b, 'b')):
            formula_text = side.composed or side.expression
            lead = Text('    ', (name, 'accent'), '  ', side.label, (' = ', 'dim'))
            body = sql(formula_text) if formula_text else Text(('no recorded formula', 'warn'))
            lines += wrap(style, body, first=lead, hanging=7)
            lines.append(Text('       ', (f'in {side.path or "?"}; feeds {_reach_text(side.reach)}', 'dim')))
            if side.carried_into:
                lines.append(Text('       ', (f'carried into {", ".join(side.carried_into)}', 'dim')))
        for difference in conflict.differences:
            who = ''
            if difference.side:
                who = f' only in {conflict.a.label if difference.side == "a" else conflict.b.label}'
            lead = Text('    ', ('- ', 'dim'), (difference.kind, 'warn'), f'{who}: ')
            clause, _ = split_condition(difference.detail)
            # A clause of the SQL (``WHERE``) is worded as conditions are; other details are prose.
            body = _condition(difference.detail) if clause and clause.isupper() else Text(difference.detail)
            if difference.path:
                body.append((f'  ({difference.path})', 'dim'))
            lines += wrap(style, body, first=lead, hanging=6)
            if difference.witness is not None:
                # Values at which the two give different results, or the function they apply
                # differently.
                lines += paragraph(style, Text((str(difference.witness), 'dim')), indent=8)
    return lines


def conflict_data_lines(result: ConflictsOnData, style: Style) -> Lines:
    from konstruct.analysis.why import show_value

    lines = [Text(('Conflicting definitions on the data', 'title')), blank()]
    counts = result.counts()
    lines += _summary(style, Text((result.summary(), 'warn' if counts['disagree'] else 'ok')))
    current = None
    for pair in result.pairs:
        if pair.idea != current:
            current = pair.idea
            lines += [blank(), section(printable(pair.idea))]
        else:
            lines.append(blank())
        lines += wrap(style, Text('  ', (pair.a, 'strong'), ('  vs  ', 'dim'), (pair.b, 'strong')), hanging=4)
        role = 'dim' if pair.skipped else 'ok' if pair.agrees else 'warn'
        lines += paragraph(style, Text((printable(pair.summary()), role)), indent=4)
        for difference in pair.differences:
            lines += wrap(style, Text(('- ' + printable(difference), 'dim')), indent=4, hanging=6)
        if pair.examples and pair.key is not None:
            rows: list[list[Cell]] = [
                [
                    printable(show_value(e.key)),
                    printable(show_value(e.a)) if e.in_a else Text(('no row', 'dim')),
                    printable(show_value(e.b)) if e.in_b else Text(('no row', 'dim')),
                ]
                for e in pair.examples
            ]
            headers = [printable(pair.key), pair.a, pair.b]
            lines += table(style, rows, indent=4, right=[1, 2], headers=headers, cap=None)
        command_text = pair.next_command()
        if command_text:
            lines.append(Text('    ', ('next  ', 'dim'), (printable(command_text), 'accent')))
    if result.pairs:
        lines.append(blank())
        if result.sampled:
            lines += _note(
                style,
                f'A source has more than {result.max_rows} rows and only the first {result.max_rows} were '
                'read, so the results are for a sample; raise --rows to read more.',
                indent=0,
            )
        lines.append(Text((f'Run read-only against {result.warehouse} in {result.seconds:.2f}s.', 'dim')))
    return lines


_SEVERITY_ROLES = {'error': 'error', 'warning': 'warn', 'info': 'dim'}


def sql_check_lines(result: SqlCheck, style: Style) -> Lines:
    role = 'bad' if not result.passed else 'ok' if not result.findings else ''
    lines = _summary(style, Text((result.summary(), role)))
    for finding in result.findings:
        lead = Text(
            (pad(finding.severity, 7), _SEVERITY_ROLES.get(finding.severity, '')),
            '  ',
            (finding.rule, 'strong'),
            '  ',
        )
        # Most messages begin with the column they are about; the others are led by it.
        named = finding.column and not finding.message.startswith(finding.column)
        where = Text((f'{finding.column}: ', 'accent')) if named else Text()
        lines += [blank(), *wrap(style, Text(where, finding.message), first=lead, hanging=9)]
        facts: list[tuple[str, Cell]] = [('fix', finding.fix), ('term', finding.term or '')]
        facts += [('evidence', item) for item in finding.evidence]
        lines += pairs(style, facts, indent=9, width=8)
    if result.corrected:
        lines += [blank(), section('Corrected SQL')]
        lines += [Text('  ', sql(line), whole=True) for line in result.corrected.splitlines()]
    return lines


def history_check_lines(result: HistoryCheck, style: Style) -> Lines:
    from konstruct.analysis.checksql import shadow_text

    lines = _summary(style, Text((result.summary(), 'ok' if not result.shadow else '')))
    lines += [line for note in result.notes for line in _note(style, note, indent=0)]
    if result.shadow:
        lines += [blank(), section('Shadow metrics', len(result.shadow))]
    for metric in result.shadow:
        verb = 'computes' if metric.queries == 1 else 'compute'
        body = Text(
            f'{_plural(metric.queries, "query", "queries")} by {_plural(metric.users, "person", "people")} '
            f'{verb} ',
            (repr(metric.term), 'strong'),
        )
        if metric.status:
            body.append(' (').append(_status(metric.status)).append(')')
        body.append(f' {shadow_text(metric)}')
        lines += [blank(), *wrap(style, body, indent=2, hanging=4)]
        facts: list[tuple[str, Cell]] = [
            ('rule', metric.rule),
            ('fix', metric.fix),
            ('people', ', '.join(metric.people)),
            ('e.g.', sql(metric.example) if metric.example else ''),
        ]
        lines += pairs(style, facts, indent=4)
    if result.adoption:
        lines += [blank(), section('Read through their own columns', len(result.adoption))]
        rows: list[list[Cell]] = [
            [item.term, str(item.queries), str(item.runs), str(item.users)] for item in result.adoption
        ]
        lines += table(style, rows, right=[1, 2, 3], headers=['term', 'queries', 'runs', 'people'])
    return lines


# The ontology


def ontology_lines(result: Ontology, style: Style) -> Lines:
    counts = [
        _plural(len(result.entities), 'entity', 'entities'),
        _plural(len(result.measures), 'measure'),
        _plural(len(result.relationships), 'relationship'),
        _plural(len(result.violations), 'rule violation'),
    ]
    violations = len(result.violations)
    summary = f'{", ".join(counts)}.' if violations else f'{", ".join(counts[:3])} and no rule violations.'
    lines = _summary(style, Text(('Ontology:', 'title'), ' ', summary))
    if result.entities:
        lines += [blank(), section('Entities', len(result.entities))]
        rows: list[list[Cell]] = [
            [
                Text((e.name, 'strong')),
                Text(('key ', 'dim'), e.key),
                Text((', '.join(e.relations), 'dim')),
                _confidence(e.confidence, e.check),
                Text((f'term {e.term!r}', 'dim')) if e.term else None,
            ]
            for e in result.entities
        ]
        lines += table(style, rows, flex=2)
    if result.measures:
        lines += [blank(), section('Measures', len(result.measures))]
        for measure in result.measures:
            line = Text('  ', (measure.name, 'strong'), '  ', _status(measure.status), '  ')
            line.append(_confidence(measure.confidence))
            about = ', '.join(x for x in (measure.owner, measure.grain) if x)
            if about:
                line.append((f'  {about}', 'dim'))
            lines.append(line)
            if measure.expression:
                reads = ', '.join(c.column for c in measure.columns) or 'no column'
                body = Text(sql(measure.expression), (f'  reads {reads}', 'dim'))
                lines += wrap(style, body, first=Text('    ', ('= ', 'dim')), hanging=6)
            rows = []
            # A metric's columns are its inputs, already listed with its expression.
            for column in [] if measure.expression else measure.columns:
                checked = Text()
                if column.edges:
                    role = 'ok' if column.verified == column.edges else 'dim'
                    checked = Text((f'verified {column.verified}/{column.edges}', role))
                if not column.complete:
                    checked.append(('  partial', 'warn'))
                rows.append([column.column, Text(('= ', 'dim'), sql(column.formula or '?')), checked])
            lines += table(style, rows, indent=4, flex=1)
    if result.relationships:
        lines += [blank(), section('Relationships', len(result.relationships))]
        arrow = style.glyph('arrow')
        rows = [
            [
                Text((r.source, 'strong'), (f' {arrow} ', 'dim'), (r.target, 'strong')),
                Text((r.cardinality or 'cardinality unknown', '' if r.cardinality else 'dim')),
                sql(r.via),
                _confidence(r.confidence, r.check),
                Text(('tested', 'ok')) if r.tested else None,
            ]
            for r in result.relationships
        ]
        lines += table(style, rows, flex=2)
    concepts = [c for c in result.concepts if c.broader]
    if concepts:
        lines += [blank(), section('Concepts', len(concepts))]
        lines += table(
            style, [[c.name, Text(('a kind of ', 'dim'), ', '.join(c.broader))] for c in concepts], flex=1
        )
    broken = [rule for rule in result.rules if rule.violations]
    if broken:
        lines += [blank(), section('Rule violations', violations)]
        for rule in broken:
            for violation in rule.violations:
                lines += wrap(style, Text(violation), first=Text('  ', (rule.name, 'error'), ': '), hanging=4)
    return lines


# The world model: one entity, metrics, and how two entities connect


def _additivity(aggregation: str, additive: bool | None) -> str:
    if additive is None:
        return f'{aggregation}, additivity unknown'
    return aggregation if additive else f'{aggregation}, not additive'


def metric_lines(metric: Metric, style: Style, *, indent: int = 0) -> Lines:
    marker = Text(('proposed', 'warn')) if metric.proposed else Text(_status(metric.status))
    head = Text(' ' * indent, (metric.name, 'subject'), '  ')
    if marker:
        head.append(marker).append('  ')
    head.append(_confidence(metric.confidence))
    lines = [head]
    if metric.definition:
        lines += _note(style, metric.definition, indent=indent + 2)
    facts: list[tuple[str, Cell]] = [
        ('formula', sql(metric.formula) if metric.formula else None),
        ('aggregates', metric.aggregation and _additivity(metric.aggregation, metric.additive)),
        ('additive', 'unknown' if metric.additive is None and not metric.aggregation else None),
        (
            'grain',
            metric.grain and f'{metric.grain}{", inferred" if metric.grain_confidence == "inferred" else ""}',
        ),
        ('owner', metric.owner),
        ('approved', metric.approved),
        ('unit', ' '.join(v for v in (metric.unit, metric.currency) if v)),
        ('required filters', sql('; '.join(metric.filters)) if metric.filters else None),
        ('source', metric.source),
        ('defined in', metric.path),
    ]
    for index, column in enumerate(metric.columns):
        checked = (
            Text(
                (
                    f'  verified {column.verified}/{column.edges}',
                    'ok' if column.verified == column.edges else 'dim',
                )
            )
            if column.edges
            else Text()
        )
        facts.append(('columns' if index == 0 else '', Text(column.column, checked)))
    for index, item in enumerate(metric.evidence):
        facts.append(('evidence' if index == 0 else '', Text((item, 'dim'))))
    return [*lines, *pairs(style, facts, indent=indent + 2, width=16)]


def metrics_lines(result: Metrics, style: Style) -> Lines:
    defined = [m for m in result.metrics if not m.proposed]
    proposed = len(result.metrics) - len(defined)
    summary = f'{_plural(len(defined), "defined metric")} and {_plural(proposed, "proposal")}'
    if proposed:
        summary += ', inferred from the code and approved by no one'
    if result.total > len(result.metrics):
        summary += f', of {result.total} found'
    lines = _summary(style, Text(('Metrics:', 'title'), ' ', f'{summary}.'))
    if result.query is None:
        rows: list[list[Cell]] = [
            [
                Text((m.name, 'strong')),
                Text(('proposed', 'warn')) if m.proposed else _status(m.status or m.source),
                _confidence(m.confidence),
                Text((m.grain or '', 'dim')),
                sql(m.formula) if m.formula else None,
            ]
            for m in result.metrics
        ]
        return [*lines, blank(), *table(style, rows, flex=4)]
    for metric in result.metrics:
        lines += [blank(), *metric_lines(metric, style)]
    return lines


def _share(share: float) -> str:
    return f'{share * 100:.0f}%'


def _matched_lines(found: Matched, style: Style) -> Lines:
    yours = found.yours
    named = '' if found.name.lower() == found.concept else f'as the concept {found.concept}, '
    lines = [
        Text(
            (found.name, 'subject'),
            '  ',
            (
                f'{named}defined by {_plural(found.projects, "public project")} in '
                f'{_plural(found.variant_count, "variant")}'
                + (f' (column {found.column})' if found.column else ''),
                'dim',
            ),
        )
    ]
    where = (
        f'variant {yours.variant}, which {_plural(yours.projects, "project")} '
        f'({_share(yours.share)}) {"defines" if yours.projects == 1 else "define"} so'
        if yours.variant
        else 'unlike any variant (0%)'
    )
    facts: list[tuple[str, Cell]] = [
        ('yours', yours.summary),
        (
            'where',
            where
            + (', and its formula is the same under the identity test' if yours.identical_formula else ''),
        ),
    ]
    for condition in yours.unique_filters:
        facts.append(('only yours', f'keeps rows only where {condition}; no public project does'))
    for variant in found.variants[:3]:
        facts.append(
            (
                'most common' if variant.id == 1 and not found.no_common else f'variant {variant.id}',
                f'{variant.summary} ({_share(variant.share)} of projects)',
            )
        )
    lines += pairs(style, facts, width=11)
    if found.no_common:
        lines += _note(
            style,
            'No variant is the definition of 40% of the projects: there is no common definition to '
            'compare yours with.',
        )
    if found.differences:
        rows: list[list[Cell]] = []
        for d in found.differences:
            counted = (
                Text(
                    (
                        f'{d.projects_with} of {d.projects_of} projects ({_share(d.projects_with / d.projects_of)}) have it',
                        'dim',
                    )
                )
                if d.projects_with is not None and d.projects_of
                else None
            )
            rows.append([Text((d.kind + (f' ({d.facet})' if d.facet else ''), 'strong')), d.detail, counted])
        lines += [
            blank(),
            section('Differs from the most common definition', len(rows)),
            *table(style, rows, flex=1),
        ]
    if found.nearest:
        rows = [
            [
                Text((n.link, 'accent')),
                Text((n.licence, 'dim')),
                Text((f'{n.similarity:.2f}' + (' same formula' if n.same_formula else ''), 'dim')),
                n.summary,
            ]
            for n in found.nearest
        ]
        lines += [blank(), section('Nearest public projects', len(rows)), *table(style, rows, flex=3)]
    return lines


def benchmark_lines(result: Benchmark, style: Style) -> Lines:
    atlas = result.atlas
    summary = (
        f'{_plural(len(result.metrics), "metric")} matched against the atlas of '
        f'{_plural(atlas["projects"], "public project")} and {_plural(atlas["definitions"], "definition")}'
    )
    if result.unmatched:
        summary += f'; {_plural(len(result.unmatched), "metric")} it has no concept for'
    lines = _summary(style, Text(('Benchmark:', 'title'), ' ', f'{summary}.'))
    if not result.metrics:
        lines += _note(
            style,
            'No metric of this project is one the atlas holds a concept for: it lists metrics at least '
            f'{atlas["min_projects"]} public projects define.',
        )
        return lines
    if result.query is None:
        rows: list[list[Cell]] = []
        for found in result.metrics:
            where = f'variant {found.yours.variant}' if found.yours.variant else 'unlike any variant (0%)'
            rows.append(
                [
                    Text((found.name + (f' ({found.column})' if found.column else ''), 'strong')),
                    Text((found.concept, 'dim')),
                    _plural(found.projects, 'project'),
                    f'{where} ({_share(found.yours.share)})' if found.yours.variant else where,
                    'no common definition'
                    if found.no_common
                    else _plural(len(found.differences), 'difference'),
                ]
            )
        lines += [blank(), *table(style, rows, flex=1)]
        lines += _note(style, 'See one metric in full with `konstruct benchmark NAME`.')
        return lines
    for found in result.metrics:
        lines += [blank(), *_matched_lines(found, style)]
    return lines


def entity_lines(result: EntityDetail, style: Style) -> Lines:
    found = result.entity
    lines = [header('Entity', found.name, f'term {found.term!r}' if found.term else None)]
    lines += _note(style, found.description)
    facts: list[tuple[str, Cell]] = [
        ('key', found.key),
        ('held by', ', '.join(found.relations)),
        ('confidence', _confidence(found.confidence, found.check)),
    ]
    for index, item in enumerate(found.evidence):
        facts.append(('evidence' if index == 0 else '', Text((item, 'dim'))))
    lines += [blank(), *pairs(style, facts, width=10)]
    if result.properties:
        rows: list[list[Cell]] = [
            [
                Text((p.name, 'strong')),
                Text((p.data_type or '', 'dim')),
                Text(('refers to ', 'dim'), p.refers_to) if p.refers_to else None,
                Text((f'term {", ".join(p.terms)}', 'dim')) if p.terms else None,
                Text((p.description or '', 'dim')),
            ]
            for p in result.properties
        ]
        lines += [blank(), section('Properties', len(result.properties)), *table(style, rows, flex=4)]
    if result.relationships:
        arrow = style.glyph('arrow')
        rows = [
            [
                Text((r.source, 'strong'), (f' {arrow} ', 'dim'), (r.target, 'strong')),
                Text((r.cardinality or 'cardinality unknown', '' if r.cardinality else 'dim')),
                sql(r.via),
                _confidence(r.confidence, r.check),
            ]
            for r in result.relationships
        ]
        lines += [blank(), section('Relationships', len(result.relationships)), *table(style, rows, flex=2)]
    if result.metrics:
        rows = [
            [
                Text((m.name, 'strong')),
                Text(('proposed', 'warn')) if m.proposed else _status(m.status or m.source),
                _confidence(m.confidence),
                sql(m.formula) if m.formula else None,
            ]
            for m in result.metrics
        ]
        lines += [blank(), section('Metrics', len(result.metrics)), *table(style, rows, flex=3)]
    return lines


def connection_lines(result: Connection, style: Style) -> Lines:
    arrow = style.glyph('arrow')
    subject = Text((result.start, 'subject'), (f' {arrow} ', 'dim'), (result.end, 'subject'))
    if not result.found:
        return [
            header('No relationship connects', subject),
            Text(('  `konstruct path` shows how their relations connect in the lineage', 'dim')),
        ]
    shared = sum(h.same_row for h in result.hops)
    counted = [_plural(len(result.hops) - shared, 'relationship')]
    counted += [_plural(shared, 'shared row')] if shared else []
    lines = [header('How', subject, ', '.join(counted))]
    facts: list[tuple[str, Cell]] = [
        ('cardinality', result.cardinality or Text(('unknown', 'dim'))),
        ('confidence', _confidence(result.confidence or 'inferred', result.check)),
    ]
    lines += [blank(), *pairs(style, facts, width=11)]
    if result.check == 'failed':
        lines += _note(
            style,
            'konstruct verify found the data contradicting a relationship on the way: the joins can '
            'lose or repeat rows.',
        )
    if result.cardinality in ('one-to-many', 'many-to-many'):
        lines += _note(
            style, f'One {result.start} can match several {result.end} rows: aggregate them before joining.'
        )
    rows: list[list[Cell]] = [
        [
            Text((h.start, 'strong'), (f' {arrow} ', 'dim'), (h.end, 'strong')),
            Text((h.cardinality or 'cardinality unknown', '' if h.cardinality else 'dim')),
            sql(h.via),
            _confidence(h.confidence, h.check),
        ]
        for h in result.hops
    ]
    lines += [blank(), section('Path', len(result.hops)), *table(style, rows, flex=2)]
    if result.join:
        lines += [blank(), section('Join'), *[Text('  ', sql(line)) for line in result.join.splitlines()]]
    return lines


def brief_lines(result: Brief, style: Style) -> Lines:
    lines = [header('Brief for', Text((result.question, 'subject')))]
    if result.hidden:
        lines += _note(style, f'Hidden: {", ".join(result.hidden)}')
    if not result.terms:
        lines += _note(style, 'No business term matches the question.')
    for term in result.terms:
        lines += [
            blank(),
            Text((term.name, 'subject'), '  ', _status(term.status), '  ', (term.matched, 'dim')),
        ]
        lines += _note(style, term.definition, indent=4)
        facts: list[tuple[str, Cell]] = [
            ('also called', ', '.join(term.synonyms)),
            (
                'formula',
                sql(term.formula)
                if term.formula
                else Text(('kept back: built from a hidden term', 'warn'))
                if term.formula_hidden
                else None,
            ),
            ('built from', ', '.join(term.built_from)),
            ('held in', ', '.join(term.columns)),
            ('filters', sql('; '.join(term.filters)) if term.filters else None),
            ('grain', term.grain),
            ('unit', term.unit),
        ]
        lines += pairs(style, facts, indent=4, width=11)
    for found in result.tables:
        keyed = f'primary key {", ".join(found.primary_key)}' if found.primary_key else None
        lines += [
            blank(),
            section('Table', None),
            Text('  ', (found.name, 'subject'), '  ', (keyed or '', 'dim')),
        ]
        lines += _note(style, found.description, indent=4)
        rows: list[list[Cell]] = []
        for column in found.columns:
            meaning = ' '.join(
                part
                for part in (
                    column.meaning,
                    '(' + ', '.join(f'{v["value"]} {v["count"]:,}' for v in column.values) + ')'
                    if column.values
                    else None,
                    'refers to ' + ', '.join(column.refers_to) if column.refers_to else None,
                )
                if part
            )
            rows.append([column.name, (column.type or '', 'dim'), (meaning, 'dim')])
        lines += table(style, rows, flex=2)
        if found.omitted:
            lines += _note(style, f'{found.omitted} more columns, left out', indent=4)
    if result.joins:
        lines += [blank(), section('Joins', len(result.joins))]
        for joined in result.joins:
            lines += [
                Text(
                    '  ',
                    (joined.start, 'strong'),
                    (f' {style.glyph("arrow")} ', 'dim'),
                    (joined.end, 'strong'),
                )
            ]
            lines += [Text('    ', sql(line)) for line in (joined.join or '').splitlines()]
    return lines


def compiled_lines(result: Compiled, style: Style) -> Lines:
    arrow = style.glyph('arrow')
    asked = result.query
    subject = Text((result.metric or asked.metric, 'subject'))
    if asked.by:
        subject.append((' by ', 'dim')).append(', '.join(asked.by))
    if not result.compiled:
        lines = [header('Refused', subject), blank()]
        for refusal in result.refused:
            lines += wrap(
                style, Text(refusal.reason), first=Text('  ', (refusal.item, 'strong'), '  '), hanging=4
            )
            lines += pairs(style, [('link', sql(refusal.link) if refusal.link else None)], indent=4)
        return lines
    how = {
        'none': 'read as it is: one row per row of its relation',
        'sum': 'added up with SUM',
        'formula': "its own formula over its relation's rows",
    }
    facts: list[tuple[str, Cell]] = [
        (
            'relation',
            Text(result.relation or '', (f'  one row per {result.grain}' if result.grain else '', 'dim')),
        ),
        ('read', how.get(result.aggregation or '', result.aggregation or '')),
        ('confidence', _confidence(result.confidence or 'inferred')),
        ('dialect', result.dialect),
    ]
    lines = [header('Compiled', subject), blank(), *pairs(style, facts, width=10)]
    for flag in result.flags:
        lines += _note(style, flag)
    if result.path:
        rows: list[list[Cell]] = [
            [
                Text((h.start, 'strong'), (f' {arrow} ', 'dim'), (h.end, 'strong')),
                h.cardinality or '',
                sql(h.via),
                _confidence(h.confidence, h.check),
            ]
            for h in result.path
        ]
        lines += [blank(), section('Path', len(result.path)), *table(style, rows, flex=2)]
    if result.filters:
        lines += [blank(), section('Required filters', len(result.filters))]
        rows = [
            [
                sql(f.applied or f.filter),
                Text((f.source if f.applied else f'{f.source}; applied by {f.by}', 'dim')),
            ]
            for f in result.filters
        ]
        lines += table(style, rows, flex=0)
    rows = [[Text((f.kind, 'dim')), f.name, _confidence(f.confidence, f.check)] for f in result.facts]
    lines += [blank(), section('Facts', len(result.facts)), *table(style, rows, flex=1)]
    lines += [blank(), section('SQL')]
    lines += [Text('  ', sql(line), whole=True) for line in (result.sql or '').splitlines()]
    return lines


# Status


def status_lines(result: Status, style: Style) -> Lines:
    roles = {'ok': 'ok', 'attention': 'warn'}
    rows: list[tuple[str, Cell]] = [
        (key, _commands(value, roles.get(state, ''))) for key, value, state in result.rows()
    ]
    return [header('Status of', str(result.root)), blank(), *pairs(style, rows)]


def trust_lines(result: Trust, style: Style) -> Lines:
    advice = 'review it and run `konstruct trust`'
    summary, role = {
        'trusted': ('Trusted', 'good'),
        'environment': (f'Trusted by {result.environment_variable}', 'good'),
        'changed': (f'Not trusted: its settings changed since it was trusted; {advice}', 'bad'),
        'untrusted': (f'Not trusted; {advice}', 'bad'),
    }[result.state]
    if result.action == 'recorded':
        summary = 'Trusted: the record is saved'
    elif result.action == 'unchanged' and result.trusted:
        summary = 'Already trusted: the record is unchanged'
    elif result.action == 'revoked':
        summary = 'Trust revoked: the record is removed'
    elif result.action == 'unchanged':
        summary = 'Not trusted: there was no record to remove'
    covers = ', '.join(result.files) if result.files else 'nothing (no connections or paths)'
    projects = ', '.join(result.dbt_projects)
    macros = ', '.join(f'{m["project"]}: {m["path"]} ({m["leads"]})' for m in result.macro_paths)
    rows: list[tuple[str, Cell]] = [
        ('covers', covers),
        ('reads', f'{", ".join(result.variables)} from the environment' if result.variables else ''),
        ('reads macros', (macros if result.trusted else f'{macros}, once trusted') if macros else ''),
        (
            'runs dbt',
            (f'in {projects}' if result.trusted else f'in {projects}, once trusted') if projects else '',
        ),
        ('sha256', result.sha256),
        ('record', str(result.record)),
    ]
    return [
        header('Trust of', str(result.root)),
        *_summary(style, _commands(summary, role)),
        blank(),
        *pairs(style, rows),
    ]


def build_lines(
    style: Style,
    root: str,
    sources: list[dict[str, str]],
    stats: dict[str, int],
    covered: int,
    total: int,
    reused: tuple[int, int] | None,
    warnings: list[str],
    wrote: str,
    report: str,
    findings: TopFindings | None = None,
    dialect: str | None = None,
) -> Lines:
    """The summary `konstruct build` prints: what it read, what the graph holds, the SQL
    dialect it read the SQL in and why (``dialect``), what it wrote, and with ``findings``, what in
    it is most worth acting on."""
    keys = [s.get('input', '') for s in sources] + ['warnings']
    width = max(width_of(k) for k in keys)
    lines = [header('Built', root), blank()]
    rows: list[list[Cell]] = []
    if not sources:
        none = 'none found: no dbt project, DAG, SQL file or warehouse'
        rows.append([Text(('inputs'.ljust(width), 'dim')), Text((none, 'warn'))])
    names = []
    for source in sources:
        name = source.get('name') or source.get('path', '')
        if source.get('input') == 'dbt':
            name = f'{source["name"]} ({source["path"]})'
        names.append(name)
    name_width = max((width_of(n) for n in names if width_of(n) <= 40), default=0)
    for source, name in zip(sources, names, strict=True):
        failed = source.get('status') == 'failed'
        detail = Text((source.get('detail', ''), 'error' if failed else ''))
        note = Text((f'({source["note"]})', 'dim')) if source.get('note') else Text()
        key = Text((source.get('input', '').ljust(width), 'dim'))
        row: list[Cell] = [key, Text((name, 'error' if failed else 'strong'))]
        # A note that would not fit beside the detail goes on its own line under it, whole.
        room = style.width is None or 6 + width + name_width + len(detail) + 2 + len(note) <= style.width
        if note and room:
            rows.append([*row, Text(detail, '  ' if detail else '', note)])
        else:
            rows.append([*row, detail])
            if note:
                rows.append(['', '', note])
    lines += table(style, rows, flex=2, cap=40)
    counts = ', '.join(
        f'{count} {kind}{"s" if count != 1 else ""}'
        for kind, count in sorted(stats.items())
        if not kind.startswith('edge:') and kind != 'column'
    )
    facts: list[tuple[str, Cell]] = [('graph', f'{counts or "empty"}; {stats.get("column", 0)} columns')]
    if total:
        share = covered / total
        coverage = Text(f'{covered} of {total} columns of models and built tables ({100 * share:.0f}%)')
        drawn = bar(style, share)
        if drawn:
            coverage = Text(drawn, '  ', coverage)
        facts.append(('lineage', coverage))
    if dialect is not None:
        facts.append(('dialect', dialect))
    if reused is not None:
        facts.append(('reused', f'{reused[0]} of {reused[1]} cached analyses'))
    facts.append(('warnings', Text((str(len(warnings)), 'warn')) if warnings else Text(('none', 'ok'))))
    lines += [blank(), *pairs(style, facts[:-1], width=width)]
    lines += pairs(style, facts[-1:], width=width)
    for warning in warnings[:5]:
        lines += wrap(
            style,
            Text(warning),
            first=Text(' ' * (width + 4), (style.glyph('dot') + ' ', 'warn')),
            hanging=width + 6,
        )
    if len(warnings) > 5:
        from konstruct.outputs.report import LISTED_WARNINGS

        where = (
            f' in {report}'
            if len(warnings) <= LISTED_WARNINGS
            else f', counted by kind in {report} and listed in graph.json'
        )
        lines.append(Text(' ' * (width + 4), (f'and {len(warnings) - 5} more{where}', 'dim')))
    lines += pairs(style, [('wrote', wrote)], width=width)
    if findings is not None and (findings.findings or findings.notes or findings.next):
        lines += [blank(), *findings_lines(findings, style)]
    return lines


def findings_lines(result: TopFindings, style: Style) -> Lines:
    """The findings a build ends with, each one line with the command that shows more, and then
    the one command to run next."""
    if not result.findings and not result.notes and result.next is None:
        return []
    lines = [section('Findings')]
    shown = [*result.findings, *([result.next] if result.next is not None else [])]
    lines += pairs(style, [(f.kind, _commands(printable(f.line()))) for f in shown])
    for note in result.notes:
        lines += paragraph(style, Text((printable(note), 'dim')), indent=2)
    return lines


# Proofs

_CHECK_ROLES = {'pass': 'good', 'fail': 'bad', 'skip': 'warn'}


def _probability(probability: float) -> str:
    shown = probability * 100
    return f'{shown:.2g}%' if shown < 1 else f'{shown:.1f}%'


def proved_lines(result: Proved, style: Style) -> Lines:
    where = ', '.join(f'{k}={v}' for k, v in result.where.items())
    lines = [header('Proof', result.metric, where or None, f'{result.leaves:,} rows')]
    lines += _summary(
        style,
        Text(
            (f'{result.metric} = {result.result}', 'strong'),
            (
                f', committed to {_plural(result.leaves, "source row")} by a Merkle sum tree'
                + (', and signed.' if result.signed else '; not signed.'),
                '',
            ),
        ),
    )
    rows: list[tuple[str, Cell]] = [
        ('formula', result.formula),
        ('digest', result.digest),
        ('aggregates', ', '.join(result.aggregates)),
        ('root', result.root),
        ('id', result.id),
        ('signed by', result.public_key or ''),
        ('proof', result.path or ''),
        ('data', f'{result.data_path} (keep it: it holds the rows)' if result.data_path else ''),
    ]
    lines += [blank(), *pairs(style, rows, width=10)]
    if not result.recomputable:
        lines += [
            blank(),
            *_summary(
                style,
                Text(
                    (
                        'An opened row cannot be recomputed from this proof: its shares are those of a step '
                        'above the source rows. Opened rows are checked against the commitment only.',
                        'warn',
                    )
                ),
            ),
        ]
    for note in result.notes:
        lines += paragraph(style, Text((note, 'dim')), indent=2)
    lines += [
        blank(),
        *_summary(
            style,
            Text(
                ('Give the auditor the .kproof file. Keep the .kdata file: ', 'dim'),
                ('`konstruct prove --open REQUEST`', 'accent'),
                (' answers a sample request from it.', 'dim'),
            ),
        ),
    ]
    return lines


def audited_lines(result: Audited, style: Style) -> Lines:
    lines = [
        header('Audit', result.proof, result.metric, f'{result.leaves:,} rows' if result.leaves else None)
    ]
    verdict = 'The proof holds.' if result.passed else 'The proof does not hold.'
    lines += _summary(style, Text((verdict, 'good' if result.passed else 'bad')))
    if result.passed and not result.code_compared:
        lines += _summary(
            style, Text(('Its formula was not compared with the code: run with --code to do so.', 'dim'))
        )
    lines.append(blank())
    width = max([10, *(len(check['name']) for check in result.checks)])
    for check in result.checks:
        lead = Text(
            '  ',
            (f'{check["status"]:<5}', _CHECK_ROLES[check['status']]),
            ' ',
            (f'{check["name"]:<{width}}', 'strong'),
        )
        lines += wrap(style, Text((check['message'], '')), first=lead + ' ', hanging=width + 10)
    if result.accepted_unchecked:
        lines += [blank(), Text('  ', ('Accepted without checking, as the auditor asked:', 'bad'))]
        for item in result.accepted_unchecked:
            lines += wrap(style, Text((item, '')), first=Text('    - '), hanging=6)
    if result.notes:
        lines += [blank(), Text('  ', ('What the holder says about the proof:', 'strong'))]
        for note in result.notes:
            lines += wrap(style, Text((note, 'dim')), first=Text('    - '), hanging=6)
    if result.request:
        lines += [
            blank(),
            *_summary(
                style,
                Text(
                    ('Asked for a sample: ', 'strong'),
                    (f'{result.request}', 'accent'),
                    (' holds the leaves and the seed. Send it to the holder, who answers with ', ''),
                    ('`konstruct prove --open`', 'accent'),
                    ('; then check the answer with ', ''),
                    ('`konstruct audit --data DIR`', 'accent'),
                    ('.', ''),
                ),
            ),
        ]
    if result.openings is not None:
        opened = result.openings
        lines += [blank(), section('Opened rows', opened.get('sample')), blank()]
        for check in opened['checks']:
            lead = Text('  ', (f'{check["status"]:<5}', _CHECK_ROLES[check['status']]), ' ')
            lines += wrap(style, Text((check['message'], '')), first=lead, hanging=8)
        if opened.get('soundness'):
            sound = opened['soundness']
            lines += [blank(), Text(('What this sample is worth', 'strong'))]
            if sound['sample']:
                lines += paragraph(
                    style,
                    Text(
                        (
                            f'{sound["sample"]:,} of {sound["leaves"]:,} leaves, drawn uniformly from a seed '
                            'chosen after the commitment, find a bad leaf unless they miss all of them. '
                            'If k leaves are bad, they are all missed with probability:',
                            'dim',
                        )
                    ),
                    indent=2,
                )
                rows = [
                    (
                        f'k = {row["bad"]:,}',
                        f'{_probability(row["miss"])} (at most {_probability(row["bound"])})',
                    )
                    for row in sound['rows']
                ]
                lines += pairs(style, rows, indent=4)
            if sound['points']:
                lines += paragraph(
                    style,
                    Text(
                        (
                            f'{sound["points"]:,} points drawn uniformly from the total amount find a node that '
                            'states a sum unless they all miss it. If a node states a sum of a fraction f of '
                            'the total mass, they all miss it with probability at most (1 - f)^points. This '
                            'covers a node that states more than is beneath it, not one that states less (a '
                            'refund stated as 0), which only the draw of leaves finds:',
                            'dim',
                        )
                    ),
                    indent=2,
                )
                rows = [
                    (f'f = {_probability(row["fraction"])}', _probability(row['bound']))
                    for row in sound['units']
                ]
                lines += pairs(style, rows, indent=4)
                ratio = sound.get('mass_ratio')
                if ratio is None:
                    shown = 'The result is zero or not a number, so the total mass says nothing about it.'
                else:
                    shown = f'The total mass is {ratio:,.1f} times the result.'
                if sound.get('mass_is_large'):
                    shown += (
                        ' That is large: rows that cancel, or large rows beside a small result, make a '
                        'node that overstates the result state a small fraction of the mass, which the '
                        'points rarely reach. Rely on the draw of leaves and open more of them.'
                    )
                lines += paragraph(
                    style, Text((shown, 'bad' if sound.get('mass_is_large') else 'dim')), indent=2
                )
    if result.code is not None:
        code = result.code
        lines += [blank(), section('The code')]
        if code.holds:
            lines += paragraph(
                style,
                Text(('The formula, its conditions and its sources are what the code says now.', 'good')),
                indent=2,
            )
        else:
            lines += [Text('  ', ('The code no longer says what the proof states:', 'bad'))]
            lines += [Text('    ', (line, '')) for line in code.lines]
            for change in code.changes:
                for attribution in change.get('changed_by', []):
                    sha = attribution.get('sha', '')[:7] or 'working tree'
                    lines.append(Text('    ', (f'changed in {sha}: {attribution.get("subject", "")}', 'dim')))
        for note in code.notes:
            lines += paragraph(style, Text((note, 'dim')), indent=2)
    return lines


def opened_lines(result: Opened, style: Style) -> Lines:
    lines = [header('Openings', result.openings, _plural(len(result.leaves), 'leaf', 'leaves'))]
    lines += _summary(
        style,
        Text(
            (
                f'Opened leaves {", ".join(str(i) for i in result.leaves[:12])}'
                + (' and more' if len(result.leaves) > 12 else '')
                + ', each with its Merkle path. Send ',
                '',
            ),
            (result.openings, 'accent'),
            (' to the auditor.', ''),
        ),
    )
    return lines

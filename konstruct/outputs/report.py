"""REPORT.md: a summary of the graph and the gaps worth fixing."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from konstruct.core import jsonio
from konstruct.core.graph import RELATION_KINDS, Graph, Node
from konstruct.inputs.dialect import described
from konstruct.outputs.brief import one_line

if TYPE_CHECKING:
    from konstruct.analysis.findings import Finding, TopFindings

LIST_LIMIT = 50
LISTED_WARNINGS = 10
"""The most warnings REPORT.md lists whole; more are counted by kind, with a few of each."""
EXAMPLES = 5
"""The warnings of each kind REPORT.md shows when it counts them by kind."""
KINDS = 12
"""The most kinds REPORT.md counts warnings under; past that, the fewest are counted under Other."""
OTHER = 'Other'

PROJECTS = 'How the dbt projects were read'
"""The kind of the warnings about a whole dbt project (``dbt: shop: ...``): a missing manifest or
catalog, a package, a model kept although it may be disabled. REPORT.md puts them first."""
# The kinds of warning, matched in order against the text after the input and the name it is about.
WARNING_KINDS = (
    (
        'SELECT * over relations with unknown columns',
        re.compile(r'SELECT \* over relations with unknown columns'),
    ),
    ('SQL that could not be parsed', re.compile(r'could not parse ')),
    (
        'Column lineage that could not be traced',
        re.compile(r'column lineage failed|INSERT column list does not match', re.IGNORECASE),
    ),
    ('Column lineage traced on a guess (correlated subqueries)', re.compile(r'\(a correlated subquery\)')),
)

# Relations that are expected to have no upstream: data enters the stack here.
ROOT_KINDS = frozenset({'source', 'seed'})


@dataclass
class Findings:
    orphans: list[Node]
    untested: list[Node]
    no_lineage: list[Node]
    documented_missing: list[Node]
    hubs: list[tuple[Node, int]]
    lineage_covered: int
    lineage_total: int


def _is_produced(graph: Graph, node: Node) -> bool:
    """Whether Konstruct knows how the relation is built (dbt model, SQL or task that writes it)."""
    if node.kind in ('model', 'snapshot'):
        return True
    # A table a loader (Fivetran, dlt, Debezium and the rest) lands is a root: it arrives from outside.
    return any(
        graph.nodes[e.source].kind in RELATION_KINDS | {'task'}
        for e in graph.in_edges(node.id, 'feeds')
        if e.attrs.get('role') != 'reference'
        and e.source in graph.nodes
        and not graph.nodes[e.source].attrs.get('loader')
    )


def analyse(graph: Graph) -> Findings:
    relations = sorted(graph.relations(), key=lambda n: n.id)
    orphans = [
        n
        for n in relations
        if not any(e.kind == 'feeds' for e in graph.in_edges(n.id))
        and not any(e.kind in ('feeds', 'runs') for e in graph.out_edges(n.id))
        and not graph.in_edges(n.id, 'runs')
    ]

    def tested(node: Node) -> bool:
        if graph.in_edges(node.id, 'tests'):
            return True
        return any(graph.in_edges(column.id, 'tests') for column in graph.columns_of(node.id))

    untested = [n for n in relations if n.kind in ('model', 'snapshot') and not tested(n)]

    no_lineage: list[Node] = []
    covered = total = 0
    for node in relations:
        if node.kind in ROOT_KINDS or not _is_produced(graph, node):
            continue
        for column in graph.columns_of(node.id):
            if column.attrs.get('nested') or column.attrs.get('documented_only'):
                continue
            total += 1
            if graph.out_edges(column.id, 'derived_from'):
                covered += 1
            else:
                no_lineage.append(column)

    documented_missing = [
        column
        for node in relations
        if node.attrs.get('in_warehouse')
        for column in graph.columns_of(node.id)
        if column.attrs.get('documented_only')
    ]

    return Findings(
        orphans=orphans,
        untested=untested,
        no_lineage=no_lineage,
        documented_missing=documented_missing,
        hubs=hubs(graph, 10),
        lineage_covered=covered,
        lineage_total=total,
    )


def hubs(graph: Graph, limit: int, keep: Callable[[Node], bool] | None = None) -> list[tuple[Node, int]]:
    """The ``limit`` columns read most directly, each with how many read it: the columns derived
    from it and the relations that join or filter on it. ``keep``, when given, picks the columns
    counted."""
    counts = []
    for node in graph.nodes.values():
        if node.kind != 'column' or (keep is not None and not keep(node)):
            continue
        count = len(graph.in_edges(node.id, 'derived_from')) + len(
            [e for e in graph.out_edges(node.id, 'feeds') if e.attrs.get('role') == 'reference']
        )
        if count:
            counts.append((node, count))
    counts.sort(key=lambda item: (-item[1], item[0].id))
    return counts[:limit]


# The characters that can start Markdown or HTML of their own in a line of text.
_MARKUP = re.compile(r'([\\`*_\[\]<>&|~#!])')


def code(text: str) -> str:
    """``text`` as a Markdown code span, fenced by more backticks than any run it holds, so that
    nothing in it ends the span."""
    fence = '`' * (max((len(run) for run in re.findall('`+', text)), default=0) + 1)
    # A span drops one space at each end when both have one; padding keeps an edge backtick apart.
    pad = ' ' if text[:1] in ('`', ' ') or text[-1:] in ('`', ' ') else ''
    return f'{fence}{pad}{text}{pad}{fence}'


def _finding(finding: Finding) -> str:
    """A finding as a line of Markdown: what it is about and its command in code spans, and the
    rest of the line with its Markdown and HTML escaped, as it can hold names from the project
    and values from the data. A name from the project cannot start a line of its own, as in the
    terminal."""
    from konstruct.interfaces.layout import printable

    text = printable(finding.text)
    subjects = sorted({printable(s) for s in finding.subjects if s}, key=len, reverse=True)
    parts = re.split(f'({"|".join(map(re.escape, subjects))})', text) if subjects else [text]
    # re.split puts each subject at an odd position.
    shown = ''.join(
        code(part) if index % 2 else _MARKUP.sub(r'\\\1', part) for index, part in enumerate(parts)
    )
    action = _MARKUP.sub(r'\\\1', printable(finding.action))
    return f'- **{finding.kind}**: {shown}; {action}: {code(printable(finding.command))}'


def _bullets(graph: Graph, nodes: Iterable[Node], detail: bool = True) -> list[str]:
    items = list(nodes)
    lines = []
    for node in items[:LIST_LIMIT]:
        label = graph.label(node)
        extra = (
            f' ({node.kind}{", " + node.path if detail and node.path else ""})'
            if node.kind != 'column'
            else ''
        )
        lines.append(f'- `{label}`{extra}')
    if len(items) > LIST_LIMIT:
        lines.append(f'- and {len(items) - LIST_LIMIT} more')
    return lines or ['None.']


def input_names(graph: Graph) -> frozenset[str]:
    """The inputs a warning's kind may name: those Konstruct knows, and the plugins that ran in
    the build of ``graph``, by the names the plugin registry allows."""
    from konstruct.inputs.ingestion import LOADER_OF
    from konstruct.plugins.registry import NAME, RESERVED

    ran = {
        str(source.get('input'))
        for source in graph.meta.get('sources') or []
        if isinstance(source, dict) and NAME.match(str(source.get('input')))
    }
    return frozenset({*RESERVED, *LOADER_OF.values(), 'ontology', *ran})


def _escaped(text: str) -> str:
    """``text`` as plain text in a Markdown table cell or heading: on one line, with no control
    or invisible character, and each punctuation character escaped, so none ends the cell or
    starts emphasis, a link or HTML."""
    return re.sub(r'([!-/:-@\[-`{-~])', r'\\\1', one_line(text))


def warning_kind(warning: str, inputs: frozenset[str] = frozenset()) -> str:
    """The kind of a build warning, as REPORT.md counts it: one of :data:`WARNING_KINDS`, else
    :data:`PROJECTS` for a warning about a whole dbt project (``dbt: shop: ...``), else the input
    it is about where that is one of ``inputs`` (:func:`input_names`), as ``Warnings about
    airflow``, else :data:`OTHER`. A kind is never the repository's text: a warning's first word
    can be a directory's name."""
    for name, pattern in WARNING_KINDS:
        if pattern.search(warning):
            return name
    head, colon, _ = warning.partition(': ')
    if not colon:
        return OTHER
    if head == 'dbt':
        return PROJECTS
    if head.startswith('dbt model '):
        return 'Other warnings about dbt models'
    word = head.split(' ')[0]
    return f'Warnings about {_escaped(word)}' if word in inputs else OTHER


def warning_lines(warnings: list[str], inputs: frozenset[str] = frozenset()) -> list[str]:
    """The Warnings section's lines: each warning on one line, those about a whole dbt project
    first, or past :data:`LISTED_WARNINGS`, a count of each kind (:func:`warning_kind`),
    :data:`PROJECTS` first and then most first, at most :data:`KINDS` of them, then the first few
    of each."""
    if not warnings:
        return ['None.']
    if len(warnings) <= LISTED_WARNINGS:
        return [_listed(w) for w in sorted(warnings, key=lambda w: warning_kind(w, inputs) != PROJECTS)]
    kinds: dict[str, list[str]] = {}
    for warning in warnings:
        kinds.setdefault(warning_kind(warning, inputs), []).append(warning)
    ordered = sorted(kinds.items(), key=lambda item: (item[0] != PROJECTS, -len(item[1]), item[0]))
    if len(ordered) > KINDS:
        kept = [item for item in ordered if item[0] != OTHER][: KINDS - 1]
        named = {name for name, _ in kept}
        ordered = [*kept, (OTHER, [w for name, found in ordered if name not in named for w in found])]
    lines = [
        f'{len(warnings)} warnings. graph.json lists them all.',
        '',
        '| Kind | Count |',
        '|------|-------|',
        *(f'| {name} | {len(found)} |' for name, found in ordered),
    ]
    for name, found in ordered:
        lines += ['', f'### {name} ({len(found)})', '', *(_listed(w) for w in found[:EXAMPLES])]
        if len(found) > EXAMPLES:
            lines.append(f'- and {len(found) - EXAMPLES} more (see graph.json)')
    return lines


# What makes the start of a list item a heading, a quote, a list or a thematic break.
_BLOCK_START = re.compile(r'^(?:[#>+*-]|\d+(?=[.)]))')


def _listed(warning: str) -> str:
    """A warning as an item of the list: one line, whatever line breaks the repository's text in
    it holds, with no link, image or HTML tag in it read as such, and no heading, quote or list
    begun by repository text at its start."""
    # Breaking markup lengthens the text, so the bound leaves room for it: the warning is kept whole.
    line = one_line(warning, 2 * len(warning) + 1, prose=True)
    return f'- {_BLOCK_START.sub(_escaped_start, line, count=1)}'


def _escaped_start(match: re.Match[str]) -> str:
    text = match.group(0)
    return f'{text}\\' if text[0].isdigit() else f'\\{text}'


def render(graph: Graph, leads: TopFindings | None = None) -> str:
    """REPORT.md for ``graph``. It opens with ``leads``, the findings the build ends with; without
    them, with those the graph alone gives."""
    from konstruct.analysis.findings import top_findings

    findings = analyse(graph)
    leads = leads if leads is not None else top_findings(graph)
    stats = graph.stats()
    meta = graph.meta
    # An input the build found none of says nothing about the project.
    inputs = {name: count for name, count in meta.get('inputs', {}).items() if count}
    repository = meta.get('repository')
    origin = repository.get('url') if isinstance(repository, dict) else None
    lines = [
        '# Konstruct report',
        '',
        f'Built {meta.get("generated_at", "")} from `{origin or meta.get("root", "")}` by Konstruct '
        f'{meta.get("konstruct_version", "")} in {meta.get("build_seconds", "?")}s. SQL dialect: '
        f'{described(meta, _escaped)}.',
        '',
        '## Findings',
        '',
        'The findings `konstruct build` ends with: what to look at first, each with the command that shows more.',
        '',
        *(_finding(f) for f in leads.findings),
        *([] if leads.findings else [leads.summary()]),
        *(_finding(f) for f in [leads.next] if f is not None),
        *([] if leads.conflicts else ['', 'This build did not look for conflicts; `konstruct build` does.']),
        '',
        '## Summary',
        '',
    ]
    if inputs:
        lines += [
            '| Input | Count |',
            '|-------|-------|',
            *(f'| {name.replace("_", " ")} | {count} |' for name, count in inputs.items()),
            '',
        ]
    lines += [
        '| Node kind | Count |',
        '|-----------|-------|',
        *(f'| {kind} | {count} |' for kind, count in sorted(stats.items()) if not kind.startswith('edge:')),
        '',
        '| Edge kind | Count |',
        '|-----------|-------|',
        *(f'| {kind[5:]} | {count} |' for kind, count in sorted(stats.items()) if kind.startswith('edge:')),
        '',
    ]
    if findings.lineage_total:
        share = 100 * findings.lineage_covered / findings.lineage_total
        lines += [
            f'Column lineage covers {findings.lineage_covered} of {findings.lineage_total} columns of '
            f'models and SQL-built tables ({share:.0f}%).',
            '',
        ]
    lines += [
        '## Most used columns',
        '',
        'Columns with the most direct dependants (derived columns and joins).',
        '',
    ]
    if findings.hubs:
        lines += ['| Column | Dependants |', '|--------|------------|']
        lines += [f'| `{graph.label(node)}` | {count} |' for node, count in findings.hubs]
    else:
        lines.append('None.')
    usage = graph.meta.get('usage')
    if usage:
        queried = sorted(
            (n for n in graph.nodes.values() if n.kind == 'column' and n.attrs.get('usage')),
            key=lambda n: (-int(n.attrs['usage']['queries']), graph.label(n)),
        )
        lines += [
            '',
            '## Most queried columns',
            '',
            f'From {", ".join(usage["sources"])}, the last {usage["days"]} days: the columns people, '
            'dashboards and jobs actually read.',
            '',
        ]
        if queried:
            lines += ['| Column | Queries | Users | Score |', '|--------|---------|-------|-------|']
            for node in queried[:25]:
                use = node.attrs['usage']
                lines.append(
                    f'| `{graph.label(node)}` | {use["queries"]} | {use["users"]} | {use["score"]} |'
                )
            unread = [
                n
                for n in graph.nodes.values()
                if n.kind == 'column'
                and not n.attrs.get('usage')
                and graph.parent_of(n) is not None
                and _is_produced(graph, graph.parent_of(n))  # type: ignore[arg-type]
            ]
            lines += [
                '',
                f'{len(unread)} column{"s" if len(unread) != 1 else ""} of models and built tables '
                f'{"were" if len(unread) != 1 else "was"} not queried in that time.',
            ]
        else:
            lines.append('No queries matched columns in the graph.')
    terms = sorted((n for n in graph.nodes.values() if n.kind == 'term'), key=lambda n: n.name.lower())
    if terms:
        lines += [
            '',
            '## Business terms',
            '',
            'From definitions.yml, and those the project declares elsewhere (a vocabulary, an Ossie model, '
            "dbt's semantic layer). Problems with them are listed under Warnings.",
            '',
            '| Term | Status | Owner | Columns |',
            '|------|--------|-------|---------|',
        ]
        for term in terms:
            owner = term.attrs.get('owner') or {}
            who = (
                f'{owner["name"]} ({owner["role"]})' if owner.get('role') else owner.get('name', '')
            ) or 'none'
            columns = sorted(graph.label(graph.nodes[e.target]) for e in graph.out_edges(term.id, 'defines'))
            bound = ', '.join(f'`{c}`' for c in columns) or 'none'
            # A draft, as define shows it; one the project declares outside definitions.yml says where.
            status = str(term.attrs.get('status') or 'draft')
            if term.attrs.get('declared_in'):
                status += f' ({term.attrs["declared_in"]})'
            lines.append(f'| {term.name} | {status} | {who} | {bound} |')
        approved = {
            e.target
            for t in terms
            if t.attrs.get('status') == 'approved'
            for e in graph.out_edges(t.id, 'defines')
        }
        lines += [
            '',
            f'{len(approved)} column{"s" if len(approved) != 1 else ""} hold an approved definition.',
        ]
    lines += [
        '',
        '## Orphans',
        '',
        'Relations with nothing upstream or downstream, and no task that runs them.',
        '',
        *_bullets(graph, findings.orphans),
        '',
        '## Untested models',
        '',
        'dbt models and snapshots with no test on the model or any of its columns.',
        '',
        *_bullets(graph, findings.untested),
        '',
        '## Columns with no lineage',
        '',
        'Columns of models and SQL-built tables with no upstream column: constants, columns Konstruct '
        'could not resolve, or SQL it could not parse (see Warnings).',
        '',
        *_bullets(graph, findings.no_lineage),
        '',
    ]
    # Without a warehouse there is nothing to miss from it.
    if any(n.attrs.get('in_warehouse') for n in graph.relations()):
        lines += [
            '## Documented columns missing from the warehouse',
            '',
            'Columns described in dbt YAML that the warehouse does not have.',
            '',
            *_bullets(graph, findings.documented_missing),
            '',
        ]
    lines += [
        '## Warnings',
        '',
    ]
    lines += warning_lines(graph.warnings, input_names(graph))
    return '\n'.join(lines) + '\n'


def write_report(graph: Graph, path: Path, leads: TopFindings | None = None) -> Path:
    jsonio.write_text(path, render(graph, leads))
    return path

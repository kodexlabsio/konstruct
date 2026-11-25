"""`konstruct review`: what a pull request does to the meaning of the business's numbers.

A reviewer of a change to a data stack needs to know first whether a number the business reads
now means something else, and only then which columns changed. This module compares the world
(:mod:`konstruct.semantics.world`) at the base with the world at the head, as
:func:`konstruct.analysis.timeline.compare` builds it from each commit's own files, and keeps each
metric or business term whose meaning changed: its composed formula, the rows it is computed over
(the joins, filters and grouping on the way to its sources), its required filters, its
definition, grain, columns, unit or currency. For each it gives:

* the change in plain English and as SQL;
* the definition, when one is written, and whether the change departs from an approved one (the
  term was approved before the change, and the change gives it a new meaning without a new
  approval);
* the dashboards and other exposures (dbt exposures, Looker views, Power BI tables) downstream of
  what the change alters, among those that read the metric;
* where its data effect is measured: the metric's own column when the change alters its relation,
  else the nearest relation upstream of it that the change alters.

The changes are ranked by consequence: an approved definition departed from first, then a change
the data shows moving values, then one with readers, then one with a written definition, then by
how much the data moved. The review reads git, the files and the graph, and runs no SQL;
``konstruct verify --effect --base REF`` adds the data effect (:func:`effects`), by running each
measured relation as it is at the base and at the head on the same data, as
:mod:`konstruct.analysis.effect` does, either on a warehouse or on the project's own seeds
(:mod:`konstruct.analysis.seeds`).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from konstruct.core.graph import Graph, Node

if TYPE_CHECKING:
    from konstruct.analysis.diff import Diff
    from konstruct.analysis.effect import Effect
    from konstruct.analysis.release_notes import Change
    from konstruct.analysis.verify import Engine
    from konstruct.semantics.ontology import Ontology
    from konstruct.semantics.world_facts import WorldChange

__all__ = ['Definition', 'MeaningChange', 'Reader', 'Review', 'effects', 'review']

MEANING = ('formula', 'rows', 'filters', 'definition', 'grain', 'columns', 'unit', 'currency')
"""The facts of a metric that say what it means; a change to its status, owner, trust or evidence
alone is not a change of meaning."""
_WHAT = {
    'formula': 'the formula',
    'rows': 'the rows it is computed over',
    'filters': 'its required filters',
    'definition': 'its definition',
    'grain': 'its grain',
    'columns': 'the columns that hold it',
    'unit': 'its unit',
    'currency': 'its currency',
}
SHOWN = 3
"""How many changes the markdown shows in full; the rest are listed in one line each, collapsed."""
_READING = re.compile(r'"([A-Za-z_][\w$]*)#\([^"]*\)"')
"""A table named with the reading it was reached through (``"raw_orders#(stg_orders#1/1)"``)."""
_TOOLS = {'dbt': 'dbt', 'looker': 'Looker', 'powerbi': 'Power BI'}


@dataclass
class Reader:
    """A dashboard or other exposure that reads what the change alters."""

    name: str
    """Its label."""
    tool: str
    """Where it is defined: ``dbt``, ``Looker``, ``Power BI`` or another input."""
    type: str | None = None
    """Its type, such as ``dashboard``, when the tool records one."""
    owner: str | None = None
    """Who owns it, when the tool records it."""

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)

    def text(self) -> str:
        what = ' '.join(p for p in (self.tool, self.type) if p)
        owner = f', owner {self.owner}' if self.owner else ''
        return f'{self.name} ({what}{owner})'


@dataclass
class Definition:
    """The written definition of a business term, and how the change stands to it."""

    term: str
    """The term's name."""
    status: str | None
    """Its status at the base (or at the head, for a term the change adds)."""
    owner: str | None
    """Its owner."""
    approved: str | None
    """When it was approved, as written."""
    text: str | None = None
    """What it says the term means."""
    exceptions: str | None = None
    """What it says is left out or counted differently."""
    departs: bool = False
    """Whether the term was approved and the change gives it a new meaning without a new approval."""
    reapproved: bool = False
    """Whether the change approves it again (a new approval date, still approved)."""

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)

    def sentence(self) -> str:
        quoted = f'"{self.text}"' if self.text else 'no wording'
        if self.exceptions:
            quoted += f' Exceptions: {self.exceptions}'
        if self.departs:
            who = self.owner or 'its owner'
            return (
                f'{quoted} Approved on {self.approved}. **The change departs from it**: {who} needs to '
                'approve it again.'
            )
        if self.reapproved:
            return f'{quoted} Approved again in this change, on {self.approved}.'
        status = f'{self.status}, not approved' if self.status and self.status != 'approved' else self.status
        return f'{quoted} ({status or "no status"}).'


@dataclass
class MeaningChange:
    """One metric or business term whose meaning the change alters."""

    name: str
    """The metric's name."""
    status: str
    """``changed``, ``renamed`` (and perhaps changed besides) or ``removed``."""
    fields: list[str] = field(default_factory=list)
    """The facts of its meaning that changed, of :data:`MEANING`."""
    renamed_from: str | None = None
    """Its name at the base, when the change renames it."""
    source: str | None = None
    """Where the metric comes from: ``definitions``, a semantic layer, a BI tool, or a proposal."""
    proposed: bool = False
    """Whether Konstruct proposes it from the SQL rather than reading it from a definition."""
    english: list[str] = field(default_factory=list)
    """The change in plain English."""
    formula_before: str | None = None
    """The composed formula at the base, as SQL with short names."""
    formula_after: str | None = None
    """At the head."""
    rows_removed: list[str] = field(default_factory=list)
    """Conditions on the rows it is computed over, only at the base, as SQL."""
    rows_added: list[str] = field(default_factory=list)
    """Only at the head."""
    columns: list[str] = field(default_factory=list)
    """The columns that hold it."""
    definition: Definition | None = None
    """Its written definition, when it has one."""
    readers: list[Reader] = field(default_factory=list)
    """The exposures downstream of what the change alters that read it."""
    measured_at: str | None = None
    """The column or relation its data effect is measured at: its own column where the change
    alters that column's relation, else the nearest altered relation upstream of it."""
    effect: Effect | None = None
    """What the change does on the data, once :func:`effects` ran it."""
    target: Change | None = field(default=None, repr=False, compare=False)
    """The change :mod:`konstruct.analysis.effect` runs to measure it."""

    @property
    def departs(self) -> bool:
        """Whether the change departs from an approved definition."""
        return self.definition is not None and self.definition.departs

    @property
    def moved(self) -> bool | None:
        """Whether the data shows values moving; None before it is run, or when it could not be."""
        if self.effect is None or self.effect.skipped:
            return None
        effect = self.effect
        return bool(
            effect.rows_before != effect.rows_after
            or effect.gained
            or effect.lost
            or effect.only_before
            or effect.only_after
            or any(c.moved for c in effect.columns)
        )

    @property
    def size(self) -> float:
        """How much the data moved, as the largest share: of matched rows that changed value, of
        keys gained or lost, or of the measured total."""
        effect = self.effect
        if effect is None or effect.skipped:
            return 0.0
        shares = []
        rows = max(effect.rows_before or 0, effect.rows_after or 0, 1)
        shares.append(((effect.gained or 0) + (effect.lost or 0)) / rows)
        shares.append(abs((effect.rows_after or 0) - (effect.rows_before or 0)) / rows)
        for column in effect.columns:
            if column.matched:
                shares.append((column.changed or 0) / column.matched)
            if column.total_before and column.total_after is not None:
                shares.append(abs(column.total_after - column.total_before) / abs(column.total_before))
        return max(shares)

    def rank(self) -> tuple[Any, ...]:
        """The order of consequence, as a sort key: smaller first."""
        moved = {True: 0, None: 1, False: 2}[self.moved]
        governed = self.definition is not None and self.definition.status in ('approved', 'agreed')
        return (not self.departs, moved, not self.readers, not governed, self.proposed, -self.size, self.name)

    def what(self) -> str:
        """What changed, in a few words."""
        if self.status == 'removed':
            return 'it is no longer found'
        parts = [_WHAT[f] for f in self.fields]
        text = ' and '.join(parts) + (' changed' if parts else '')
        if self.status == 'renamed':
            renamed = f'renamed from {self.renamed_from!r}'
            text = f'{renamed}; {text}' if text else renamed
        return text

    def label(self) -> str:
        """The name with what kind of number it is."""
        if self.definition is not None:
            owner = f', owner {self.definition.owner}' if self.definition.owner else ''
            return f'**{self.name}** ({self.definition.status or "no status"}{owner})'
        if self.proposed:
            return f'**{self.name}** (proposed by Konstruct from the SQL)'
        return f'**{self.name}** (from {self.source})' if self.source else f'**{self.name}**'

    def sql(self) -> str | None:
        """The change as SQL, for the markdown."""
        parts = []
        if 'formula' in self.fields and (self.formula_before or self.formula_after):
            parts.append(f'`{self.formula_before or "none"}` becomes `{self.formula_after or "none"}`')
        elif self.formula_after or self.formula_before:
            parts.append(f'`{self.formula_after or self.formula_before}`')
        parts += [f'no longer `{c}`' for c in self.rows_removed]
        parts += [f'now `{c}`' for c in self.rows_added]
        return ', '.join(parts) or None

    def data(self, where: str | None) -> str:
        """The data effect in a sentence, or what it would measure."""
        measured = self.measured_at or 'what the change alters'
        if self.effect is None:
            if self.target is None:
                return 'not measured: no relation the change alters feeds it'
            return (
                f'not worked out here; it would run {measured} as it is at the base and here on the same rows'
            )
        text = self.effect.summary(where or "today's data")
        text = text[:1].upper() + text[1:]
        if not self.effect.skipped:
            text = f'{text} (measured at {measured})'
            example = _example(self.effect.example)
            if example:
                text += f'. Example: {example}'
        return text

    def to_dict(self) -> dict[str, Any]:
        return {
            'name': self.name,
            'status': self.status,
            'what': self.what(),
            'fields': self.fields,
            'renamed_from': self.renamed_from,
            'source': self.source,
            'proposed': self.proposed,
            'english': self.english,
            'formula_before': self.formula_before,
            'formula_after': self.formula_after,
            'rows_removed': self.rows_removed,
            'rows_added': self.rows_added,
            'columns': self.columns,
            'definition': self.definition.to_dict() if self.definition is not None else None,
            'departs': self.departs,
            'readers': [r.to_dict() for r in self.readers],
            'measured_at': self.measured_at,
            'effect': self.effect.to_dict() if self.effect is not None else None,
        }


def _example(example: dict[str, Any] | None) -> str | None:
    if not example:
        return None
    if 'key' in example:
        key = ', '.join(f'{k} {v}' for k, v in example['key'].items())
        if example['before'] is None and example['after'] is None:
            return None
        if example.get('column') is None:
            return key
        before, after = (_shown(example[s]) for s in ('before', 'after'))
        return f'{key}: {example["column"]} {before} before, {after} after'
    row = ', '.join(f'{k} {_shown(v)}' for k, v in example['row'].items())
    return f'a row only {example["side"]} the change: {row}'


def _shown(value: Any) -> str:
    if value is None:
        return 'null'
    if isinstance(value, float) and value.is_integer():
        return f'{int(value):,}'
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f'{value:,}'
    return str(value)


@dataclass
class Review:
    """What a change does to the meaning of the business's numbers, ranked by consequence."""

    base: str
    """The commit compared with, as given."""
    head: str
    """The commit compared, or ``working tree``."""
    changes: list[MeaningChange] = field(default_factory=list)
    """The metrics and terms whose meaning changes, most consequential first."""
    breaking: list[dict[str, Any]] = field(default_factory=list)
    """Removed columns something downstream still reads: ``relation``, ``column`` and ``breaks``."""
    notes: list[str] = field(default_factory=list)
    """What could not be read, and why."""
    warehouse: str | None = None
    """What the data effect ran on, once :func:`effects` ran it."""
    command: str = ''
    """The command that works out the data effect."""
    base_commit: str = field(default='', repr=False)
    """The commit ``base`` names."""
    head_commit: str | None = field(default=None, repr=False)
    """The commit ``head`` names, or None for the working tree."""
    diff: Diff | None = field(default=None, repr=False, compare=False)
    """The column-level comparison, as ``konstruct diff`` gives it."""

    @property
    def quiet(self) -> bool:
        """Whether there is nothing for a reviewer here: no meaning change and nothing breaking."""
        return not self.changes and not self.breaking

    def summary(self) -> str:
        count = len(self.changes)
        if not count:
            text = 'No business number changes meaning'
        elif count == 1:
            text = '1 business number changes meaning'
        else:
            text = f'{count} business numbers change meaning'
        departs = sum(1 for c in self.changes if c.departs)
        if departs:
            text += f', {departs} departing from {"an approved definition" if departs == 1 else "approved definitions"}'
        if self.breaking:
            text += f', and {len(self.breaking)} breaking change{"s" if len(self.breaking) != 1 else ""}'
        return text + '.'

    def to_dict(self) -> dict[str, Any]:
        return {
            'base': self.base,
            'head': self.head,
            'summary': self.summary(),
            'quiet': self.quiet,
            'changes': [c.to_dict() for c in self.changes],
            'breaking': self.breaking,
            'warehouse': self.warehouse,
            'command': self.command,
            'diff': (
                {'summary': self.diff.summary(), 'counts': self.diff.counts()}
                if self.diff is not None
                else None
            ),
            'notes': self.notes,
        }

    def markdown(self) -> str:
        """The review as markdown, for a pull request comment: one line when there is nothing for
        a reviewer, else the changes most consequential first, the rest collapsed."""
        detail = self.diff.summary() if self.diff is not None else ''
        if self.quiet:
            tail = '' if not detail or detail.startswith('No change') else f' {detail}'
            return f'**Konstruct:** no business number changes meaning.{tail}\n'
        lines = [f'### Konstruct: {self.summary()}', '']
        for item in self.breaking:
            readers = ', '.join(f'`{b}`' for b in item['breaks'])
            lines.append(
                f'- **Breaking:** `{item["relation"]}.{item["column"]}` is removed but {readers} still read it'
            )
        if self.breaking:
            lines.append('')
        shown = [c for c in self.changes if c.departs or c.moved is not False][:SHOWN]
        for change in shown:
            lines += [f'{change.label()}: {change.what()}.', '']
            lines += [f'- {_sentence(e)}' for e in change.english]
            sql = change.sql()
            if sql:
                lines.append(f'- SQL: {sql}')
            if change.definition is not None:
                lines.append(f'- Definition: {change.definition.sentence()}')
            lines.append(f'- Data: {_sentence(change.data(self.warehouse))}')
            readers = ', '.join(r.text() for r in change.readers)
            lines.append(
                f'- Read by: {readers}.'
                if readers
                else '- Read by: no dashboard or exposure reads what changed.'
            )
            lines.append('')
        rest = [c for c in self.changes if all(c is not s for s in shown)]
        if rest:
            names = ', '.join(c.name for c in rest)
            lines += [f'<details><summary>{len(rest)} more, ranked lower: {names}</summary>', '']
            for change in rest:
                data = change.data(self.warehouse) if change.effect is not None else None
                readers = f' Read by {", ".join(r.name for r in change.readers)}.' if change.readers else ''
                lines.append(
                    f'- {change.label()}: {change.what()}.{f" {_sentence(data)}" if data else ""}{readers}'
                )
            lines += ['', '</details>', '']
        if self.diff is not None and not detail.startswith('No change'):
            body = self.diff.markdown().split('\n', 1)[1].strip()
            lines += [
                f'<details><summary>Column-level changes: {detail}</summary>',
                '',
                body,
                '',
                '</details>',
                '',
            ]
        if self.notes:
            lines += [
                '<details><summary>Notes</summary>',
                '',
                *(f'- {n}' for n in self.notes),
                '',
                '</details>',
                '',
            ]
        if self.warehouse:
            lines.append(
                f'<sub>Meaning compared between `{self.base}` and `{self.head}` by Konstruct; the data effect ran on {self.warehouse}, read only.</sub>'
            )
        else:
            lines.append(
                f'<sub>Meaning compared between `{self.base}` and `{self.head}` by Konstruct. For the data effect, run `{self.command}`.</sub>'
            )
        return '\n'.join(lines) + '\n'

    def text(self, style: Any = None) -> str:
        """The result as the CLI prints it."""
        lines = [self.summary()]
        for item in self.breaking:
            lines.append(
                f'  breaking: {item["relation"]}.{item["column"]} is removed but {", ".join(item["breaks"])} still read it'
            )
        for change in self.changes:
            lines += ['', f'{change.label().replace("**", "")}: {change.what()}']
            lines += [f'  - {e}' for e in change.english]
            sql = change.sql()
            if sql:
                lines.append(f'  - SQL: {sql.replace("`", "")}')
            if change.definition is not None:
                lines.append(f'  - definition: {change.definition.sentence().replace("**", "")}')
            lines.append(f'  - data: {change.data(self.warehouse)}')
            if change.readers:
                lines.append(f'  - read by: {", ".join(r.text() for r in change.readers)}')
        if not self.warehouse and self.changes:
            lines += ['', f'For the data effect: {self.command}']
        if self.notes:
            lines += ['', 'Notes:', *(f'  - {n}' for n in self.notes)]
        return '\n'.join(lines)

    def __str__(self) -> str:
        return self.text()


def _sentence(text: str) -> str:
    text = text.strip()
    text = text[:1].upper() + text[1:]
    return text if text.endswith(('.', '?')) else text + '.'


# Building the review


def review(
    graph: Graph, root: Path, *, base: str | None = None, head: str | None = None, cache: bool = True
) -> Review:
    """The review of the change from ``base`` (default: the merge base with main) to ``head``
    (default: the working tree, whose meaning is read at HEAD), given the graph at the head.

    Raises:
        konstruct.analysis.diff.DiffError: The project is not in a git repository, a ref names no
            commit, or the project at either could not be built.
    """
    from konstruct.analysis.diff import default_base, diff, resolve_ref, run_git
    from konstruct.analysis.timeline import compare

    root = Path(root)
    base_ref = base or default_base(root)
    changed = diff(graph, root, base=base, head=head)
    world, notes = compare(root, base_ref, head or 'HEAD', graph=graph, cache=cache)
    if head is None and run_git(root, 'status', '--porcelain', '--untracked-files=no', '--', '.').strip():
        notes.append(
            'the meaning is compared at HEAD: commit the changes in the working tree to include them'
        )
    result = Review(
        base=changed.base,
        head='HEAD' if head is None else changed.head,
        breaking=[
            {'relation': label, 'column': c.column, 'breaks': c.breaks} for label, c in changed.breaking
        ],
        notes=notes,
        base_commit=resolve_ref(root, base_ref),
        head_commit=resolve_ref(root, head) if head else None,
        diff=changed,
    )
    has_seeds = any(n.kind == 'seed' and 'dbt' in n.origins for n in graph.relations())
    data = '--seeds' if has_seeds else '--warehouse FILE'
    result.command = f'konstruct verify --effect --base {result.base} {data}'
    altered = _altered(graph, changed.paths)
    dialect = graph.meta.get('dialect')
    for item in world:
        meaning = _meaning(graph, item, altered, dialect if isinstance(dialect, str) else None)
        if meaning is not None:
            result.changes.append(meaning)
    result.changes.sort(key=MeaningChange.rank)
    return result


def _altered(graph: Graph, paths: list[str]) -> dict[str, Node]:
    """The relations built by the files the change touches, by id."""
    touched = set(paths)
    return {
        n.id: n
        for n in graph.relations()
        if (n.path and n.path in touched) or str(n.attrs.get('sql_path') or '') in touched
    }


def _plain(sql: str) -> str:
    """``sql`` with each table named without the reading it was reached through."""
    return _READING.sub(r'\1', sql)


def _meaning(
    graph: Graph, change: WorldChange, altered: dict[str, Node], dialect: str | None
) -> MeaningChange | None:
    """``change`` as a change of meaning, or None when it is not one: not a metric, a metric
    added, or one whose changed facts say nothing of what it means."""
    from konstruct.analysis.explain import short_sql
    from konstruct.analysis.timeline import word
    from konstruct.semantics.world_facts import WorldChange

    facts = change.facts
    if change.kind != 'metric' or change.status == 'added':
        return None
    fields = [f for f in MEANING if f in change.fields]
    if change.status == 'removed':
        if facts.get('proposed'):
            return None  # a column removed, which the column-level review reports
    elif not fields:
        return None
    if (
        facts.get('proposed')
        and not (change.before or {}).get('formula')
        and not (change.after or {}).get('formula')
    ):
        return None  # a column Konstruct proposes as a metric that nothing in the SQL computes

    def short(text: str, condition: bool) -> str:
        return short_sql(graph, _plain(text), condition=condition)

    def simple(side: dict[str, Any] | None) -> dict[str, Any] | None:
        if side is None:
            return None
        found = dict(side)
        if found.get('formula'):
            found['formula'] = short(str(found['formula']), False)
        found['rows'] = list(dict.fromkeys(short(str(r), True) for r in side.get('rows') or []))
        return found

    before, after = simple(change.before), simple(change.after)
    plain = WorldChange(
        'metric',
        change.name,
        change.status,
        before,
        after,
        {f: ((before or {}).get(f), (after or {}).get(f)) for f in fields},
        change.renamed_from,
    )
    english = word(plain, dialect)
    if change.status != 'removed':
        english = [line for f in fields for line in plain.worded.get(f, [])] + plain.worded.get('note', [])
    old_rows, new_rows = (before or {}).get('rows') or [], (after or {}).get('rows') or []
    result = MeaningChange(
        name=change.name,
        status=change.status,
        fields=fields,
        renamed_from=change.renamed_from,
        source=facts.get('source'),
        proposed=bool(facts.get('proposed')),
        english=english,
        formula_before=(before or {}).get('formula'),
        formula_after=(after or {}).get('formula'),
        rows_removed=[r for r in old_rows if r not in new_rows],
        rows_added=[r for r in new_rows if r not in old_rows],
        columns=[str(c) for c in facts.get('columns') or []],
        definition=_definition(graph, change),
    )
    _measure(graph, result, altered)
    return result


def _definition(graph: Graph, change: WorldChange) -> Definition | None:
    from konstruct.semantics import definitions

    was, now = change.before or {}, change.after or {}
    facts = was or now
    if facts.get('source') != 'definitions':
        return None
    term = graph.nodes.get(f'term.{definitions.slug(change.name)}')
    attrs = term.attrs if term is not None else {}
    approved_before = was.get('status') == 'approved'
    reapproved = 'approved' in change.fields and now.get('status') == 'approved' and bool(now.get('approved'))
    return Definition(
        term=change.name,
        status=facts.get('status'),
        owner=facts.get('owner'),
        approved=(now.get('approved') if reapproved else was.get('approved')) or facts.get('approved'),
        text=(term.description if term is not None else None) or facts.get('definition'),
        exceptions=str(attrs['exceptions']) if attrs.get('exceptions') else None,
        departs=approved_before and not reapproved,
        reapproved=reapproved,
    )


def _measure(graph: Graph, result: MeaningChange, altered: dict[str, Node]) -> None:
    """Where ``result``'s data effect is measured, and the exposures reading what the change
    alters that read it."""
    from konstruct.analysis.history import Commit
    from konstruct.analysis.query import QueryError, impact, resolve_one
    from konstruct.analysis.release_notes import Change

    own: list[Node] = []
    upstream: list[Node] = []
    readers: dict[str, Reader] = {}
    for label in sorted(result.columns):
        try:
            column = resolve_one(graph, label)
        except QueryError:
            continue
        parent = graph.parent_of(column) if column.kind == 'column' else None
        reached: list[Node | None] = [parent]
        for step in graph.trace(column):
            node = step.node
            reached.append(graph.parent_of(node) if node.kind == 'column' else node)
        unique = {r.id: r for r in reached if r is not None}
        touched = [n for n in unique.values() if n.id in altered]
        if not touched:
            continue
        if parent is not None and parent.id in altered:
            own.append(column)
        upstream += [n for n in touched if parent is None or n.id != parent.id]
        walk = impact(graph, column.id)
        # A dbt exposure reads a whole model, so the exposures fed by each relation reached count
        # as well as those reading the columns themselves (Looker and Power BI fields).
        downstream: list[Node | None] = [parent]
        for item in [*walk.columns, *walk.relations]:
            reached_node = graph.nodes.get(item.id)
            downstream.append(
                graph.parent_of(reached_node)
                if reached_node is not None and reached_node.kind == 'column'
                else reached_node
            )
        found: list[Node | None] = [graph.nodes.get(item.id) for item in walk.exposures]
        found += [
            graph.nodes.get(e.target)
            for relation in downstream
            if relation is not None
            for e in graph.out_edges(relation.id, 'feeds')
        ]
        for exposure in found:
            if exposure is not None and exposure.kind == 'exposure' and exposure.id not in readers:
                readers[exposure.id] = _reader(graph, exposure)
    result.readers = sorted(readers.values(), key=lambda r: r.name.lower())
    commit = Commit('', '', '', '')
    if own:
        column = own[0]
        relation = graph.parent_of(column)
        assert relation is not None
        result.measured_at = graph.label(column)
        result.target = Change(
            commit=commit,
            path=_path(relation),
            kind='formula',
            status='changed',
            relation=graph.label(relation),
            column=graph.label(column),
            node_id=column.id,
        )
    elif upstream:
        relation = upstream[0]
        result.measured_at = graph.label(relation)
        result.target = Change(
            commit=commit,
            path=_path(relation),
            kind='rows',
            status='changed',
            relation=graph.label(relation),
            node_id=relation.id,
        )


def _path(relation: Node) -> str:
    return str(relation.attrs.get('sql_path') or relation.path or '')


def _reader(graph: Graph, node: Node) -> Reader:
    tool = next(
        (_TOOLS[o] for o in node.origins if o in _TOOLS), node.origins[0] if node.origins else 'exposure'
    )
    owner = node.attrs.get('owner')
    if isinstance(owner, dict):
        owner = owner.get('name') or owner.get('email')
    kind = node.attrs.get('type')
    return Reader(
        name=str(node.attrs.get('label') or graph.label(node)),
        tool=str(tool),
        type=str(kind) if kind else None,
        owner=str(owner) if owner else None,
    )


# The data effect


def effects(
    result: Review,
    graph: Graph,
    root: Path,
    warehouse: str | Path | Engine,
    *,
    max_rows: int = 1_000_000,
    ontology: Ontology | None = None,
) -> Review:
    """``result`` with the data effect of each change worked out by ``konstruct verify --effect``
    (:func:`konstruct.analysis.effect.effects`): its measured relation run as its file is at the
    base and at the head on the same data. Reads the warehouse and never writes to it; with nothing
    to measure, no engine is opened. The changes are ranked again with what the data showed."""
    from konstruct.analysis.effect import effects as run
    from konstruct.analysis.release_notes import ReleaseNotes

    measured = [c for c in result.changes if c.target is not None]
    if not measured:
        return result
    notes = ReleaseNotes(
        since=result.base, until=result.head, changes=[c.target for c in measured if c.target]
    )
    between = (result.base_commit, result.head_commit)
    run(graph, root, notes, warehouse, max_rows=max_rows, ontology=ontology, between=between)
    result.warehouse = result.warehouse or notes.warehouse
    for change in measured:
        change.effect = change.target.effect if change.target is not None else None
    result.changes.sort(key=MeaningChange.rank)
    return result

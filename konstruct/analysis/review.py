"""`konstruct review`: what a pull request does to the meaning of the business's numbers.

A reviewer of a change to a data stack needs to know first whether a number the business reads
now means something else, and only then which columns changed. This module compares the world
(:mod:`konstruct.semantics.world`) at the base with the world at the head, as
:func:`konstruct.analysis.timeline.compare` builds it from each commit's own files, and keeps each
metric or business term whose meaning changed: its composed formula, the rows it is computed over
(the joins, filters and grouping on the way to its sources), its required filters, its
definition, grain, columns, unit or currency. For each it gives:

* the change in plain words for the people who read the number
  (:class:`konstruct.analysis.english.Plain`), and as SQL;
* the definition, when one is written, and whether the change departs from an approved one (the
  term was approved before the change, and the change gives it a new meaning without a new
  approval);
* the dashboards and other exposures (dbt exposures, Looker views, Power BI tables) downstream of
  what the change alters that read it;
* the files of the change on its way: the models it is computed from, through their columns or
  through the filters and joins of their rows, that the change alters.

The changes are ranked by consequence: an approved definition departed from first, then a change
the data shows moving values, then one with readers, then one with a written definition, then by
how much the data moved. The review reads git, the files and the graph, and runs no SQL;
``konstruct verify --effect --base REF`` adds the data effect. On the project's seeds
(:func:`seed_effects`), the number's own model is built at the base and at the head with every
model on its way, so the effect includes every change on the way. On a warehouse
(:func:`effects`), the warehouse holds the models upstream as they are now, so the nearest altered
model is run at both, and an altered model further upstream is named as not included.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Any

from konstruct.core.graph import Graph, Node

if TYPE_CHECKING:
    from collections.abc import Collection

    from konstruct.analysis.diff import Diff
    from konstruct.analysis.effect import Effect
    from konstruct.analysis.gate import Gate
    from konstruct.analysis.release_notes import Change
    from konstruct.analysis.verify import Engine
    from konstruct.semantics.ontology import Ontology
    from konstruct.semantics.world_facts import WorldChange

__all__ = ['SEEDS', 'Definition', 'MeaningChange', 'Reader', 'Review', 'effects', 'review', 'seed_effects']

MEANING = ('formula', 'rows', 'filters', 'definition', 'grain', 'columns', 'unit', 'currency')
"""The facts of a metric that say what it means; a change to its status, owner, trust or evidence
alone is not a change of meaning."""
SHOWN = 3
"""How many changes the markdown shows in full; the rest are listed in one line each, collapsed."""
LISTED = 5
"""How many numbers the comment lists one by one, those shown in full among them; past it, the
rest are listed by model, collapsed, so that a reviewer reads a short list."""
NAMED = 3
"""How many numbers the first line names when the project declares none: those whose kind of
change is most often a real one (:meth:`MeaningChange.certainty`)."""
TITLE = 320
"""The most characters of the numbers the first line names; it names fewer rather than more."""
BRIEF = 90
"""The most characters of SQL that the first line and the list show of a change; longer SQL is
not shown there, and never cut."""
HEADLINE = 160
"""The most characters of what the first line says a change does to its number."""
SENTENCE = 400
"""The most characters of one sentence or piece of SQL in the detail; longer ones are left out,
never cut."""
LIMIT = 60_000
"""The most characters :meth:`Review.markdown` gives: a pull request comment holds 65,536."""
COMMENT = 10_000
"""The most characters :meth:`Review.comment` gives: what a reviewer reads in a pull request."""
"""The most characters of the markdown, below the 65,536 a GitHub comment holds."""
SEEDS = "the repository's sample data (dbt seeds, not production)"
"""What the data effect ran on when it ran on the seeds."""
_READING = re.compile(r'"([A-Za-z_][\w$]*)#\([^"]*\)"')
"""A table named with the reading it was reached through (``"raw_orders#(stg_orders#1/1)"``)."""
_LABEL = re.compile(r'(["`]?)([A-Za-z_][\w$]*)#(?=[\d(])(?:\d+(?:/\d+)*)?(?:\([^()"`]*\))*\1')
"""A table named with any reading of it, quoted or not (``"orders#(stg_orders#1/1)"``,
``orders#1/2``): how Konstruct tells readings apart, which a reader is not shown."""
WITHOUT_NULLS = 'the two are equal on every input where no value is missing and every group has rows'
"""What the review adds to a new formula equal to the old one but for missing values and empty
groups (``COUNT(*) FILTER (WHERE p)`` and ``SUM(CASE WHEN p THEN 1 ELSE 0 END)``)."""
UPSTREAM = (
    'its formula changes upstream of what is shown: the formula is too long to compose in full, and '
    'the part shown reads alike at both sides'
)
"""What the review says of a number whose formula changes past where its composed text stops."""
_TOOLS = {'dbt': 'dbt', 'looker': 'Looker', 'powerbi': 'Power BI'}
_FILTERS = ('WHERE', 'HAVING', 'QUALIFY')
_CONFIG = ('MATERIALIZED', 'UNIQUE KEY', 'INCREMENTAL STRATEGY')
"""What the lockfile records of how dbt materialises a model, which is not row logic."""
_BARE = re.compile(r'^[\w$`"]+(?:\.[\w$`"]+)*$')
"""SQL that is a column and nothing more, which passes that column on."""
_NUMBERED = re.compile(r'([`"])([A-Za-z_][\w$]*)#[^`"]*\1')
"""A relation named by the reading of it a query makes (``"orders#1/2"``)."""
_FALLBACK = {
    'formula': 'has a new formula',
    'rows': 'is computed over other rows',
    'filters': 'has new required filters',
    'definition': 'has a new definition',
    'grain': 'has a new grain',
    'columns': 'is held in other columns',
    'unit': 'has a new unit',
    'currency': 'has a new currency',
}
"""What a change to each fact does to a number, as a title says it, where nothing more is known."""


_LINK = re.compile(r'\b(https?|ftp)://|\b(www)\.', re.IGNORECASE)
"""What GitHub links by itself in prose: a URL or a host that starts with ``www.``."""


def prose(value: Any) -> str:
    """``value`` as prose in markdown that a repository or the data wrote: on one line, whatever
    line breaks it holds (a carriage return ends a line in markdown too), and with no mention,
    link, image or HTML it holds read as markdown, nor a URL linked."""
    one_line = ' '.join(str(value).split())
    defanged = _LINK.sub(lambda m: f'{m[1]}[:]//' if m[1] else f'{m[2]}[.]', one_line)
    return (
        defanged.replace('\\', '\\\\')
        .replace('&', '&amp;')
        .replace('<', '&lt;')
        .replace('>', '&gt;')
        .replace('@', '&#64;')
        .replace('[', '\\[')
        .replace(']', '\\]')
    )


def code(value: Any) -> str:
    """``value`` as a markdown code span, whatever backticks it holds."""
    shown = ' '.join(str(value).split())
    run = max((len(m) for m in re.findall(r'`+', shown)), default=0)
    fence = '`' * (run + 1)
    pad = ' ' if shown.startswith('`') or shown.endswith('`') or run else ''
    return f'{fence}{pad}{shown}{pad}{fence}'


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
        parts = [] if self.tool == 'dbt' else [self.tool]
        if self.owner:
            parts.append(f'owner: {self.owner}')
        return f'{self.name} ({", ".join(parts)})' if parts else self.name


@dataclass
class Definition:
    """The written definition of a business term, and how the change stands to it."""

    term: str
    """The term's name."""
    status: str | None
    """Its status at the base (or at the head, for a term the change adds)."""
    owner: str | None
    """Its owner, with their role where it is written (``Priya Shah (Head of Finance)``)."""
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

    @property
    def who(self) -> str:
        """The owner, their role after a comma."""
        owner = self.owner or 'its owner'
        return re.sub(r'\s*\((.+)\)$', r', \1', owner)

    @property
    def person(self) -> str:
        """The owner without their role."""
        return re.sub(r'\s*\(.+\)$', '', self.owner or 'its owner')

    def line(self) -> str:
        """The definition and what the change asks of its owner, as markdown."""
        quoted = self.exceptions or self.text
        says = f' says "{prose(quoted)}"' if quoted else ''
        end = '' if str(quoted or '').rstrip().endswith(('.', '!', '?')) else '.'
        when = _day(self.approved)
        if self.departs:
            return (
                f'**Sign-off needed:** the approved definition ({prose(self.who)}, {when}){says}{end} This '
                f'change alters what it computes since that approval, so {prose(self.person)} needs to '
                'approve it again, or the definition must be updated.'
            )
        if self.reapproved:
            return f'**Signed off:** approved again in this change ({prose(self.who)}, {when}).'
        status = self.status or 'no status'
        return f'**Definition:**{says or " none written"} ({prose(status)}, not approved).'


def _day(value: str | None) -> str:
    try:
        return date.fromisoformat(str(value)).strftime('%-d %b %Y')
    except ValueError:
        return str(value or 'no date')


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
    term: bool = False
    """Whether the project declares it itself: a business term of ``definitions.yml`` or a
    vocabulary, a metric of dbt's semantic layer, or a measure of a Looker or Power BI model; not a
    proposal of Konstruct's, nor a term an ontology pack binds by the names of tables."""
    english: list[str] = field(default_factory=list)
    """The change in plain English, composed down to source columns, as the timeline words it."""
    plain: list[str] = field(default_factory=list)
    """The change in the words of the people who read the number (``no longer leaves out payments
    on orders whose status is 'returned'``)."""
    headline: str = ''
    """What the change does to the number, as a title says it (``now includes orders whose status
    is 'returned'``)."""
    formula_before: str | None = None
    """The composed formula at the base, as SQL with tables by their business names."""
    formula_after: str | None = None
    """At the head."""
    rows_removed: list[str] = field(default_factory=list)
    """Conditions on the rows it is computed over, only at the base, as SQL."""
    rows_added: list[str] = field(default_factory=list)
    """Only at the head."""
    rows_moved: list[str] = field(default_factory=list)
    """Conditions at both sides that the change applies in another model."""
    columns: list[str] = field(default_factory=list)
    """The columns that hold it."""
    unit: str = ''
    """What its values count, as its total is written (``AUD``), when its definition says."""
    definition: Definition | None = None
    """Its written definition, when it has one."""
    readers: list[Reader] = field(default_factory=list)
    """The exposures downstream of what the change alters that read it."""
    files: list[str] = field(default_factory=list)
    """The files of the change on its way: those that build the models it is computed from that
    the change alters."""
    measured_at: str | None = None
    """The column or relation its data effect is measured at."""
    missing: list[str] = field(default_factory=list)
    """Models the change alters on its way that its data effect does not include."""
    effect: Effect | None = None
    """What the change does on the data, once the data effect ran."""
    target: Change | None = field(default=None, repr=False, compare=False)
    """The change :mod:`konstruct.analysis.effect` runs to measure it on a warehouse."""
    column_id: str | None = field(default=None, repr=False, compare=False)
    """Its column whose relation is built at both sides on the seeds."""
    traced: bool = field(default=False, repr=False, compare=False)
    """Whether a column that holds it is in the graph, so the models on its way are known."""
    direct: bool = field(default=False, repr=False, compare=False)
    """Whether the change alters the model that computes it, not only models on its way."""
    cast_only: bool = field(default=False, repr=False, compare=False)
    """Whether its formula changes only in what it casts its values to."""
    part: tuple[str, str] | None = field(default=None, repr=False, compare=False)
    """The smallest part of its formula that changed, as SQL at the base and at the head."""

    @property
    def departs(self) -> bool:
        """Whether the change departs from an approved definition."""
        return self.definition is not None and self.definition.departs

    @property
    def declared(self) -> bool:
        """Whether the project declares the number, so the review can say it changes meaning: a
        term it binds, a definition it writes, a metric of its semantic layer, or a number a
        dashboard reads (an exposure, a Looker field or a Power BI measure) that is not Konstruct's
        own proposal. A proposal is never declared, though a dashboard reads its model: the
        dashboard is shown on it and ranks it, but reading a model is not declaring its columns."""
        return self.term or self.definition is not None or (bool(self.readers) and not self.proposed)

    @property
    def moved(self) -> bool | None:
        """Whether the data shows values moving; None before it is run, when it could not be, or
        when it leaves out a change on the way, so nothing it shows clears the number."""
        if self.effect is None or self.effect.skipped or self.missing:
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
        rows = max(effect.rows_before or 0, effect.rows_after or 0, 1)
        shares = [
            ((effect.gained or 0) + (effect.lost or 0)) / rows,
            abs((effect.rows_after or 0) - (effect.rows_before or 0)) / rows,
        ]
        for column in effect.columns:
            if column.matched:
                shares.append((column.changed or 0) / column.matched)
            if column.total_before and column.total_after is not None:
                shares.append(abs(column.total_after - column.total_before) / abs(column.total_before))
        return max(shares)

    @property
    def counted(self) -> bool:
        """Whether it counts as a number whose meaning changes: not a proposal of Konstruct's that
        nobody defined and the data shows not moving."""
        return not (self.proposed and self.definition is None and self.moved is False)

    def rank(self) -> tuple[Any, ...]:
        """The order of consequence, as a sort key: smaller first. Among numbers alike in all
        else, a kind of change that is more often a real one comes first."""
        moved = {True: 0, None: 1, False: 2}[self.moved]
        governed = self.definition is not None and self.definition.status in ('approved', 'agreed')
        return (
            not self.departs,
            not self.declared,
            moved,
            not self.readers,
            not governed,
            self.proposed,
            self.certainty(),
            not self.direct,
            -self.size,
            self.name,
        )

    def certainty(self) -> int:
        """How often a change of this kind is a real change of the number's meaning, as a rank,
        smaller first: ``0`` a filter added or removed with no join or grouping changed beside it,
        ``1`` a formula changed other than in its casts, ``2`` any other change of its rows (a
        join, a grouping, or a filter beside them), ``3`` a formula changed only in its casts, or
        a condition moved to another model. On the public dbt pull requests the review was
        measured on, the first two were real changes about nine times in ten and eight in ten,
        the third about half the time, and the last almost never."""
        conditions = [*self.rows_added, *self.rows_removed]
        filters = [c for c in conditions if _condition(c) == 'filter']
        if self.rows_moved:
            return 3
        if filters:
            return 0 if len(filters) == len(conditions) else 2
        if 'formula' in self.fields and self.formula_before != self.formula_after:
            return 3 if self.cast_only else 1
        return 2

    @property
    def short(self) -> str:
        """Its name in a few words: for a number Konstruct proposes, without the grain and the
        relation its name gives (``gross profit`` for ``gross profit by day (daily_sales)``)."""
        if not self.proposed:
            return self.name
        found = re.sub(r'\s*\([^()]*\)$', '', self.name).split(' by ', 1)[0].strip()
        return found or self.name

    @property
    def model(self) -> str:
        """The relation of the first column that holds it, or nothing."""
        return self.columns[0].rpartition('.')[0] if self.columns else ''

    def brief(self) -> str:
        """What the change does to the number in a few words, as markdown, for the first line and
        the list: a filter as the condition the rows now need or no longer need, a formula in
        words when they are short and plain, or as SQL, whole or by the part of it that changed,
        and otherwise what kind of change it is. SQL is shown whole or not at all."""
        found = self._filtered()
        if found is not None:
            return found
        if 'formula' in self.fields and self.formula_before and self.formula_after:
            if self.formula_before != self.formula_after:
                plain = self.headline.startswith('is now ') and '`' not in self.headline
                if plain and _fits(self.headline, HEADLINE) and not _nested(self.headline):
                    return prose(self.headline)
                before, after = (
                    _short(_unlabelled(f), BRIEF) for f in (self.formula_before, self.formula_after)
                )
                if before is not None and after is not None and _fits(before + after, BRIEF):
                    return f'is now {code(after)} (was {code(before)})'
            if self.part is not None and _fits(self.part[0] + self.part[1], BRIEF):
                return f'its formula has {code(self.part[1])} where it had {code(self.part[0])}'
        if self.headline and _fits(self.headline, HEADLINE) and not _nested(self.headline):
            return prose(self.headline)
        return ' and '.join(_FALLBACK[f] for f in self.fields or ['definition'])

    def _filtered(self) -> str | None:
        """The filter the change adds or removes, as :meth:`brief` says it, or None for none."""
        added = [c for c in self.rows_added if _condition(c) == 'filter']
        removed = [c for c in self.rows_removed if _condition(c) == 'filter']
        if not added and not removed:
            return None
        new, old = (_short(_unlabelled(_bare(c[0])), BRIEF) if c else None for c in (added, removed))
        shown = 1
        if len(added) == 1 and len(removed) == 1 and new is not None and old is not None:
            found, shown = f'rows now need {code(new)} (was {code(old)})', 2
        elif new is not None:
            found = f'rows now need {code(new)}'
        elif not added and old is not None:
            found = f'rows no longer need {code(old)}'
        elif self.headline.startswith(('now keeps only', 'now leaves out', 'now includes')) and _fits(
            self.headline, HEADLINE
        ):
            found = prose(self.headline)
        else:
            text = (added or removed)[0]
            clause = text.partition(': ')[0].partition(' BEFORE ')[0]
            found = (
                f'rows now need a new {clause} condition'
                if added
                else f'rows no longer need a {clause} condition'
            )
        more = len(added) + len(removed) - shown
        return found + (f', and {more} more filter{"s" if more != 1 else ""} change' if more > 0 else '')

    def kind(self) -> str:
        """What kind of number it is, for a reader."""
        if self.definition is not None:
            return f'{self.definition.status or "no status"}, owner {self.definition.person}'
        if self.proposed:
            return 'proposed by Konstruct from the SQL'
        return f'from {self.source}' if self.source else 'a metric'

    def what(self) -> str:
        """What changed, in a few words."""
        if self.status == 'removed':
            return 'it is no longer found'
        words = {
            'formula': 'the formula',
            'rows': 'the rows it is computed over',
            'filters': 'its required filters',
            'definition': 'its definition',
            'grain': 'its grain',
            'columns': 'the columns that hold it',
            'unit': 'its unit',
            'currency': 'its currency',
        }
        parts = [words[f] for f in self.fields]
        found = ' and '.join(parts) + (' changed' if parts else '')
        if self.status == 'renamed':
            renamed = f'renamed from {self.renamed_from!r}'
            found = f'{renamed}; {found}' if found else renamed
        return found

    def change(self) -> str:
        """The change as SQL and where it is, as markdown; a piece of SQL too long to show whole
        is left out, never cut."""
        where = f'in {", ".join(code(f) for f in self.files)}, ' if self.files else ''

        def condition(text: str, done: str) -> str:
            shown = _short(_unlabelled(_bare(text)))
            kind = _condition(text)
            return (
                f'the {kind} {code(shown)} {done}'
                if shown is not None
                else f'a {kind} too long to show here {done}'
            )

        parts = [condition(c, 'was removed') for c in self.rows_removed]
        parts += [condition(c, 'was added') for c in self.rows_added]
        parts += [condition(c, 'moved to another model') for c in self.rows_moved]
        before, after = (
            _short(_unlabelled(f)) if f else 'none' for f in (self.formula_before, self.formula_after)
        )
        explain = code(f'konstruct explain {self.columns[0]}') if self.columns else code('konstruct explain')
        formula = ''
        if 'formula' in self.fields and self.formula_before == self.formula_after:
            formula = (
                f'The formula changes upstream of {code(after)}.'
                if after is not None
                else f'The formula changes upstream of what {explain} shows.'
            )
        elif 'formula' in self.fields:
            formula = (
                f'The formula changed from {code(before)} to {code(after)}.'
                if before is not None and after is not None
                else f'The formula changed; it is too long to show here, and {explain} shows it.'
            )
        elif self.formula_after and after is not None:
            formula = f'The formula {code(after)} is unchanged.'
        said = (where + '; '.join(parts)) if parts else where.rstrip(', ')
        if said:
            said = said[:1].upper() + said[1:] + '.'
        return ' '.join(p for p in (said, formula) if p)

    def movement(self) -> str | None:
        """Which way the data moved the number, in a few words, once its data effect ran."""
        effect = self.effect
        if effect is None or effect.skipped or self.moved is not True:
            return None
        name = (self.measured_at or '').rsplit('.', 1)[-1].lower()
        column = next((c for c in effect.columns if c.column == name), None)
        if (
            column is not None
            and column.total_before is not None
            and column.total_after is not None
            and column.total_before != column.total_after
        ):
            before, after = column.total_before, column.total_after
            direction = 'rises' if after > before else 'falls'
            share = f' by {abs(after - before) / abs(before) * 100:.1f}%,' if before else ''
            unit = f' {self.unit}' if self.unit else ''
            return f'its total {direction}{share} from {_number(before)} to {_number(after)}{unit}'
        if column is not None and column.changed:
            noun = prose(_nouns(effect.key)[0])
            return f'{column.changed:,} of {column.matched or 0:,} {noun} get a new value'
        if effect.rows_before != effect.rows_after:
            return f'its rows go from {effect.rows_before or 0:,} to {effect.rows_after or 0:,}'
        return None

    def data(self, where: str | None, command: str) -> str:
        """The data effect in a sentence, as markdown, or what would work it out."""
        if self.effect is None:
            if self.target is None and self.column_id is None:
                return '**Effect on the data:** not measured: no model the change alters is on its way.'
            return f'**Effect on the data:** not worked out here; {code(command)} works it out.'
        label = f'**Effect on {prose(where or "the data")}:**'
        effect = self.effect
        if effect.skipped:
            return f'{label} could not be worked out: {prose(effect.skipped)}.'
        noun, one = (prose(n) for n in _nouns(effect.key))
        name = (self.measured_at or '').rsplit('.', 1)[-1].lower()
        column = next((c for c in effect.columns if c.column == name), None)
        shown = [column] if column is not None else [c for c in effect.columns if c.moved]
        parts = []
        if effect.rows_before != effect.rows_after and not effect.key:
            parts.append(f'the {noun} go from {effect.rows_before:,} to {effect.rows_after:,}')
        for item in shown:
            subject = 'the total' if item is column else f'the total of {code(item.column)}'
            if item.total_before is not None and item.total_after is not None:
                parts.append(f'{subject} {_moved(item.total_before, item.total_after, self.unit)}')
            if item.matched is not None:
                parts.append(
                    f'{item.changed:,} of {item.matched:,} {noun} get a new value'
                    if item.changed
                    else f'no {one} gets a new value'
                )
            elif item.only_before or item.only_after:
                parts.append(
                    f'{item.only_before:,} values are only before and {item.only_after:,} only after'
                )
        if effect.gained:
            parts.append(f'{effect.gained:,} {noun} are new')
        if effect.lost:
            parts.append(f'{effect.lost:,} {noun} are gone')
        if (effect.only_before or effect.only_after) and effect.every_column:
            parts.append(f'{effect.only_before:,} rows are only before and {effect.only_after:,} only after')
        if not parts or self.moved is False:
            parts = parts or ['no value changes']
        sentence = ', and '.join([', '.join(parts[:-1]), parts[-1]] if len(parts) > 1 else parts)
        found = f'{label} {sentence}'
        if self.target is not None and self.measured_at and self.column_id is None:
            found += f' (measured at {code(self.measured_at)})'
        found += '.'
        example = _example(effect.example, one)
        if example:
            found += f' For example, {example}.'
        if self.missing:
            found += (
                f' This does not include the change to {", ".join(code(m) for m in self.missing)} upstream: '
                'the data holds those as they are now, so the number is not cleared.'
            )
        return found

    def to_dict(self) -> dict[str, Any]:
        return {
            'name': self.name,
            'status': self.status,
            'what': self.what(),
            'headline': self.headline,
            'fields': self.fields,
            'renamed_from': self.renamed_from,
            'source': self.source,
            'proposed': self.proposed,
            'declared': self.declared,
            'english': self.english,
            'plain': self.plain,
            'formula_before': self.formula_before,
            'formula_after': self.formula_after,
            'rows_removed': self.rows_removed,
            'rows_added': self.rows_added,
            'rows_moved': self.rows_moved,
            'columns': self.columns,
            'unit': self.unit,
            'definition': self.definition.to_dict() if self.definition is not None else None,
            'departs': self.departs,
            'readers': [r.to_dict() for r in self.readers],
            'files': self.files,
            'measured_at': self.measured_at,
            'missing': self.missing,
            'effect': self.effect.to_dict() if self.effect is not None else None,
        }


_SUBQUERY = re.compile(r'\(\s*SELECT\b', re.IGNORECASE)


def _short(text: str, limit: int = SENTENCE) -> str | None:
    """``text`` with each subquery in it as ``(SELECT ...)``, or None when that is still longer
    than ``limit`` characters: the detail says what changed, not every step of it, and shows a
    piece of SQL whole or not at all."""
    found = str(text)
    start = 0
    while (match := _SUBQUERY.search(found, start)) is not None:
        depth, end = 0, None
        for at in range(match.start(), len(found)):
            depth += {'(': 1, ')': -1}.get(found[at], 0)
            if depth == 0:
                end = at
                break
        if end is None:
            break
        found = f'{found[: match.start()]}(SELECT ...){found[end + 1 :]}'
        start = match.start() + len('(SELECT ...)')
    return found if len(found) <= limit else None


def _fits(text: str, limit: int) -> bool:
    return _short(text, limit) is not None


def _nested(words: str) -> bool:
    """Whether ``words`` nest more deeply than a reader follows: brackets inside brackets past
    :data:`konstruct.analysis.english.FORMULA_DEPTH`, outside code and quotes."""
    from konstruct.analysis.english import nesting

    return nesting(words)


def _condition(text: str) -> str:
    label = text.partition(': ')[0].partition(' BEFORE ')[0]
    if label in _FILTERS or label.endswith(' JOIN WHERE'):
        return 'filter'
    if label.endswith('JOIN ON'):
        return 'join'
    if label == 'GROUP BY':
        return 'grouping'
    return 'condition'


def _bare(text: str) -> str:
    return text.partition(': ')[2] or text


def _nouns(key: list[str]) -> tuple[str, str]:
    """What a key counts, plural and singular: ``customer_id`` counts customers."""
    if len(key) != 1:
        return 'rows', 'row'
    one = re.sub(r'(_id|_key|_code|id)$', '', key[0].lower()).replace('_', ' ').strip() or 'row'
    many = f'{one[:-1]}ies' if one.endswith('y') and one[-2:-1] not in 'aeiou' else f'{one}s'
    return many, one


def _moved(before: float, after: float, unit: str) -> str:
    suffix = f' {unit}' if unit else ''
    if before == after:
        return f'is {_number(before)}{suffix} in both'
    direction = 'rises' if after > before else 'falls'
    share = f' ({(after - before) / abs(before) * 100:+.1f}%)' if before else ''
    return f'{direction} from {_number(before)} to {_number(after)}{suffix}{share}'


def _number(value: float) -> str:
    return f'{int(value):,}' if float(value).is_integer() else f'{value:,.2f}'


def _example(example: dict[str, Any] | None, one: str) -> str | None:
    if not example:
        return None
    if 'key' in example:
        keys = list(example['key'].values())
        key = (
            f'{one} {prose(keys[0])}'
            if len(keys) == 1
            else ', '.join(f'{k} {prose(v)}' for k, v in example['key'].items())
        )
        before, after = example['before'], example['after']
        if before is None and after is None:
            return None
        if before is None:
            return f'{key} is new, at {_shown(after)}'
        if after is None:
            return f'{key} is gone (it was {_shown(before)})'
        return f'{key} goes from {_shown(before)} to {_shown(after)}'
    row = ', '.join(f'{prose(k)} {_shown(v)}' for k, v in example['row'].items())
    return f'a row only {example["side"]} the change has {row}'


def _shown(value: Any) -> str:
    if value is None:
        return 'no value'
    if isinstance(value, float) and value.is_integer():
        return f'{int(value):,}'
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f'{value:,}'
    return code(value)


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
    unread: list[str] = field(default_factory=list)
    """The dbt projects whose models could not be read, as their ``target/manifest.json`` is not
    there: no number they compute was checked."""
    notes: list[str] = field(default_factory=list)
    """What could not be read, and why."""
    unreadable: list[dict[str, Any]] = field(default_factory=list)
    """The models the change alters whose file Konstruct could not read at a side, so none of their
    numbers was checked: ``path``, ``relation``, ``side`` (``base``, ``head`` or ``base and head``)
    and ``reason``."""
    unchecked: list[str] = field(default_factory=list)
    """The numbers Konstruct proposed at the base that it no longer proposes at the head though
    their column is still there (a measure the change adds over it now holds it), so they were not
    compared: no all clear while any is."""
    warehouse: str | None = None
    """What the data effect ran on, once it ran."""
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
        """Whether there is nothing for a reviewer here: no number changes meaning, nothing breaks,
        every model, and every model the change alters, was read, and every number was compared."""
        return (
            not self.changes
            and not self.breaking
            and not self.unread
            and not self.unreadable
            and not self.unchecked
        )

    @property
    def declared(self) -> list[MeaningChange]:
        """The numbers the project declares whose meaning changes (:attr:`MeaningChange.declared`),
        most consequential first: what the first line and the first section are about."""
        return [c for c in self.changes if c.counted and c.declared]

    @property
    def inferred(self) -> list[MeaningChange]:
        """The numbers Konstruct proposes from the SQL that may change meaning, which a reviewer
        checks one by one."""
        return [c for c in self.changes if c.counted and not c.declared]

    def summary(self) -> str:
        declared, inferred = self.declared, self.inferred
        if declared:
            found = f'{len(declared)} business number{"s" if len(declared) != 1 else ""} change{"" if len(declared) != 1 else "s"} meaning'
        elif inferred:
            found = f'{_computed(len(inferred), [])} may change meaning'
        else:
            found = 'No business number changes meaning'
        departs = sum(1 for c in declared if c.departs)
        if departs:
            found += f', {departs} departing from {"an approved definition" if departs == 1 else "approved definitions"}'
        if inferred and declared:
            found += f'; {_computed(len(inferred), declared)} may change meaning'
        if self.breaking:
            found += f', and {len(self.breaking)} breaking change{"s" if len(self.breaking) != 1 else ""}'
        if self.unread:
            found += '; the dbt models could not be read'
        if self.unreadable:
            found += f'; {_models(len(self.unreadable))} could not be read'
        if self.unchecked:
            found += f'; {len(self.unchecked)} proposed number{"s" if len(self.unchecked) != 1 else ""} could not be compared'
        return found + '.'

    def to_dict(self) -> dict[str, Any]:
        return {
            'base': self.base,
            'head': self.head,
            'summary': self.summary(),
            'quiet': self.quiet,
            'changes': [c.to_dict() for c in self.changes],
            'breaking': self.breaking,
            'unread': self.unread,
            'unreadable': self.unreadable,
            'unchecked': self.unchecked,
            'warehouse': self.warehouse,
            'command': self.command,
            'diff': (
                {'summary': self.diff.summary(), 'counts': self.diff.counts()}
                if self.diff is not None
                else None
            ),
            'notes': self.notes,
        }

    def _unread(self) -> str:
        return (
            f'the dbt models could not be read (none in {", ".join(code(p) for p in self.unread)}, which has no target/manifest.json), '
            'so business numbers were not checked'
        )

    def title(self) -> str:
        """The first line: the most consequential number the project declares, which way it moved
        and whether it departs from its definition. With none declared, up to :data:`NAMED`
        numbers computed in the SQL whose kind of change is most often a real one, each with what
        the change does to it, then how many more may change; first, the models that could not be
        read, and never an all clear while one could not."""
        declared, inferred = self.declared, self.inferred
        breaking = len(self.breaking)
        broken = f'{breaking} breaking change{"s" if breaking != 1 else ""}' if breaking else ''
        if not declared:
            if self.unread:
                found = self._unread()
                return found[:1].upper() + found[1:]
            parts = []
            if self.unreadable:
                count = len(self.unreadable)
                parts.append(
                    f'{_models(count)} could not be read, so {"its" if count == 1 else "their"} numbers '
                    'were not checked'
                )
            named = self._named(inferred)
            parts += [f'{prose(c.short)}: {c.brief()}' for c in named]
            more = len(inferred) - len(named)
            if more:
                parts.append(
                    f'{more} {"more " if named else ""}number{"s" if more != 1 else ""} computed in the SQL '
                    'may change meaning (check each)'
                )
            if broken:
                parts.append(broken)
            if self.unchecked:
                count = len(self.unchecked)
                parts.append(
                    f'{count} more proposed number{"s were" if count != 1 else " was"} not compared'
                    if inferred
                    else f'{count} number{"s" if count != 1 else ""} Konstruct proposed could not be compared'
                )
            found = '; '.join(parts) or 'no business number changes meaning'
            return found[:1].upper() + found[1:]
        top = declared[0]
        said = (
            top.headline if _fits(top.headline, HEADLINE) else ' and '.join(_FALLBACK[f] for f in top.fields)
        )
        found = f'{prose(top.name)} {prose(said)}'
        if top.departs:
            found += ', against its approved definition'
        moved = top.movement()
        if moved:
            found += f'; {moved}'
        more = len(declared) - 1
        if more:
            found += (
                f', and {more} more number{"s" if more != 1 else ""} change{"" if more != 1 else "s"} meaning'
            )
        if inferred:
            found += f'; {_computed(len(inferred), declared)} may too'
        if broken:
            found += f'; {broken}'
        return found

    @staticmethod
    def _named(inferred: list[MeaningChange]) -> list[MeaningChange]:
        """The numbers computed in the SQL the first line names: up to :data:`NAMED` whose kind of
        change is a real one most often (a filter, or a formula changed other than in its casts),
        as long as the line stays within :data:`TITLE` characters."""
        named: list[MeaningChange] = []
        length = 0
        for change in sorted(inferred, key=MeaningChange.certainty):
            if len(named) == NAMED or change.certainty() > 1:
                break
            said = len(change.short) + len(change.brief()) + 4
            if named and length + said > TITLE:
                break
            named.append(change)
            length += said
        return sorted(named, key=inferred.index)

    def markdown(self) -> str:
        """The review as markdown, for a pull request comment: one line when there is nothing for
        a reviewer; else first the numbers the project declares, most consequential first, then
        collapsed the numbers Konstruct proposes from the SQL that may change meaning, one line
        each."""
        detail = self.diff.summary() if self.diff is not None else ''
        if self.quiet:
            listed = _listed(self.diff) if self.diff is not None else ''
            return f'**Konstruct:** no business number changes meaning{f" ({listed})" if listed else ""}.\n'
        lines = [f'### Konstruct: {self.title()}', '']
        if self.unread and self.changes:
            lines += [f'**Not checked:** {self._unread()}.', '']
        for item in self.unreadable:
            lines.append(
                f'- **Not checked:** Konstruct could not read {code(item["path"])} at the {item["side"]} '
                f'({prose(item["reason"])}), so its numbers were not checked.'
            )
        for text in self.unchecked:
            lines.append(f'- **Not checked:** {prose(text)}.')
        if self.unreadable or self.unchecked:
            lines.append('')
        for item in self.breaking:
            readers = ', '.join(code(b) for b in item['breaks'])
            lines.append(
                f'- **Breaking:** {code(item["relation"] + "." + item["column"])} is removed but {readers} still read it'
            )
        if self.breaking:
            lines.append('')
        declared = [c for c in self.changes if c.declared]
        shown = [c for c in declared if c.departs or c.moved is not False][:SHOWN]
        for change in shown:
            lines += self._full(change)
        unmoved = [c for c in self.changes if c.moved is False and all(c is not s for s in shown)]
        rest = [c for c in declared if all(c is not s for s in [*shown, *unmoved])]
        if rest:
            lines += self._rest(rest, 'More numbers whose meaning changes')
        if unmoved:
            names = ', '.join(prose(c.name) for c in unmoved)
            lines += [
                f'<details><summary>Checked, no change on {prose(self.warehouse or "the data")}: {names}</summary>',
                '',
            ]
            lines += [f'- {self._short(c)}' for c in unmoved]
            lines += ['', '</details>', '']
        possible = [c for c in self.changes if not c.declared and all(c is not u for u in unmoved)]
        if possible:
            lines += self._possible(possible, bool(declared), max(LISTED - len(shown), 0))
        engineers = self._engineers(detail)
        if engineers:
            lines += [
                '<details><summary>For engineers: column-level changes, dbt build command, notes</summary>',
                '',
            ]
            lines += [*engineers, '', '</details>', '']
        if self.warehouse:
            ran = f'the data effect ran on {prose(self.warehouse)}, read only'
        else:
            ran = f'for the data effect, run {code(self.command)}'
        lines.append(f'<sub>Konstruct compared {code(self.base)} with {code(self.head)}; {ran}.</sub>')
        return fitted(
            '\n'.join(lines) + '\n',
            LIMIT,
            '<sub>The rest is cut, as a pull request comment holds no more; `konstruct review` prints it whole.</sub>',
        )

    def comment(self, gate: Gate | None = None, limit: int = COMMENT, more: str | None = None) -> str:
        """The pull request comment: the review as :meth:`markdown` gives it, then the gate's result
        when it failed or there is something to review, within ``limit`` characters. The review is
        cut first, at a line outside any fenced block, with each collapsed section it leaves open
        closed; then the gate's findings; and a line then says the rest is in the job summary, at
        ``more`` when given."""
        review = self.markdown()
        shown = gate.markdown() if gate is not None and (not gate.passed or not self.quiet) else ''
        whole = f'{review.rstrip()}\n\n{shown}' if shown else review
        if len(whole) <= limit:
            return whole
        rest = (
            f'<sub>The rest is in the [job summary]({more}).</sub>'
            if more
            else '<sub>The rest is in the job summary.</sub>'
        )
        room = limit - len(rest) - 4
        if shown:
            shown = fitted(shown, max(room - len(review) - 2, room // 2))
            review = fitted(review, room - len(shown) - 2)
            return f'{review.rstrip()}\n\n{shown.rstrip()}\n\n{rest}\n'
        return f'{fitted(review, room).rstrip()}\n\n{rest}\n'

    def _possible(self, possible: list[MeaningChange], other: bool, room: int) -> list[str]:
        """The numbers Konstruct proposes from the SQL that may change meaning: the first ``room``
        listed one line each, and the rest by model, collapsed."""
        count = len(possible)
        label = (
            f'{count}{" other" if other else ""} number{"s" if count != 1 else ""} computed in the SQL may '
            'change meaning (proposed by Konstruct, check each)'
        )
        visible, rest = possible[:room], possible[room:]
        lines: list[str] = []
        if visible:
            lines += [f'**{label}:**', '', *(f'- {self._line(c)}' for c in visible), '']
        if rest:
            lines += self._by_model(rest, f'{len(rest)} more' if visible else label)
        return lines

    def _full(self, change: MeaningChange) -> list[str]:
        lines = [f'**{prose(change.name)}** {_said(change)}.', '']
        # The command that works the effect out is said once, at the end, not for every number.
        if change.effect is not None or (change.target is None and change.column_id is None):
            lines.append(f'- {change.data(self.warehouse, self.command)}')
        if change.definition is not None:
            lines.append(f'- {change.definition.line()}')
        readers = ', '.join(prose(r.text()) for r in change.readers)
        if readers:
            lines.append(f'- **Shown on:** {readers}.')
        said = change.change()
        if said:
            lines.append(f'- **The change:** {said}')
        lines.append('')
        return lines

    def _short(self, change: MeaningChange) -> str:
        found = f'**{prose(change.name)}** ({prose(change.kind())}): {_said(change)}.'
        if change.effect is not None:
            found += ' ' + change.data(self.warehouse, self.command)
        if change.readers:
            found += f' Shown on {prose(", ".join(r.name for r in change.readers))}.'
        return found

    def _line(self, change: MeaningChange) -> str:
        """A number Konstruct proposes from the SQL, in one line: its short name, its model and
        what the change may do to it."""
        model = f' ({code(change.model)})' if change.model else ''
        found = f'**{prose(change.short)}**{model}: {change.brief()}'
        moved = change.movement()
        return found + (f'; {prose(moved)}' if moved else '') + '.'

    def _rest(self, rest: list[MeaningChange], label: str) -> list[str]:
        """``rest`` collapsed under ``label``, one line each, or past :data:`LISTED`, by model."""
        if len(rest) > LISTED:
            return self._by_model(rest, f'{len(rest)} {label[:1].lower()}{label[1:]}')
        lines = [f'<details><summary>{label}: {", ".join(prose(c.name) for c in rest)}</summary>', '']
        return [*lines, *(f'- {self._short(c)}' for c in rest), '', '</details>', '']

    @staticmethod
    def _by_model(rest: list[MeaningChange], label: str) -> list[str]:
        """``rest`` collapsed under ``label``, by model, each by its short name."""
        by_model: dict[str, list[MeaningChange]] = {}
        for change in rest:
            by_model.setdefault(change.model or 'no model', []).append(change)
        count = len(by_model)
        lines = [f'<details><summary>{label}, in {count} model{"s" if count != 1 else ""}</summary>', '']
        for model, changes in sorted(by_model.items(), key=lambda m: (-len(m[1]), m[0])):
            names = ', '.join(prose(c.short.removesuffix(f' ({model})')) for c in changes)
            lines.append(f'- {code(model)} ({len(changes)}): {names}')
        return [*lines, '', '</details>', '']

    def _engineers(self, detail: str) -> list[str]:
        lines: list[str] = []
        if self.diff is not None and not detail.startswith('No change'):
            lines += [
                f'**Column-level changes:** {prose(detail)}',
                '',
                _unlabelled(self.diff.markdown().split('\n', 1)[1].strip()),
            ]
        for change in self.changes:
            if change.english:
                lines += [
                    *([''] if lines else []),
                    f'**{prose(change.name)}**, composed down to its sources:',
                ]
                lines += [f'- {prose(_unlabelled(e))}' for e in change.english]
        if self.notes:
            lines += [*([''] if lines else []), 'Notes:', '', *(f'- {prose(n)}' for n in self.notes)]
        return lines

    def text(self, style: Any = None) -> str:
        """The result as the CLI prints it: the markdown's words without its marks, each collapsed
        part under its summary."""
        lines: list[str] = []
        for line in self.markdown().splitlines():
            folded = re.match(r'<details><summary>(.*)</summary>$', line)
            if folded:
                line = f'{folded.group(1)}:'
            elif line == '</details>':
                continue
            line = re.sub(r'</?sub>', '', line).replace('### ', '')
            if line or (lines and lines[-1]):
                lines.append(_unmark(line))
        return '\n'.join(lines).strip()

    def __str__(self) -> str:
        return self.text()


_FENCE = re.compile(r'^ {0,3}(`{3,}|~{3,})')
_SEPARATOR = re.compile(r'^\|[-:| ]+\|$')


def fitted(markdown: str, limit: int, rest: str = '') -> str:
    """``markdown``, as Konstruct writes it, within ``limit`` characters, with ``rest`` after it
    when it is cut. It is cut before a line, never inside a fenced block; each collapsed section
    the cut leaves open is closed, one it leaves empty is dropped, and so are a table left with no
    row and a label left with nothing under it. Only Konstruct starts a line with ``<details>`` or
    writes ``</details>`` alone on one: what a repository or the data wrote is escaped
    (:func:`prose`) or in a code span (:func:`code`), on one line."""
    if len(markdown) <= limit:
        return markdown
    units: list[str] = []
    lines = markdown.split('\n')
    index = 0
    while index < len(lines):
        opening = _FENCE.match(lines[index])
        end = index
        if opening is not None:
            mark = opening.group(1)
            end = next(
                (
                    i
                    for i in range(index + 1, len(lines))
                    if lines[i].strip().startswith(mark[0] * len(mark))
                    and not lines[i].strip().strip(mark[0])
                ),
                len(lines) - 1,
            )
        units.append('\n'.join(lines[index : end + 1]))
        index = end + 1
    closing = len('\n\n</details>')
    room = limit - (len(rest) + 2 if rest else 0) - 1
    kept: list[str] = []
    opened: list[int] = []
    size = 0
    for unit in units:
        opens = unit.startswith('<details>')
        if size + len(unit) + 1 + closing * (len(opened) + opens) > room:
            break
        kept.append(unit)
        size += len(unit) + 1
        if opens:
            opened.append(len(kept) - 1)
        elif unit == '</details>' and opened:
            opened.pop()
    while True:
        while kept and not kept[-1].strip():
            kept.pop()
        if not kept:
            break
        last = kept[-1]
        if opened and opened[-1] == len(kept) - 1:
            kept.pop()
            opened.pop()
        elif _SEPARATOR.match(last):
            kept.pop()
            if kept and kept[-1].startswith('|'):
                kept.pop()
        elif last.endswith((':**', ':')) or last.startswith('### '):
            if last.startswith('### ') and len(kept) == 1:
                break
            kept.pop()
        else:
            break
    for _ in opened:
        kept += ['', '</details>']
    if rest:
        kept += ['', rest]
    return '\n'.join(kept) + '\n'


def _said(change: MeaningChange) -> str:
    """The change to a number in its readers' words, as markdown: each sentence short enough to
    read whole, and what the change does to it in a few words where none is."""
    kept = [found for p in change.plain if (found := _short(p, SENTENCE)) is not None]
    if not kept:
        return change.brief()
    said = prose('; '.join(kept))
    return said + ('; and more, too long to show here' if len(kept) < len(change.plain) else '')


def _computed(count: int, declared: list[MeaningChange]) -> str:
    """How many numbers computed in the SQL, other than the declared ones, as a first line says it."""
    other = 'other ' if declared else ''
    return f'{count} {other}number{"s" if count != 1 else ""} computed in the SQL'


def _models(count: int) -> str:
    return f'{count} changed model{"s" if count != 1 else ""}'


def _unmark(line: str) -> str:
    """A markdown line as plain text."""
    line = line.replace('**', '').replace('&lt;', '<').replace('&gt;', '>').replace('&#64;', '@')
    line = line.replace('\\[', '[').replace('\\]', ']').replace('\\\\', '\\').replace('&amp;', '&')
    return re.sub(r'`+ ?([^`]*?) ?`+', r'\1', line)


def _listed(diff: Diff) -> str:
    """What the column-level change is, with the columns it names, for the one-line comment."""
    parts = []
    for change in ('added', 'removed', 'changed'):
        columns = [f'{r.label}.{c.column}' for r in diff.relations for c in r.columns if c.change == change]
        if columns:
            names = ', '.join(code(c) for c in columns[:5]) + (
                f' and {len(columns) - 5} more' if len(columns) > 5 else ''
            )
            parts.append(f'{len(columns)} column{"s" if len(columns) != 1 else ""} {change}: {names}')
    rows = [r.label for r in diff.relations if r.conditions_added or r.conditions_removed]
    if rows:
        parts.append(f'row logic changed in {", ".join(code(r) for r in rows[:5])}')
    if not parts:
        summary = diff.summary()
        return '' if summary.startswith('No change') else prose(summary.rstrip('.').lower())
    return '; '.join(parts)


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
    from konstruct.inputs import dbt

    root = Path(root)
    base_ref = base or default_base(root)
    changed = diff(graph, root, base=base, head=head)
    world, notes = compare(root, base_ref, head or 'HEAD', graph=graph, cache=cache)
    if head is None and run_git(root, 'status', '--porcelain', '--untracked-files=no', '--', '.').strip():
        notes.append(
            'the meaning is compared at HEAD: commit the changes in the working tree to include them'
        )
    unread = []
    models = any(n.kind in ('model', 'snapshot') and 'dbt' in n.origins for n in graph.relations())
    for project in dbt.find_projects(root):
        # Without a manifest the models are read from their files; none read is no all clear.
        if not project.manifest_path.is_file() and not models:
            where = project.root.resolve()
            unread.append(where.relative_to(root.resolve()).as_posix() if where != root.resolve() else '.')
    unreadable = [
        {
            'path': r.path,
            'relation': r.label,
            'side': ' and '.join(side for side in ('base', 'head') if side in r.unread),
            'reason': _reason(next(iter(r.unread.values()))),
        }
        for r in changed.relations
        if r.unread
    ]
    result = Review(
        base=changed.base,
        head=changed.shown_head,
        breaking=[
            {'relation': label, 'column': c.column, 'breaks': c.breaks} for label, c in changed.breaking
        ],
        unread=unread,
        unreadable=unreadable,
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
    # A number of a model that could not be read at one side is not compared: the comment says it
    # was not checked. Unread at both, the world at each side was built alike from its files.
    unchecked = {r['relation'] for r in unreadable if r['side'] != 'base and head'}
    # A model unread at one side only: what reads it is composed so far at that side and in full
    # at the other, so its numbers read as changed whether or not they are. Unread at both, they
    # are composed alike at both, and compared.
    unreadable_paths = {str(r['path']) for r in unreadable if r['side'] != 'base and head'}
    skipped = 0
    # A number's formula or rows change through a file of the change on its way, or through what
    # reaches every model without being on any way: a macro, the project's configuration, a source's
    # YAML. With none of those changed, a number with no altered model on its way reads differently
    # only because of how it was read, and is left out.
    reached = _indirect(changed, {_path(n) for n in altered.values()})
    for item in world:
        if item.kind == 'metric' and item.status == 'removed' and (item.before or {}).get('proposed'):
            # A number Konstruct no longer proposes whose column is still there was not compared.
            kept = [c for c in (item.before or {}).get('columns') or [] if _resolves(graph, str(c))]
            if kept:
                result.unchecked.append(
                    f'{item.name} is no longer proposed as a number at the head, though {kept[0]} '
                    'is still there, so it was not checked'
                )
        meaning = _meaning(graph, item, altered, dialect if isinstance(dialect, str) else None)
        if meaning is None or any(c.rpartition('.')[0] in unchecked for c in meaning.columns):
            continue
        if set(meaning.files) & unreadable_paths:
            # Computed from a model that could not be read at one side: it reads columns that side
            # does not know, which the comment says were not checked.
            skipped += 1
            continue
        if (
            meaning.traced
            and not meaning.files
            and not reached
            and meaning.status == 'changed'
            and set(meaning.fields) <= {'formula', 'rows'}
        ):
            continue
        result.changes.append(meaning)
    if skipped:
        result.notes.append(
            f'{skipped} number{"s" if skipped != 1 else ""} computed from a changed model that could not '
            f'be read at one side {"were" if skipped != 1 else "was"} not checked'
        )
    result.changes.sort(key=MeaningChange.rank)
    return result


def _spelt(words: str) -> str:
    """``words`` without case, spaces or underscores, as names that differ only so are one name."""
    return re.sub(r'[\s_]', '', words).lower()


def _resolves(graph: Graph, label: str) -> bool:
    """Whether ``label`` names a column of ``graph``."""
    from konstruct.analysis.query import QueryError, resolve_one

    try:
        return resolve_one(graph, label).kind == 'column'
    except QueryError:
        return False


def _indirect(changed: Diff, own: set[str]) -> bool:
    """Whether the change touches what can alter a model without being its file: SQL that builds
    no relation (a macro), the project's configuration or packages, or the sources its YAML
    declares."""
    for path in changed.paths:
        name = Path(path).name
        if name in ('dbt_project.yml', 'packages.yml', 'dependencies.yml', 'konstruct.toml'):
            return True
        parts = Path(path).parts
        if path.endswith('.sql') and path not in own and not {'tests', 'analyses', 'analysis'} & set(parts):
            return True
    return any(y.sources_added or y.sources_removed for y in changed.yaml)


def _reason(error: str) -> str:
    """Why a model could not be read, in one short line: the parser's message without the
    class it names."""
    found = ' '.join(re.sub(r"\s*(for\s+)?<class '[^']*'>", '', error).split())
    return found if len(found) <= 200 else found[:199].rstrip() + '...'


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


def _unlabelled(text: str) -> str:
    """``text`` as a reader is shown it: each table by its name, without the reading of it."""
    return _LABEL.sub(r'\2', text)


def _meaning(
    graph: Graph, change: WorldChange, altered: dict[str, Node], dialect: str | None
) -> MeaningChange | None:
    """``change`` as a change of meaning, or None when it is not one: not a metric, a metric
    added, or one whose changed facts say nothing of what it means."""
    from konstruct.analysis.english import Plain

    facts = change.facts
    if change.kind != 'metric' or change.status == 'added':
        return None
    was, now = change.before or {}, change.after or {}
    # A formula composed only so far reads alike past where it stops: the digest of its whole way
    # to source says whether it changed there, upstream of what is shown.
    deeper = 'digest' in change.fields and bool(was.get('digest')) and bool(now.get('digest'))
    fields = [f for f in MEANING if f in change.fields or (f == 'formula' and deeper)]
    if change.status == 'removed':
        if facts.get('proposed'):
            return None  # a column removed, which the column-level review reports
    elif not fields:
        return None
    if facts.get('proposed') and not facts.get('columns'):
        # A proposal no column holds (an entity counted by its key alone) is no number the SQL
        # computes: what reads differently is how the key was found.
        return None
    if facts.get('proposed') and not was.get('formula'):
        # A column Konstruct proposes as a metric that nothing in the SQL computed at the base: a
        # new number, not a new meaning for one.
        return None
    if facts.get('proposed') and change.status != 'removed':
        # A new model whose column proposes the same number adds a column to it; the number is
        # the one its columns at the base hold, compared there.
        was, now = _held_before(was, now)
    if change.status != 'removed' and 'rows' in fields:
        held = [str(c) for c in facts.get('columns') or []]
        now = {**now, 'rows': _without_kept_joins(graph, was.get('rows'), now.get('rows'), held)}
    if change.status != 'removed':
        fields = [
            f
            for f in fields
            if not _kept(f, was, now, dialect, bool(facts.get('proposed'))) or (f == 'formula' and deeper)
        ]
        if not fields:
            return None  # renamed, or read differently, with the same meaning
    upstream = (
        deeper
        and 'formula' in fields
        and _uncommented(_plain(str(was.get('formula')))) == _uncommented(_plain(str(now.get('formula'))))
    )
    formulas = [str(f) for f in (was.get('formula'), now.get('formula')) if f]
    plain = Plain(dialect, [t for f in formulas for t in Plain.tables(_plain(f), dialect)])
    renumbered = _renumbered(was.get('rows'), now.get('rows'))
    old_rows = _condition_keys(was.get('rows'), renumbered)
    new_rows = _condition_keys(now.get('rows'), renumbered)
    removed = list(dict.fromkeys(plain.sql(_plain(r)) for r in old_rows if r not in new_rows))
    added = list(dict.fromkeys(plain.sql(_plain(r)) for r in new_rows if r not in old_rows))
    # A condition that reads alike on both sides once readings are not named has moved to
    # another model: the same filter, applied elsewhere.
    moved = [r for r in removed if r in added]
    removed = [r for r in removed if r not in moved]
    added = [r for r in added if r not in moved]
    before = plain.sql(_plain(str(was['formula']))) if was.get('formula') else None
    after = plain.sql(_plain(str(now['formula']))) if now.get('formula') else None
    # What reads alike to the people who read the number, once tables have their business names,
    # has not changed for them: two readings of one table, or the same conditions in other places.
    if change.status != 'removed':
        # A was and a now that read alike is no change for those who read the number: an entity
        # counted by its key in a new model that holds it (``the number of distinct values of
        # [customer id]`` at both) is the same count.
        # A key named in another case or spelling (``customer_id`` as ``CustomerID``) is one key.
        same = (
            before is not None
            and after is not None
            and facts.get('source') == 'entity count'
            and _spelt(plain.formula(before)) == _spelt(plain.formula(after))
        )
        if before is not None and (before == after or same) and not upstream:
            fields = [f for f in fields if f != 'formula']
        # The same condition, now in another model, keeps the rows the number is computed over.
        if not removed and not added:
            fields = [f for f in fields if f != 'rows']
        if not fields:
            return None
    # The condition a title names is one on the relations the number's formula reads, before one
    # that reaches it only through the model's other queries.
    read = [f'{t}.' for f in formulas for t in Plain.tables(_plain(f), dialect)]
    removed.sort(key=lambda r: not any(t in r for t in read))
    added.sort(key=lambda r: not any(t in r for t in read))
    sentences = [plain.removed(r) for r in removed] + [plain.added(r) for r in added]
    headline = plain.headline(removed, added) or ''
    if upstream:
        sentences.insert(0, UPSTREAM)
        headline = headline or 'has a new formula upstream of what is shown'
    elif 'formula' in fields and before and after:
        # Words that read alike at both sides would say nothing changed: the SQL tells them apart.
        was_said, now_said = (
            (plain.formula(before), plain.formula(after))
            if plain.formula(before) != plain.formula(after)
            else (code(before), code(after))
        )
        sentences.insert(0, f'was {was_said}; it is now {now_said}')
        headline = headline or f'is now {now_said}, not {was_said}'
    if 'formula' in fields and not upstream and was.get('formula') and now.get('formula'):
        verdict = _verdict(str(was['formula']), str(now['formula']), dialect)
        if verdict is not None and verdict.equal_without_nulls:
            sentences.insert(1, WITHOUT_NULLS)
    other = [f for f in fields if f not in ('formula', 'rows')]
    sentences += [line for f in other for line in change.worded.get(f, [])]
    if change.status == 'removed':
        sentences, headline = ['is no longer computed'], 'is no longer computed'
    if not headline:
        headline = ' and '.join(_FALLBACK[f] for f in fields or ['definition'])
    unit = (
        str(now.get('currency') or was.get('currency') or '')
        if (now.get('unit') or was.get('unit')) == 'currency'
        else ''
    )
    result = MeaningChange(
        name=change.name,
        status=change.status,
        fields=fields,
        renamed_from=change.renamed_from,
        source=facts.get('source'),
        proposed=bool(facts.get('proposed')),
        term=_declared(graph, change),
        english=list(change.english),
        plain=sentences or ['has a new meaning'],
        headline=headline,
        formula_before=before,
        formula_after=after,
        rows_removed=removed,
        rows_added=added,
        rows_moved=moved,
        columns=[str(c) for c in facts.get('columns') or []],
        unit=unit,
        definition=_definition(graph, change),
        cast_only=before is not None and after is not None and _without_casts(before, dialect, after),
        part=_part(before, after, dialect) if before is not None and after is not None else None,
    )
    _measure(graph, result, altered)
    return result


def _kept(fact: str, was: dict[str, Any], now: dict[str, Any], dialect: str | None, proposed: bool) -> bool:
    """Whether a fact that reads differently keeps the number's meaning: its rows or formula, when
    they differ only in comments; its formula, when the two compute the same thing
    (:func:`konstruct.analysis.identity.equivalent`), as ``amount / 100`` and ``amount * 0.01`` do;
    its columns, when the change only adds columns that hold it too. A number Konstruct proposes
    is its SQL: the description of its column, the columns it is held in and the grain Konstruct
    infers for it are not its meaning."""
    if proposed and fact in ('definition', 'columns', 'grain'):
        # The grain Konstruct gives a proposal follows the entities it finds, which a new model
        # can add; a change of what the number is grouped by is a change of its rows.
        return True
    if fact == 'columns':
        return set(was.get('columns') or []) <= set(now.get('columns') or [])
    if fact == 'rows':
        renumbered = _renumbered(was.get('rows'), now.get('rows'))
        return set(_condition_keys(was.get('rows'), renumbered)) == set(
            _condition_keys(now.get('rows'), renumbered)
        )
    if fact != 'formula' or not was.get('formula') or not now.get('formula'):
        return False
    verdict = _verdict(str(was['formula']), str(now['formula']), dialect)
    return verdict is not None and verdict.equal


def _verdict(was: str, now: str, dialect: str | None) -> Any:
    """Whether two formulas compute the same (:func:`konstruct.analysis.identity.equivalent`),
    each without its comments and with a cast that gives back the value it casts read as that
    value, which the identity test, exact in its arithmetic, would read as another function; None
    when they cannot be compared."""
    from konstruct.analysis.identity import Verdict, equivalent

    before, after = (_uncast(_uncommented(_plain(f)), dialect) for f in (was, now))
    if before == after:
        return Verdict(equal=True, error_bound=0.0, equal_without_nulls=True)
    try:
        return equivalent(before, after, dialect=dialect)
    except ValueError:
        return None


def _uncast(sql: str, dialect: str | None) -> str:
    """``sql`` with each cast that gives back the value it casts (to a double, a wide decimal or
    text of no set length: :func:`konstruct.core.sql.keeps_value`) replaced by the value, but for
    one a division reads."""
    if 'CAST' not in sql.upper() and '::' not in sql:
        return sql
    import sqlglot
    from sqlglot import exp

    from konstruct.core.sql import PARSE_ERRORS, keeps_text, keeps_value

    try:
        tree = sqlglot.parse_one(sql, read=dialect)
    except PARSE_ERRORS:
        return sql
    for cast in list(tree.find_all(exp.Cast)):
        if (
            type(cast) is exp.Cast
            and not cast.args.get('safe')
            and cast.this is not None
            and (
                # A cast a division reads decides whether it divides whole numbers, so it is kept.
                (
                    keeps_value(cast.to)
                    and not any(isinstance(a, exp.Div | exp.IntDiv | exp.Mod) for a in _ancestors(cast))
                )
                # Text keeps only whether a value is there: it is the same number only counted.
                or (keeps_text(cast.to) and _counted(cast))
            )
        ):
            if cast is tree:
                tree = cast.this  # the whole formula is the cast, which has no parent to replace it in
            else:
                cast.replace(cast.this)
    return tree.sql(dialect=dialect)


def _parsed(sql: str, dialect: str | None) -> Any:
    import sqlglot

    from konstruct.core.sql import PARSE_ERRORS

    try:
        return sqlglot.parse_one(sql, read=dialect)
    except PARSE_ERRORS:
        return None


def _without_casts(before: str, dialect: str | None, after: str) -> bool:
    """Whether two formulas differ only in their casts, and in the brackets around them."""
    from sqlglot import exp

    trees = [_parsed(f, dialect) for f in (before, after)]
    if before == after or any(t is None for t in trees):
        return False

    def bare(tree: Any) -> Any:
        while isinstance(tree, exp.Cast | exp.Paren) and tree.this is not None:
            tree = tree.this
        for node in list(tree.find_all(exp.Cast, exp.Paren)):
            inner = node.this
            while isinstance(inner, exp.Cast | exp.Paren) and inner.this is not None:
                inner = inner.this
            if inner is not None and node.parent is not None:
                node.replace(inner)
        return tree

    first, second = (bare(t) for t in trees)
    return bool(first == second)


def _part(before: str, after: str, dialect: str | None) -> tuple[str, str] | None:
    """The smallest part of two formulas that differs: where every other argument of an
    expression reads alike, the one argument that does not, as SQL, down to a column, or None
    where they read alike or cannot be parsed."""
    from sqlglot import exp

    old, new = _parsed(before, dialect), _parsed(after, dialect)
    if old is None or new is None or old == new:
        return None
    while type(old) is type(new) and set(old.args) == set(new.args) and not isinstance(old, exp.Column):
        differ: list[tuple[Any, Any]] = []
        for key in old.args:
            a, b = old.args[key], new.args[key]
            a, b = (a if isinstance(a, list) else [a]), (b if isinstance(b, list) else [b])
            if len(a) != len(b):
                differ = []
                break
            differ += [(x, y) for x, y in zip(a, b, strict=True) if x != y]
        if len(differ) != 1 or not all(hasattr(n, 'sql') for n in differ[0]):
            break
        old, new = differ[0]
    return old.sql(dialect=dialect, comments=False), new.sql(dialect=dialect, comments=False)


def _counted(cast: Any) -> bool:
    """Whether ``cast`` is only counted: inside a ``COUNT`` that is not of distinct values, through
    nothing but other casts, brackets and the union of a column's branches, so only whether it has
    a value matters."""
    from sqlglot import exp

    for above in _ancestors(cast):
        if isinstance(above, exp.Count):
            return not isinstance(above.this, exp.Distinct)
        if not (
            isinstance(above, exp.Cast | exp.Paren)
            or (isinstance(above, exp.Anonymous) and str(above.this).upper() == 'UNION')
        ):
            return False
    return False


def _ancestors(node: Any) -> list[Any]:
    """The expressions ``node`` is inside, nearest first."""
    found = []
    while node.parent is not None:
        node = node.parent
        found.append(node)
    return found


def _columns_of(facts: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Each column of a metric with its own formula and rows."""
    found = facts.get('by_column')
    if isinstance(found, dict) and found:
        return found
    columns = facts.get('columns') or []
    if len(columns) == 1:
        return {str(columns[0]): {'formula': facts.get('formula'), 'rows': facts.get('rows') or []}}
    return {}


def _held_before(was: dict[str, Any], now: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """``was`` and ``now`` with the formula and rows of the columns that held the number at both
    sides alone, where the head holds it in more columns than the base; else as they are."""
    old, new = _columns_of(was), _columns_of(now)
    shared = sorted(set(old) & set(new))
    if not shared or set(new) <= set(old):
        return was, now

    def narrowed(facts: dict[str, Any], columns: dict[str, dict[str, Any]]) -> dict[str, Any]:
        rows = sorted({str(r) for c in shared for r in columns[c].get('rows') or []})
        return {**facts, 'formula': columns[shared[0]].get('formula'), 'rows': rows, 'columns': shared}

    return narrowed(was, old), narrowed(now, new)


def _renumbered(was: Any, now: Any) -> frozenset[str]:
    """The relations read a different number of times in the conditions ``was`` and ``now``: a
    second reading added beside the first renumbers them, so their conditions are compared by the
    relation's name. Read as often at both sides, the readings are compared as numbered, as a
    self-join whose sides change places (``a.id = b.customer_id`` for ``a.customer_id = b.id``)
    joins other rows."""

    def readings(rows: Any) -> dict[str, set[str]]:
        found: dict[str, set[str]] = {}
        for row in rows or []:
            for match in _NUMBERED.finditer(str(row)):
                found.setdefault(match[2], set()).add(match[0])
        return found

    before, after = readings(was), readings(now)
    return frozenset(
        r for r in before.keys() | after.keys() if len(before.get(r, ())) != len(after.get(r, ()))
    )


def _condition_key(condition: str, renumbered: Collection[str] = frozenset()) -> str:
    """A condition on a number's rows as the review compares it: without comments; with its clause
    alone, not where it stands against a window (``DISTINCT BEFORE WINDOW`` is ``DISTINCT``), as
    adding a window to a query keeps the rows its other clauses keep; with each relation of
    ``renumbered`` (:func:`_renumbered`) by its name, not by which reading of it a query makes
    (``"orders#1/2"`` is ``orders``); and with the columns a join sets equal in one order. Empty for
    what is not a condition on rows: how dbt materialises the model."""
    label, colon, body = _uncommented(condition).partition(': ')
    label = label.partition(' BEFORE ')[0]
    if not colon:
        return label
    if label in _CONFIG:
        return ''
    body = _NUMBERED.sub(lambda m: m[2] if m[2] in renumbered else m[0], body)
    if label.endswith('JOIN ON') and '(' not in body and ' BETWEEN ' not in body:
        # A join of columns written the other way round is the same join.
        parts = [
            ' = '.join(sorted(sides))
            if len(sides := p.split(' = ')) == 2 and all(map(_BARE.match, sides))
            else p
            for p in body.split(' AND ')
        ]
        body = ' AND '.join(sorted(parts))
    return f'{label}{colon}{body}'


def _without_kept_joins(graph: Graph, was: Any, now: Any, held: list[str] | None = None) -> list[str]:
    """The conditions ``now`` less those of a left join only the head makes to a relation unique
    on the columns it is joined by, which keeps every row it is joined to and so changes no
    number's rows: its ON, the join itself, the grouping or the first-row QUALIFY that makes it
    unique, and the joined relation's own filters, which leave out rows of it, never of the left
    side. ``held`` names the columns that hold the number, whose relation's conditions say whether
    a CTE it joins keeps one row per key."""
    rows = [str(r) for r in now or []]
    renumbered = _renumbered(was, now)
    old = set(_condition_keys(was, renumbered))
    added = {k: r for r in rows if (k := _condition_key(r, renumbered)) and k not in old}
    joined = [k.partition(': ')[2] for k in added if k.startswith('LEFT JOIN: ')]
    if not joined:
        return rows
    keys = set(_condition_keys(rows, renumbered))
    unique: set[str] | None = None
    dropped: set[str] = set()
    ons = [k for k in added if k.startswith('LEFT JOIN ON: ')]
    for relation in joined:
        prefix = f'{relation}.'
        # The join's ON names the relation, or composed down to source, the columns it passes on.
        own = [k for k in ons if prefix in k] or (ons if len(joined) == 1 else [])
        pairs = [
            [_uncast_name(side) for side in part.split(' = ')]
            for k in own
            for part in k.partition(': ')[2].split(' AND ')
            if part.count(' = ') == 1
        ]
        if not own or not pairs:
            continue
        grouped = {f'GROUP BY: {side}' for pair in pairs for side in pair if side.startswith(prefix)}
        if not grouped or not grouped <= keys:
            if unique is None:
                unique = _unique_sources(graph)
            theirs = _joined_conditions(graph, relation, pairs)
            first = _first_rows(graph, relation, pairs, [*added, *_conditions_of(graph, held or [])])
            if _first_rows(graph, relation, pairs, theirs, own=True):
                # The joined model's own first-row QUALIFY, composed down to source, is of that model.
                first |= {k for k in added if k.partition(': ')[2] in _bodies(theirs)}
            if not first and not all(
                any(_column_id(graph, side) in unique for side in pair) for pair in pairs
            ):
                continue
            grouped = first
        dropped |= {f'LEFT JOIN: {relation}', *own, *(grouped & set(added))}
        dropped |= {k for k in added if k.startswith('LEFT JOIN WHERE: ') and prefix in k}
        # The joined relation's own filters, composed down to source, leave out rows of it alone.
        bodies = _bodies(_joined_conditions(graph, relation, pairs))
        dropped |= {k for k in added if k.partition(': ')[2] in bodies}
    return [r for r in rows if _condition_key(r, renumbered) not in dropped]


def _column_id(graph: Graph, text: str) -> str | None:
    """The id of the column ``text`` names in full (``shop.raw.orders.customer_id``), or, for a
    source column read through a model (``raw."orders#(shop.main.acc)".customer_id``), that model's
    column of the name, where it has one."""
    relation, _, name = text.rpartition('.')
    name = name.strip('"`')
    plain = relation.replace('"', '').replace('`', '')
    through = re.search(r'#\(([^()]*)\)', plain)
    for candidate in ([through[1].partition('#')[0]] if through else []) + [plain.partition('#')[0]]:
        node = graph.node_for_relation(candidate) if candidate else None
        column = graph.column(node.id, name) if node is not None else None
        if column is not None:
            return column.id
    return None


_FIRST_ROW = re.compile(
    r'^QUALIFY[^:]*: ROW_NUMBER\(\) OVER \(PARTITION BY (?P<by>.+?)(?: ORDER BY .*)?\) = 1$'
)
"""A QUALIFY that keeps the first row of each value of what it partitions by."""


_CAST = re.compile(r'^\(*CAST\((?P<inner>.+) AS [^()]+(?:\([^()]*\))?\)\)*$', re.IGNORECASE)


def _uncast_name(side: str) -> str:
    """A join's side or a partition's column with the cast around it taken off: a key cast to
    text on both sides is joined by the same column."""
    side = side.strip()
    while (match := _CAST.match(side)) is not None:
        side = match['inner'].strip()
    return side


def _first_rows(
    graph: Graph, relation: str, pairs: list[list[str]], conditions: list[str], own: bool = False
) -> set[str]:
    """The conditions among ``conditions`` that keep one row of ``relation`` per value of the
    columns it is joined by in ``pairs``: a ``ROW_NUMBER() ... = 1`` partitioned by them, in a
    QUALIFY or a filter on it. With ``own``, the conditions are the relation's own, so they are
    of its reading."""
    names = {_uncast_name(side).rpartition('.')[2].strip('"`').lower() for pair in pairs for side in pair}
    reading = relation.replace('"', '').partition('#')
    found = set()
    for condition in conditions:
        key = _condition_key(str(condition), frozenset()) or ''
        label, _, body = key.partition(': ')
        match = _FIRST_ROW.match(f'QUALIFY: {body.removeprefix("(").replace(")) = 1", ") = 1")}')
        if match is None or not (label.startswith('QUALIFY') or label.endswith('WHERE')):
            continue
        by = [_uncast_name(part) for part in match['by'].split(',')]
        plain = [b.replace('"', '') for b in by]
        # The QUALIFY of this reading of the relation, not of another (the left side's own).
        mine = own or all(
            (f'{reading[0]}#{reading[2]}.' in b) if reading[2] else (f'{reading[0]}.' in b) for b in plain
        )
        if mine and {b.rpartition('.')[2].lower() for b in plain} <= names:
            found.add(key)
    return found


def _conditions_of(graph: Graph, held: list[str]) -> list[str]:
    """The conditions recorded on the relations of the columns ``held`` names."""
    found: list[str] = []
    for label in held:
        column = _column_id(graph, label) if label.count('.') >= 3 else None
        node = graph.nodes.get(column) if column else None
        if node is None:
            from konstruct.analysis.query import QueryError, resolve_one

            try:
                node = resolve_one(graph, label)
            except QueryError:
                continue
        relation = graph.parent_of(node) if node.kind == 'column' else None
        found += [str(c) for c in (relation.attrs.get('conditions') or [])] if relation is not None else []
    return found


def _joined_conditions(graph: Graph, relation: str, pairs: list[list[str]]) -> list[str]:
    """The conditions on the rows of the model ``relation`` names, composed down to source as a
    number's are, through the column it is joined by."""
    from konstruct.analysis.lock import Pinner

    node = graph.node_for_relation(relation.replace('"', '').partition('#')[0])
    if node is None or node.kind == 'column':
        return []
    for pair in pairs:
        for side in pair:
            column = graph.column(node.id, side.rpartition('.')[2].strip('"`'))
            if column is not None:
                root = Path(str(graph.meta.get('root') or '.'))
                return [str(c) for c in Pinner(graph, root, None).pin(column).conditions]
    return []


def _bodies(conditions: list[str]) -> set[str]:
    return {k.partition(': ')[2] for k in _condition_keys(conditions) if ': ' in k}


def _unique_sources(graph: Graph) -> set[str]:
    """The ids of the columns known unique (:func:`konstruct.semantics.ontology.unique_columns`)
    and of each column one of those passes on unchanged, through models that only pass it on."""
    from konstruct.semantics.ontology import unique_columns

    found = set(unique_columns(graph))
    pending = list(found)
    while pending:
        node = graph.nodes.get(pending.pop())
        if node is None:
            continue
        edges = graph.out_edges(node.id, 'derived_from')
        expression = node.attrs.get('expression')
        if len(edges) == 1 and (expression is None or _BARE.match(str(expression))):
            target = edges[0].target
            if target not in found:
                found.add(target)
                pending.append(target)
    return found


def _condition_keys(rows: Any, renumbered: Collection[str] = frozenset()) -> list[str]:
    """The conditions of ``rows`` as :func:`_condition_key` gives them, each once, in order."""
    return [k for k in dict.fromkeys(_condition_key(str(r), renumbered) for r in rows or []) if k]


def _uncommented(sql: str) -> str:
    """``sql`` without its block comments, which sqlglot keeps, and with its spaces collapsed."""
    return ' '.join(re.sub(r'/\*.*?\*/', ' ', sql, flags=re.DOTALL).split())


def _term(graph: Graph, name: str) -> Node | None:
    """The business term of the graph ``name`` names."""
    from konstruct.semantics import definitions

    return graph.nodes.get(f'term.{definitions.slug(name)}')


def _declared(graph: Graph, change: WorldChange) -> bool:
    """Whether the project declares the number ``change`` is of (:attr:`MeaningChange.term`): the
    world says a person declared it (a term, a semantic-layer metric, a Looker or Power BI
    measure), or the graph has a business term of its name that no ontology pack bound."""
    facts = change.facts
    if facts.get('proposed'):
        return False
    if facts.get('confidence') in ('declared', 'verified'):
        return True
    term = _term(graph, change.name)
    return term is not None and not term.attrs.get('registry')


def _definition(graph: Graph, change: WorldChange) -> Definition | None:
    was, now = change.before or {}, change.after or {}
    facts = was or now
    if facts.get('source') != 'definitions':
        return None
    term = _term(graph, change.name)
    attrs = term.attrs if term is not None else {}
    reapproved = 'approved' in change.fields and now.get('status') == 'approved' and bool(now.get('approved'))
    return Definition(
        term=change.name,
        status=facts.get('status'),
        owner=facts.get('owner'),
        approved=(now.get('approved') if reapproved else was.get('approved')) or facts.get('approved'),
        text=(term.description if term is not None else None) or facts.get('definition'),
        exceptions=str(attrs['exceptions']) if attrs.get('exceptions') else None,
        departs=was.get('status') == 'approved' and not reapproved,
        reapproved=reapproved,
    )


def _measure(graph: Graph, result: MeaningChange, altered: dict[str, Node]) -> None:
    """The models the change alters on ``result``'s way, reached through the columns it is
    computed from and through the filters and joins of their rows; where its data effect is
    measured; and the exposures reading what the change alters that read it."""
    from konstruct.analysis.history import Commit
    from konstruct.analysis.query import QueryError, impact, resolve_one, trace
    from konstruct.analysis.release_notes import Change

    files: dict[str, None] = {}
    readers: dict[str, Reader] = {}
    candidates: list[tuple[Node, Node | None, list[Node]]] = []
    for label in sorted(result.columns):
        try:
            column = resolve_one(graph, label)
        except QueryError:
            continue
        result.traced = True
        parent = graph.parent_of(column) if column.kind == 'column' else None
        walk = trace(graph, column.id)
        reached: dict[str, Node] = {parent.id: parent} if parent is not None else {}
        for item in [*walk.columns, *walk.filtered_by, *walk.relations]:
            node = graph.nodes.get(item.id)
            owner = graph.parent_of(node) if node is not None and node.kind == 'column' else node
            if owner is not None:
                reached.setdefault(owner.id, owner)
        touched = [n for n in reached.values() if n.id in altered]
        if not touched:
            continue
        files.update(dict.fromkeys(_path(n) for n in touched))
        candidates.append((column, parent, touched))
        downstream: list[Node | None] = [parent]
        # A dbt exposure reads a whole model, so the exposures fed by each relation reached count
        # as well as those reading the columns themselves (Looker and Power BI fields).
        found_walk = impact(graph, column.id)
        for item in [*found_walk.columns, *found_walk.relations]:
            node = graph.nodes.get(item.id)
            downstream.append(graph.parent_of(node) if node is not None and node.kind == 'column' else node)
        found: list[Node | None] = [graph.nodes.get(item.id) for item in found_walk.exposures]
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
    result.files = sorted(f for f in files if f)
    if not candidates:
        return
    # Measured where the data shows the most: at a column whose own model the change alters, and
    # at a dbt model, which the seeds build, before any other.
    column, parent, touched = min(
        candidates,
        key=lambda c: (
            c[1] is None or c[1].id not in altered,
            c[1] is None or 'dbt' not in c[1].origins,
            graph.label(c[0]),
        ),
    )
    result.column_id = column.id
    commit = Commit('', '', '', '')
    # On a warehouse only one model is run at both sides: its own, when the change alters it,
    # else the nearest one upstream that it does; the others it alters are named as left out.
    if parent is not None and parent.id in altered:
        result.direct = True
        result.measured_at = graph.label(column)
        result.target = Change(
            commit=commit,
            path=_path(parent),
            kind='formula',
            status='changed',
            relation=graph.label(parent),
            column=graph.label(column),
            node_id=column.id,
        )
        measured = parent
    else:
        measured = touched[0]
        result.measured_at = graph.label(measured)
        result.target = Change(
            commit=commit,
            path=_path(measured),
            kind='rows',
            status='changed',
            relation=graph.label(measured),
            node_id=measured.id,
        )
    result.missing = [graph.label(n) for n in touched if n.id != measured.id]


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
    """``result`` with the data effect of each change worked out on a warehouse by ``konstruct
    verify --effect`` (:func:`konstruct.analysis.effect.effects`): its measured model run as its
    file is at the base and at the head on the same data. The warehouse holds the models upstream
    as they are now, so a change to one of them is named in ``missing`` and the effect does not
    clear the number. Reads the warehouse and never writes to it; with nothing to measure, no
    engine is opened. The changes are ranked again with what the data showed."""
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
        change.column_id = None  # measured as the target says, not built at both sides
    result.changes.sort(key=MeaningChange.rank)
    return result


def seed_effects(
    result: Review,
    graph: Graph,
    root: Path,
    directory: Path,
    *,
    ontology: Ontology | None = None,
    max_rows: int = 1_000_000,
) -> Review:
    """``result`` with the data effect of each change worked out on the project's dbt seeds
    (:func:`konstruct.analysis.seeds.seed_data`): the number's own model built at the base and at
    the head in ``directory``, each with every model on its way as it is on that side, and its
    column compared, on at most ``max_rows`` rows of it. The changes are ranked again with what
    the data showed.

    Raises:
        LookupError: The project has no dbt seed, or its database name is not a plain name.
    """
    from konstruct.analysis import seeds
    from konstruct.analysis.diff import file_at, run_git
    from konstruct.analysis.effect import Effect, compare
    from konstruct.analysis.history import Commit
    from konstruct.analysis.release_notes import Change
    from konstruct.analysis.seeds import inside, read_seed, seed_data
    from konstruct.semantics.ontology import derive

    measured = {
        relation.id: relation
        for c in result.changes
        if c.column_id and (relation := graph.parent_of(graph.nodes[c.column_id])) is not None
    }
    if not measured:
        return result
    root = Path(root)
    top = Path(run_git(root, 'rev-parse', '--show-toplevel').strip()).resolve()
    prefix = root.resolve().relative_to(top)

    def at(ref: str, path: str, limit: int | None = None) -> str | None:
        return file_at(top, ref, (prefix / path).as_posix() if str(prefix) != '.' else path, limit)

    from konstruct.inputs import dbt

    # A seed is a CSV file under a dbt project's seed paths: a manifest a change commits cannot
    # make another file of the repository one.
    seed_roots = [
        p.resolve().relative_to(root.resolve())
        for project in dbt.find_projects(root)
        for p in project.paths.get('seed', [])
        if p.resolve().is_relative_to(root.resolve())
    ]

    def texts(node: Node, side: str) -> str | None:
        path = _path(node)
        if not path:
            return None
        if node.kind == 'seed' and (
            not path.endswith('.csv') or not any(Path(path).is_relative_to(r) for r in seed_roots)
        ):
            return None
        # Each side's files from git: the base's, and the head commit's, or the working tree's
        # when the head is the working tree. A seed is sized before it is read.
        limit = seeds.SEED_BYTES if node.kind == 'seed' else None
        if side == 'base':
            return at(result.base_commit, path, limit)
        if result.head_commit:
            return at(result.head_commit, path, limit)
        if node.kind == 'seed':
            data = read_seed(root, path, limit)
            return data.decode('utf-8', errors='replace') if data is not None else None
        file = inside(root, path)
        return file.read_text(encoding='utf-8', errors='replace') if file is not None else None

    data = seed_data(graph, root, directory, measured.values(), texts, max_rows=max_rows)
    result.notes += [n for n in data.notes if n not in result.notes]
    keys: dict[str, list[str]] = {}
    for entity in (ontology or derive(graph)).entities:
        for found in entity.keys:
            relation_label, _, name = found.rpartition('.')
            keys.setdefault(relation_label, []).append(name)
    commit = Commit('', '', '', '')
    for change in result.changes:
        if not change.column_id:
            continue
        column = graph.nodes[change.column_id]
        relation = graph.parent_of(column)
        change.target, change.missing = None, []
        change.measured_at = graph.label(column)
        if relation is None or 'dbt' not in relation.origins or relation.kind not in ('model', 'snapshot'):
            change.effect = Effect(
                skipped=f'{graph.label(relation or column)} is not a dbt model, which the seeds build'
            )
            continue
        if texts(relation, 'base') is None:
            change.effect = Effect(skipped=f'{graph.label(relation)} does not exist at the base')
            continue
        try:
            before = data.read('base', str(relation.relation))
            after = data.read('head', str(relation.relation))
        except LookupError as error:
            change.effect = Effect(skipped=str(error))
            continue
        key = [k for k in keys.get(graph.label(relation), []) if k in before[0] and k in after[0]]
        probe = Change(
            commit=commit, path=_path(relation), kind='formula', status='changed', column=graph.label(column)
        )
        change.effect = compare(probe, before, after, key, str(relation.relation) in data.sampled)
    result.warehouse = SEEDS
    result.changes.sort(key=MeaningChange.rank)
    return result

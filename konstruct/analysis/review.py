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

import contextlib
import functools
import itertools
import os
import re
import stat
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

from konstruct.core.graph import Graph, Node

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Mapping, Sequence

    from konstruct.analysis.diff import Diff
    from konstruct.analysis.effect import Effect
    from konstruct.analysis.gate import Gate
    from konstruct.analysis.lock import Pinner
    from konstruct.analysis.release_notes import Change
    from konstruct.analysis.synthesis import ModelSynthesis
    from konstruct.analysis.verify import Engine
    from konstruct.core.sql import StatementLineage
    from konstruct.inputs.dbt import DbtProject
    from konstruct.inputs.dialect import Rendering
    from konstruct.inputs.packages import Package
    from konstruct.semantics.ontology import Ontology
    from konstruct.semantics.world_facts import WorldChange

__all__ = [
    'SEEDS',
    'SYNTHESISED',
    'Definition',
    'MeaningChange',
    'Reader',
    'Review',
    'effects',
    'review',
    'seed_effects',
    'synthesised',
]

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
SHARED = 5
"""The most numbers a line of the list names when the change does the same thing to them; the
rest are counted on it and listed by model, collapsed, with the other numbers not listed."""
ADDED = 5
"""The most columns added with nothing downstream that a model's line in the engineers' details
names; the rest are counted."""
MANY = 10
"""Past this many numbers not named, the first line says how many models they are in."""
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
SYNTHESISED = 'data Konstruct made from the SQL (no warehouse, not production)'
"""What the data effect ran on with ``--synthesise``."""
_READING = re.compile(r'"([A-Za-z_][\w$]*)#\([^"]*\)"')
"""A table named with the reading it was reached through (``"raw_orders#(stg_orders#1/1)"``)."""
_LABEL = re.compile(r'(["`]?)(?<![\w$])([A-Za-z_][\w$]*)#(?=[\d(])(?:\d+(?:/\d+)*)?(?:\([^()"`]*\))*\1')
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


_LINK = re.compile(r'(https?|ftp)://|(www)\.', re.IGNORECASE)
"""What GitHub links by itself in prose, after any character: a URL or a host that starts with
``www.``."""


_EDGE_UNDERSCORE = re.compile(r'(?<![^\W_])_|_(?![^\W_])')
"""An underscore at the edge of a word, which may open or close emphasis."""

_JOINER = '&#8288;'
"""A word joiner, which shows as nothing: after ``@``, ``#``, ``GH-`` or ``:`` it keeps GitHub
from reading a mention, an address, a reference (``#123``, ``GH-123``) or an emoji (``:name:``),
which it finds in the text once entities are read."""
_REFERENCE = re.compile(
    r'(?<=&#64;)|(?<!&)#(?=\d)|(?<!\w)GH-(?=\d)|:(?=(?:"[^"]*"|[\w+.$-])+(?::|$))', re.IGNORECASE
)
"""Where a word joiner goes (:data:`_JOINER`). A colon before a dotted name is one before what the
name may be shortened to (:func:`_named`), which reads as an emoji when it is a word; one before a
word that ends the text, before the colon Konstruct may write after a name."""
_BIDI = re.compile('[\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]')
"""A character that sets the direction of the text around it, which would show a comment's words
in another order than they are."""


def prose(value: Any) -> str:
    """``value`` as prose in markdown that a repository or the data wrote: on one line, whatever
    line breaks it holds (a carriage return ends a line in markdown too), and with no mention,
    link, image, HTML, emphasis, strikethrough or code span it holds read as markdown, nor a URL,
    an address, a reference or an emoji linked."""
    one_line = ' '.join(str(value).split())
    one_line = one_line if one_line.isascii() else ' '.join(_BIDI.sub('', one_line).split())
    defanged = _LINK.sub(lambda m: f'{m[1]}[:]//' if m[1] else f'{m[2]}[.]', one_line)
    escaped = (
        defanged.replace('\\', '\\\\')
        .replace('&', '&amp;')
        .replace('<', '&lt;')
        .replace('>', '&gt;')
        .replace('@', '&#64;')
        .replace('[', '\\[')
        .replace(']', '\\]')
        .replace('`', '\\`')
        .replace('*', '\\*')
        .replace('~', '\\~')
    )
    escaped = _REFERENCE.sub(lambda m: m[0] + _JOINER, escaped)
    # An underscore inside a word never starts emphasis in GitHub's markdown, so names keep theirs.
    return _EDGE_UNDERSCORE.sub(r'\\_', escaped)


def code(value: Any) -> str:
    """``value`` as a markdown code span, whatever backticks it holds; one of only spaces, or
    none, as a span of one space, since an empty one would be read as a run of backticks."""
    shown = ' '.join(str(value).split())
    shown = (shown if shown.isascii() else ' '.join(_BIDI.sub('', shown).split())) or ' '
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
    rejecting: tuple[str, ...] = field(default=(), repr=False, compare=False)
    """The tables, by the names its conditions give them, whose columns a condition at both sides
    reads: one may drop the rows a join finds no match in (:func:`_rejecting`)."""
    _said: dict[tuple[tuple[str, ...], ...], _Rows] = field(
        default_factory=dict, init=False, repr=False, compare=False
    )
    """What the change does to its rows (:func:`_rows`), by the conditions it holds, worked out
    once for each number rather than in a cache every review shares."""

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
            _weight(self.short),
            self.name,
        )

    def certainty(self) -> int:
        """How often a change of this kind is a real change of the number's meaning, as a rank,
        smaller first: ``0`` a filter added, removed or changed with no join or grouping changed
        beside it, ``1`` a formula changed other than in its casts, ``2`` any other change of its
        rows (a join, a grouping, a filter beside them, or a filter moved to another step of its
        model), ``3`` a formula changed only in its casts, or a condition moved to another model.
        On the public dbt pull requests the review was measured on, the first two were real
        changes about nine times in ten and eight in ten, the third about half the time, and the
        last almost never."""
        if self.rows_moved:
            return 3
        if any(_condition(c) == 'filter' for c in [*self.rows_added, *self.rows_removed]):
            # Named only when the one change to its rows can be shown exactly, and is not a filter
            # applied at another step.
            moved = {_sql(c) for c in self.rows_removed} & {_sql(c) for c in self.rows_added}
            exact = _exact(self.rows_removed, self.rows_added, self._rows(False))
            return 0 if exact is not None and not moved else 2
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
        found = self._filtered() or self._formula()
        if found is not None:
            return found
        if self.headline and _fits(self.headline, HEADLINE) and not _nested(self.headline):
            return prose(self.headline)
        return ' and '.join(_FALLBACK[f] for f in self.fields or ['definition'])

    def _formula(self) -> str | None:
        """What the change does to the number's formula, as :meth:`brief` says it, or None."""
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
            if self.part is not None and len(self.part[0] + self.part[1]) <= BRIEF:
                return f'its formula has {code(self.part[1])} where it had {code(self.part[0])}'
        return None

    @property
    def exact(self) -> bool:
        """Whether :meth:`brief` shows what changed, not only what kind of change it is (``has a
        new formula``): only such a number is named in the first line."""
        vague = set(_FALLBACK.values())
        return not all(part in vague for part in self.brief().split(' and '))

    def _filtered(self) -> str | None:
        """What the change does to the number's filters, as :meth:`brief` says it, or None for a
        change of no filter: the first condition :meth:`reasons` shows, and how many more change,
        else what kind of change it is."""
        if not any(_condition(c) == 'filter' for c in [*self.rows_removed, *self.rows_added]):
            return None
        rows = self._rows()
        if not rows.shown:
            return _FALLBACK['rows']
        more = len(rows.shown) - 1 + sum(count for _, count in rows.counted)
        return rows.shown[0][0] + (
            f', and {more} more condition{"s" if more != 1 else ""} on its rows change' if more else ''
        )

    def reasons(self, many: bool = False, pointing: bool = True) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """What the change does to the number, as markdown, for the list, said of several numbers
        when ``many``: what it does to each part of it but its rows (:meth:`brief`, where no
        condition on its rows changes), and each condition on its rows shown or counted
        (:class:`_Rows`), filters too long to show pointing to the words the engineers' details
        compose them in, where ``pointing`` and those words hold them."""
        rows = self._rows()
        parts = []
        if not rows.shown and not rows.counted:
            parts.append(self.brief())
        elif 'formula' in self.fields:
            parts.append(self._formula() or _FALLBACK['formula'])
        # A part of it that changed and the words so far leave out is said by its kind.
        for name in self.fields:
            if name not in ('formula', 'rows') and not any(_FALLBACK[name] in p for p in parts):
                parts.append(_FALLBACK[name])
        where = (
            "the engineers' details compose {} down to {} sources" if pointing and self._composed() else ''
        )
        return tuple(parts), tuple(rows.lines(many, where))

    def _composed(self) -> bool:
        """Whether the words composed down to its sources hold the filters on its rows: a sentence
        of what its rows no longer need where a filter is removed, and of what they now need where
        one is added, none of them naming a part by its digest (:data:`konstruct.core.sql.DIGEST`)."""
        from konstruct.core.sql import DIGEST

        def holds(conditions: list[str], start: str) -> bool:
            filtered = any(_condition(c) == 'filter' for c in conditions)
            return not filtered or any(e.startswith(start) for e in self.english)

        return (
            bool(self.english)
            and not any(DIGEST in e for e in self.english)
            and holds(self.rows_removed, 'no longer: ')
            and holds(self.rows_added, 'now: ')
        )

    def _rows(self, moved: bool = True) -> _Rows:
        """What the change does to the conditions on its rows (:func:`_rows`), with or without
        those it moves to another model."""
        key = (
            tuple(self.rows_removed),
            tuple(self.rows_added),
            tuple(self.rows_moved) if moved else (),
            self.rejecting,
        )
        found = self._said.get(key)
        if found is None:
            found = self._said[key] = _rows(*key)
        return found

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
            # A column a DISTINCT is on is no distinct of its own.
            kind = _condition(text).replace('distinct', 'condition')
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
    found = _cut(text)[0]
    return found if len(found) <= limit else None


def _cut(text: str) -> tuple[str, tuple[str, ...]]:
    """``text`` with each subquery in it as ``(SELECT ...)`` (:func:`_short`), and the subqueries
    left out."""
    found = str(text)
    start = 0
    cut: list[str] = []
    while (match := _SUBQUERY.search(found, start)) is not None:
        depth, end = 0, None
        for at in range(match.start(), len(found)):
            depth += {'(': 1, ')': -1}.get(found[at], 0)
            if depth == 0:
                end = at
                break
        if end is None:
            break
        cut.append(found[match.start() : end + 1])
        found = f'{found[: match.start()]}(SELECT ...){found[end + 1 :]}'
        start = match.start() + len('(SELECT ...)')
    return found, tuple(cut)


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
    if label in ('DISTINCT', 'DISTINCT ON'):
        return 'distinct'
    return 'condition'


def _noun(label: str, many: bool = False) -> str:
    """What a filter of the clause ``label`` keeps, as a reader says it of one number or of
    ``many``: never the clause's name as Konstruct labels it (``LEFT JOIN WHERE``)."""
    label = label.partition(' BEFORE ')[0]
    if label == 'HAVING':
        return 'groups'
    if 'JOIN' in label:
        return 'the rows they join' if many else 'the rows it joins'
    return 'rows'


def _exact(removed: list[str], added: list[str], said: _Rows | None = None) -> str | None:
    """The one change to a model's rows, said exactly (:func:`_rows`, or ``said`` where it is
    worked out), where its conditions are filters and one line says every change to them, or
    None."""
    if not all(_condition(c) == 'filter' for c in [*removed, *added]):
        return None
    said = said or _rows(tuple(removed), tuple(added), ())
    return said.shown[0][0] if len(said.shown) == 1 and not said.counted and not said.hidden else None


def _clause(condition: str) -> str:
    return condition.partition(': ')[0].partition(' BEFORE ')[0]


@functools.lru_cache(maxsize=4096)
def _tree(condition: str) -> Any:
    """A condition parsed, once: read, never changed."""
    return _parsed(_unlabelled(_bare(condition)), None)


_COMPARISON = re.compile(
    r'(NOT )?((?:"[^"]+"|[A-Za-z_][\w$]*)(?:\.(?:"[^"]+"|[A-Za-z_][\w$]*))*) (=|<>|!=|<=|>=|<|>|IN|LIKE|ILIKE) (.+)',
    re.IGNORECASE,
)
"""A filter that compares a column with a value: ``[NOT] name op value``."""
_COMPARED = {'=': 'EQ', '<>': 'NEQ', '!=': 'NEQ', '<': 'LT', '>': 'GT', '<=': 'LTE', '>=': 'GTE'}
_BINDS = re.compile(
    r'[=<>!]|\b(?:AND|OR|NOT|IS|IN|LIKE|ILIKE|BETWEEN|COLLATE|ESCAPE|OVERLAPS)\b', re.IGNORECASE
)
"""What, outside brackets and quotes in the value a filter compares with, may bind its parts
otherwise than as one comparison."""


def _outside(text: str) -> str | None:
    """``text`` without what is in brackets or quotes, or None where they do not close."""
    found, depth, at = [], 0, 0
    while at < len(text):
        char = text[at]
        if char in '\'"`':
            end = text.find(char, at + 1)
            while end >= 0 and text[end + 1 : end + 2] == char:
                end = text.find(char, end + 2)
            if end < 0:
                return None
            at = end + 1
            found.append(' ')
            continue
        depth += {'(': 1, ')': -1}.get(char, 0)
        if depth < 0:
            return None
        if depth == 0 and char != ')':
            found.append(char)
        at += 1
    return ''.join(found) if depth == 0 else None


def _compares(condition: str) -> tuple[Any, ...] | None:
    """What a filter tests and how (``d >=`` of ``d >= '2025-01-01'``, ``x IN`` of ``x IN (SELECT
    ...)``, or that something ``EXISTS``), with its clause, or None for a filter of several tests:
    two filters that test alike are one whose value changed. A column compared with a value is
    read from its words; any other filter is parsed."""
    from sqlglot import exp

    sql = _sql(condition)
    match = _COMPARISON.fullmatch(sql)
    if match is not None and (rest := _outside(match[4])) is not None and not _BINDS.search(rest):
        operator = match[3].upper()
        kind = _COMPARED.get(operator) or {'IN': 'In', 'LIKE': 'Like', 'ILIKE': 'ILike'}[operator]
        return _clause(condition), bool(match[1]), kind, match[2]
    tree = _tree(condition)
    negated = isinstance(tree, exp.Not)
    tree = tree.this if negated else tree
    while isinstance(tree, exp.Paren):
        tree = tree.this
    if not isinstance(tree, exp.Expression) or isinstance(tree, exp.Connector):
        return None
    this = tree.args.get('this')
    # What a query tests is in the query, which is the value that changed.
    tested = this if isinstance(this, exp.Expression) and not isinstance(this, exp.Query) else None
    return _clause(condition), negated, type(tree).__name__, tested.sql() if tested is not None else None


@functools.lru_cache(maxsize=4096)
def _sql(condition: str) -> str:
    """A condition's SQL, without its clause, as a reader is shown it, worked out once."""
    return _unlabelled(_bare(condition))


@functools.lru_cache(maxsize=4096)
def _listing(sql: str) -> str | None:
    """``sql`` as the list shows it: whole where it fits, else with each subquery as ``(SELECT
    ...)`` (:func:`_short`), or None where neither fits or it holds a part too long for Konstruct
    to keep, which it names by a digest (:data:`konstruct.core.sql.DIGEST`), worked out once."""
    from konstruct.core.sql import DIGEST

    if DIGEST in sql:
        return None
    return sql if len(sql) <= BRIEF else _short(sql, BRIEF)


def _place(label: str, many: bool = False) -> str | None:
    """Where a filter of the clause ``label`` applies, as a reader says it (``to the rows read
    before the window functions``), each kind of step once
    (:func:`konstruct.analysis.explain.before_steps`), or None for a clause with no such words."""
    from konstruct.analysis.explain import STEP_WORDS, before_steps

    base, _, before = label.partition(': ')[0].partition(' BEFORE ')
    if base.endswith('JOIN WHERE'):
        found = 'to the rows they join' if many else 'to the rows it joins'
    else:
        found = {
            'WHERE': 'to the rows read',
            'HAVING': 'to the groups',
            'QUALIFY': 'after the window functions',
        }.get(base, '')
    steps = [s for s in before.split(', ') if s]
    if not found or not all(s in STEP_WORDS for s in steps):
        return None
    return f'{found} {before_steps(steps)}'.rstrip()


def _placed(was: str, now: str) -> bool:
    """Whether where a filter that moved from the clause of ``was`` to that of ``now`` applies is
    told at both sides. A clause records the windows and limits it stands before, never those it
    stands after or the grouping of a subquery it reads: one that stands before none, where the
    other stands before some, may stand after them, in a query over a subquery that has them, or
    they may be gone. A QUALIFY stands after the window functions, so only a clause that stands
    before them tells it apart; and a WHERE that tests an aggregate or a window function (or a
    function that may be one) reads a subquery that computes it, so already applies to its groups
    or after its window functions."""
    from sqlglot import exp

    steps = [c.partition(': ')[0].partition(' BEFORE ')[2] for c in (was, now)]
    clauses = [_clause(c) for c in (was, now)]
    if any(c == 'WHERE' or c.endswith('JOIN WHERE') for c in clauses):
        tree = _tree(now)
        if not isinstance(tree, exp.Expression) or tree.find(exp.AggFunc, exp.Window, exp.Anonymous):
            return False
    if 'QUALIFY' in clauses and clauses[0] != clauses[1]:
        at = clauses.index('QUALIFY')
        other = set(steps[1 - at].split(', '))
        return 'WINDOW' in other and (bool(steps[at]) or other == {'WINDOW'})
    return bool(steps[0]) == bool(steps[1])


def _count(kind: str, count: int, whose: str, more: bool, where: str) -> str:
    """How many conditions of ``kind`` on ``whose`` rows the change counts, ``more`` when other
    conditions are said before them; for filters too long to show, ``where`` says where a reader
    finds them (its two ``{}`` take *it* and *its*, or *them* and *their*), or nothing."""
    one = count == 1
    if kind == 'join':
        return 'a join condition changes' if one else f'{count} join conditions change'
    if kind == 'grouping':
        return f'what {whose} rows are grouped by changes'
    if kind == 'distinct':
        return f'what {whose} rows are made distinct on changes'
    if kind == 'moved':
        return 'a condition moves to another model' if one else f'{count} conditions move to other models'
    if kind == 'filter':
        many = f'{count} more conditions' if more else f'{count} conditions'
        said = ('1 more condition' if more else 'a condition') if one else many
    else:
        said = (
            ('another condition' if more else 'a condition')
            if one
            else f'{count} {"other " if more else ""}conditions'
        )
    said += f' on {whose} rows {"changes" if one else "change"}'
    if kind != 'filter':
        return said
    found = where.format('it' if one else 'them', 'its' if one else 'their')
    return f'{said}, too long to show here' + (f'; {found}' if found else '')


@dataclass(frozen=True)
class _Rows:
    """What a change does to the conditions on the rows of a number or a model, worked out once
    for its conditions: each filter it shows, said of one number and of several, and how many
    conditions of each kind it counts instead (``filter`` for one too long to show, ``join``,
    ``grouping``, ``distinct``, ``condition`` and ``moved`` to another model), so every condition
    is shown or counted."""

    shown: tuple[tuple[str, str], ...] = ()
    counted: tuple[tuple[str, int], ...] = ()
    hidden: int = 0
    """How many of the filters shown are shortened where they changed, so are not said exactly."""

    def lines(self, many: bool, where: str = '') -> list[str]:
        """Each condition shown, then each count, as markdown, said of several numbers when
        ``many``; ``where`` is where a reader finds the filters too long to show (:func:`_count`)."""
        whose = 'their' if many else 'its'
        lines = [several if many else one for one, several in self.shown]
        for kind, count in self.counted:
            lines.append(_count(kind, count, whose, bool(lines), where))
        return lines


def _pair(condition: str, twin: str, alike: bool) -> tuple[str, str, bool] | None:
    """A filter ``condition`` that became ``twin``, said of one number and of several by what
    differs in it, and whether that says every part that changed; or None where the two read alike
    as far as they can be shown. Two that test the same thing the same way (``alike``) are shown
    whole where each fits; others, by the part that changed where the two do not fit together.
    The two are shown alike, whole or each subquery shortened, so neither hides what the other
    shows; a line that shortens a subquery that changed says so, and does not say every part that
    changed."""
    from konstruct.core.sql import DIGEST

    before, after = _sql(condition), _sql(twin)
    if DIGEST in before or DIGEST in after:
        return None
    label = _clause(condition)
    whole = None
    shown = _both(before, after)
    exact = True
    if shown is not None and shown[0] != shown[1]:
        was, now, exact = shown
        also = '' if exact else ', and a subquery in it changes too'
        whole = (
            f'{_noun(label)} now need {code(now)} (was {code(was)}){also}',
            f'{_noun(label, True)} now need {code(now)} (was {code(was)}){also}',
        )
    if alike and whole is not None and exact:
        return (*whole, True)
    one, several = (_changed_filter(label, before, after, many) for many in (False, True))
    if one is not None and several is not None:
        return one, several, True
    return (*whole, exact) if whole is not None else None


def _both(before: str, after: str) -> tuple[str, str, bool] | None:
    """A filter before and after a change as the list shows them, alike: each whole where both
    fit, else each with its subqueries shortened (:func:`_short`), and whether nothing shortened
    differs; None where they do not fit so."""
    if len(before) <= BRIEF and len(after) <= BRIEF:
        return before, after, True
    (was, gone), (now, kept) = _cut(before), _cut(after)
    if len(was) > BRIEF or len(now) > BRIEF:
        return None
    return was, now, gone == kept


def _rows(
    removed: tuple[str, ...], added: tuple[str, ...], moved: tuple[str, ...], rejecting: tuple[str, ...] = ()
) -> _Rows:
    """The :class:`_Rows` of a change that removes ``removed``, adds ``added`` and moves ``moved``
    to another model, where a condition at both sides reads the tables ``rejecting``
    (:func:`_rejecting`). A filter at both sides in another clause, or before other steps, moved, and
    is said so. The one filter of a clause at each side, or a filter removed and one added that
    test the same thing the same way, are one filter that changed (``rows now need `d >=
    '2023-10-01'` (was `d >= '2025-01-01'`)``), said by the part that differs (:func:`_pair`);
    every other filter is added or removed, and one that reads as another does shown is counted.
    Other conditions are counted by kind: a clause with conditions at both sides changed as many
    as its larger side holds."""
    old = [c for c in removed if _condition(c) == 'filter']
    new = [c for c in added if _condition(c) == 'filter']
    shown: list[tuple[str, str]] = []
    counts: Counter[str] = Counter()
    by_sql: dict[str, list[str]] = {}
    for condition in new:
        by_sql.setdefault(_sql(condition), []).append(condition)
    for condition in list(old):
        twins = by_sql.get(_sql(condition))
        if not twins:
            continue
        twin = twins.pop(0)
        old.remove(condition)
        new.remove(twin)
        text = _listing(_sql(twin))
        places = [(_place(twin, many), _place(condition, many)) for many in (False, True)]
        if text is None:
            counts['filter'] += 1
        elif not _placed(condition, twin) or any(now is None or now == was for now, was in places):
            counts['condition'] += 1
        else:
            (now, was), (now_many, was_many) = places
            shown.append(
                (
                    f'{code(text)} now applies {now}, not {was}',
                    f'{code(text)} now applies {now_many}, not {was_many}',
                )
            )

    # Only what may be shown is parsed to be compared, so a filter too long to show is paired only
    # as the one filter of its clause at each side, where which became which is known anyway.
    def key(condition: str) -> Any:
        return _compares(condition) if _listing(_sql(condition)) is not None else None

    hidden = 0

    def settle(condition: str, twin: str, alike: bool) -> None:
        # Two that test alike and cannot be told apart shown are counted; others, listed apart.
        nonlocal hidden
        line = _pair(condition, twin, alike)
        if line is None and not alike:
            return
        old.remove(condition)
        new.remove(twin)
        if line is None:
            counts['filter'] += 1
        else:
            shown.append(line[:2])
            hidden += not line[2]

    for label in dict.fromkeys(map(_clause, old)):
        was_side = [c for c in old if _clause(c) == label]
        now_side = [c for c in new if _clause(c) == label]
        if len(was_side) == 1 and len(now_side) == 1:
            alike = key(was_side[0]) is not None and key(was_side[0]) == key(now_side[0])
            settle(was_side[0], now_side[0], alike)
    pairs: dict[Any, tuple[list[str], list[str]]] = {}
    for side, conditions in enumerate((old, new)):
        for condition in conditions:
            found = key(condition)
            if found is not None:
                pairs.setdefault(found, ([], []))[side].append(condition)
    for was_side, now_side in pairs.values():
        if len(was_side) == 1 and len(now_side) == 1:
            settle(was_side[0], now_side[0], True)
    sides = [(c, 'now need') for c in new] + [(c, 'no longer need') for c in old]
    texts = Counter(_listing(_sql(c)) for c, _ in sides)
    for condition, verb in sides:
        text = _listing(_sql(condition))
        # Two filters that read alike shown, a subquery of each cut, are told apart only whole.
        if text is None or (texts[text] > 1 and text != _sql(condition)):
            counts['filter'] += 1
            continue
        label = _clause(condition)
        said = (f'{_noun(label)} {verb} {code(text)}', f'{_noun(label, True)} {verb} {code(text)}')
        if said in shown:
            counts['condition'] += 1
        else:
            shown.append(said)
    # A join whose ON holds the same conditions at both sides changed only its kind. Where every
    # outer join the change touches is such a join, each relation that may now, or no longer, find
    # no match says what it does to the rows, once, by the name a model reads it by rather than the
    # schema the warehouse keeps it in; one that may find none at both sides keeps its unmatched
    # rows at both. Otherwise a relation may be one a join the change adds or removes reads, so
    # each join is said by its ON, as is one of two joins of a relation, told apart by its ON alone
    # as the reading Konstruct tells them apart by is never shown; and so is one whose relation of
    # no match another condition reads at either side (a filter, or a join a filter reads in turn),
    # which may drop those rows, so it never kept them. An ON is compared as the
    # conditions it joins with AND, written a condition at a time or whole (:func:`_joined_back`).
    removed, added, paired = _joined_back(removed, added)
    ons: list[dict[frozenset[str], list[str]]] = [{}, {}]
    for side, entries in enumerate((removed, added)):
        for entry in entries:
            if _condition(entry) == 'join':
                ons[side].setdefault(frozenset(_conjuncts(entry)), []).append(entry)
    changed = sorted(
        (
            (base[0], head[0])
            for key, base in ons[0].items()
            if len(base) == 1
            and len(head := ons[1].get(key, [])) == 1
            and _join_kind(base[0]) != _join_kind(head[0])
        ),
        key=lambda pair: _sql(pair[1]),
    )
    ends = {c for pair in changed for c in pair}
    outer = [(c, True) for c in added if _clause(c).endswith(' JOIN')]
    outer += [(c, False) for c in removed if _clause(c).endswith(' JOIN')]
    own = all(c in ends for side in ons for found in side.values() for c in found if _join_kind(c) != 'inner')
    said_once: set[str] = set()
    if changed:
        kept: dict[str, set[bool]] = {}
        for condition, gained in outer if own else ():
            kept.setdefault(_last_part(_bare(condition)), set()).add(gained)
        lines = [
            f'rows with no match in {code(name)} are {"now" if True in when else "no longer"} kept'
            for name, when in kept.items()
            if len(when) == 1
        ]
        others = [c for c in (*removed, *added) if c not in ends]
        dropped = {*rejecting, *_rejecting(others)}
        if (
            any(_LABEL.search(_bare(c)) for c, _ in outer)
            or any(_read_as(_bare(c)) in dropped for c, _ in outer)
            or not lines
        ):
            lines = []
            for was, now in changed:
                listed = _listing(_sql(now))
                if listed is None:
                    counts['join'] += 1
                    continue
                since, then = _kind_words(_join_kind(now)), _kind_words(_join_kind(was))
                lines.append(f'the join on {code(listed)} is now {since} (was {then})')
        shown += [(line, line) for line in lines]
        said_once = ends | ({c for c, _ in outer} if own else set())
    rest_removed = [c for c in removed if c not in said_once]
    rest_added = [c for c in added if c not in said_once]
    for was, now in paired:
        if was in rest_removed and now in rest_added:
            rest_removed.remove(was)
            rest_added.remove(now)
            counts['join'] += 1
    for kind in ('join', 'grouping', 'distinct', 'condition'):
        clauses = {_clause(c) for c in [*rest_removed, *rest_added] if _condition(c) == kind}
        counts[kind] += sum(
            max(sum(_clause(c) == label for c in rest_removed), sum(_clause(c) == label for c in rest_added))
            for label in clauses
        )
    counts['moved'] = len(moved)
    order = ('filter', 'join', 'grouping', 'distinct', 'condition', 'moved')
    return _Rows(tuple(shown), tuple((kind, counts[kind]) for kind in order if counts[kind]), hidden)


_AND_TOKENS = re.compile(r"'(?:[^']|'')*'|\"[^\"]*\"|`[^`]*`|[()\[\]]|\b(?:CASE|END|BETWEEN)\b| AND | OR ")
"""What tells an AND between two conditions: a quoted string or name, which it may be inside, a
bracket or a ``CASE ... END``, which it may be inside, a ``BETWEEN``, whose AND it may be, the AND,
or an OR, which binds less tightly than it."""


def _and_parts(text: str) -> list[str] | None:
    """The parts of ``text`` joined with AND outside brackets, quotes and ``CASE ... END``, as
    written: the AND of a ``BETWEEN`` is part of its condition. None where its brackets do not
    close, or where an OR outside them makes the whole one condition: ``a AND b OR c`` is ``(a AND
    b) OR c``."""
    # The BETWEENs whose AND is still to come, at each depth of brackets.
    parts, open_betweens, start = [], [0], 0
    for token in _AND_TOKENS.finditer(text):
        found = token[0]
        if found in ('(', '[', 'CASE'):
            open_betweens.append(0)
        elif found in (')', ']', 'END'):
            open_betweens.pop()
            if not open_betweens:
                return None
        elif found == 'BETWEEN':
            open_betweens[-1] += 1
        elif found == ' AND ' and open_betweens[-1]:
            open_betweens[-1] -= 1
        elif found == ' AND ' and len(open_betweens) == 1:
            parts.append(text[start : token.start()])
            start = token.end()
        elif found == ' OR ' and len(open_betweens) == 1:
            return None
    return [*parts, text[start:]] if len(open_betweens) == 1 else None


@functools.lru_cache(maxsize=4096)
def _conjuncts(condition: str) -> tuple[str, ...]:
    """The conditions a join's ON ``condition`` joins with AND (:func:`_and_parts`), each without
    brackets around it: Konstruct writes an inner join's ON a condition at a time and an outer
    join's whole. It is read as text: parsing every ON of a large review is slow; an ON whose
    brackets do not close is one condition."""
    return _on_conjuncts(_bare(condition))


@functools.lru_cache(maxsize=4096)
def _on_conjuncts(on: str) -> tuple[str, ...]:
    """The conditions the text of a join's ON ``on``, without its label, joins with AND, as
    :func:`_conjuncts`: its text after a label is read whole, a ``': '`` in a string included."""
    parts = _and_parts(on) if ' AND ' in on else None
    return tuple(_unbracketed(part) for part in parts or [on])


def _joined_back(
    removed: tuple[str, ...], added: tuple[str, ...]
) -> tuple[tuple[str, ...], tuple[str, ...], list[tuple[str, str]]]:
    """``removed`` and ``added`` with the conditions of an inner join's ON that stand in an outer
    join's ON at the other side joined back into one, and each such pair (removed, added): a join
    that changed its kind, and perhaps some of its conditions, is one join that changed, never one
    condition per part of its ON. A number's rows record an inner join's ON a condition at a time,
    a model's whole: either is read as the conditions it joins with AND (:func:`_conjuncts`).
    Where they are all of the outer join's conditions, the inner join reads as its ON does, so the
    two read alike."""
    if not any('JOIN ON' in c for c in (*removed, *added)):
        return removed, added, []
    sides = [list(removed), list(added)]
    paired: list[tuple[str, str]] = []

    def steps(condition: str) -> str:
        return condition.partition(': ')[0].partition(' BEFORE ')[2]

    joins = [[c for c in side if _condition(c) == 'join'] for side in sides]
    for at in (0, 1):
        outer = [c for c in joins[at] if _join_kind(c) != 'inner']
        inner: dict[tuple[str, str], list[str]] = {}
        for c in joins[1 - at] if outer else ():
            if _join_kind(c) == 'inner':
                for part in _conjuncts(c):
                    inner.setdefault((steps(c), part), []).append(c)
        other, taken = sides[1 - at], set()
        for condition in outer if inner else ():
            parts = set(_conjuncts(condition))
            ands = [
                c
                for p in dict.fromkeys(_conjuncts(condition))
                for c in inner.get((steps(condition), p), ())
                if c not in taken and set(_conjuncts(c)) <= parts
            ]
            ands = list(dict.fromkeys(ands))
            labels = {c.partition(': ')[0] for c in ands}
            if len(labels) != 1:
                continue
            whole = {p for c in ands for p in _conjuncts(c)} == parts
            joined = f'{labels.pop()}: {_bare(condition) if whole else " AND ".join(map(_bare, ands))}'
            other.insert(other.index(ands[0]), joined)
            for c in ands:
                other.remove(c)
            taken.update(ands)
            paired.append((condition, joined) if at == 0 else (joined, condition))
    return tuple(sides[0]), tuple(sides[1]), paired


_QUALIFIER = re.compile(r'(?<![\w$."])("[^"]+"|[A-Za-z_][\w$]*)\.(?=["A-Za-z_])')
"""A table qualifying a column (``payments`` of ``payments.paid``): read as text, so a name
inside a string may be read too, which only says less."""


def _rejecting(conditions: Iterable[str]) -> set[str]:
    """The tables, as conditions name them, whose columns any of ``conditions`` but a grouping
    reads: a filter, an inner join, or an outer join that a filter or an inner join reads in turn,
    may drop the rows an outer join finds no match in, so any condition that reads a table but the
    join's own ON may. A grouping keeps every row it groups."""
    return {
        found[1].strip('"').lower()
        for c in conditions
        if _condition(c) != 'grouping'
        for found in _QUALIFIER.finditer(_bare(c))
    }


def _read_as(relation: str) -> str:
    """A relation (``main.raw_payments``) by the name its columns are qualified with in a
    condition (``payments``, :func:`konstruct.analysis.english.business_name`)."""
    from konstruct.analysis.english import business_name

    return business_name(relation).replace(' ', '_').lower()


def _join_kind(condition: str) -> str:
    """The kind of the join a condition is the ON of, in lower case: ``left`` for ``LEFT JOIN ON``,
    ``inner`` for ``JOIN ON``."""
    words = [w for w in _clause(condition).partition('JOIN')[0].split() if w not in ('INNER', 'OUTER')]
    return ' '.join(words).lower() or 'inner'


def _kind_words(kind: str) -> str:
    """A kind of join (:func:`_join_kind`) as a reader says it: ``a left join``."""
    return f'{"an" if kind[:1] in "aeiou" else "a"} {kind} join'


@functools.lru_cache(maxsize=4096)
def _last_part(name: str) -> str:
    """The last part of a relation's name as SQL quotes it, without the reading of it Konstruct
    names: ``Pay.ments`` of ``"Raw"."Pay.ments"``, and ``payments`` of a BigQuery name whose
    project, quoted in backticks, holds a hyphen."""
    found = ''
    if '"' in name or '`' in name:
        from sqlglot import exp

        from konstruct.core.sql import PARSE_ERRORS

        with contextlib.suppress(*PARSE_ERRORS):
            found = exp.to_table(name).name
    return _unlabelled(found or name.rpartition('.')[2])


def _unique_tables(names: Collection[str]) -> set[str]:
    """Of ``names``, relations' names in lower case, those qualified whose last part
    (:func:`_last_part`) names no other: the comment may name them by that part."""
    short = Counter(_last_part(r) for r in names)
    return {r for r in names if '.' in r and short[_last_part(r)] == 1}


def _each(brief: str) -> str:
    """What the change does to a number, as :meth:`MeaningChange.brief` says it, said of each of
    several numbers it does it to."""
    if brief.startswith(('is ', 'has ', 'now ', 'no longer ')):
        return f'each {brief}'
    return f'for each, {brief}'


def _together(changes: list[MeaningChange], partial: Collection[str] = ()) -> list[list[MeaningChange]]:
    """``changes`` grouped, in order, by what the change does to them as :meth:`MeaningChange.reasons`
    says it, by the parts of them it changes, and by the SQL it changes: a line that shortens a
    subquery, says a part of a filter or only the kind of a change leaves out what may tell two
    changes apart. A number whose data moved is alone, and one of ``partial``, by name, compared
    by its formula alone, shares a line only with others compared so."""
    vague = set(_FALLBACK.values())
    groups: dict[tuple[Any, ...], list[MeaningChange]] = {}
    for change in changes:
        reasons = change.reasons()
        said = 'formula' in change.fields or vague & set(reasons[0])
        formula = (change.formula_before, change.formula_after) if said else ()
        key: tuple[Any, ...] = (
            reasons,
            tuple(change.fields),
            formula,
            tuple(change.rows_removed),
            tuple(change.rows_added),
            tuple(change.rows_moved),
            change.name in partial,
        )
        if change.movement():
            key += (id(change),)
        groups.setdefault(key, []).append(change)
    return list(groups.values())


def _members(changes: list[MeaningChange]) -> str:
    """Numbers by their short names, as markdown, those of one model together beside its name."""
    by_model: dict[str, list[str]] = {}
    for change in changes:
        by_model.setdefault(change.model, []).append(f'**{prose(change.short)}**')
    groups = []
    for model, names in by_model.items():
        listed = f'{", ".join(names[:-1])} and {names[-1]}' if len(names) > 1 else names[0]
        groups.append(f'{listed} ({code(model)})' if model else listed)
    return '; '.join(groups)


def _word_char(char: str) -> bool:
    return char.isalnum() or char == '_'


def _closes(text: str, mark: str) -> list[int]:
    """For each place in ``text``, where a string or a name quoted with ``mark`` whose content
    starts there ends, a mark doubled being one inside it, as SQL writes it; or -1. A mark after
    a backslash is one inside it, as the dialects that escape with a backslash write it (BigQuery's
    ``'it\\'s'``), where the string then ends before the next backtick: else the backslash is
    the last of the string, as in the dialects that do not."""
    size = len(text)
    ends = [-1] * (size + 2)
    tick = size + 1
    for at in range(size - 1, -1, -1):
        char = text[at]
        if char == '`':
            tick = at
        after = text[at + 1 : at + 2]
        if char == '\\' and (after == '\\' or (after == mark and 0 <= ends[at + 2] < tick)):
            ends[at] = ends[at + 2]
        elif char != mark:
            ends[at] = ends[at + 1]
        else:
            ends[at] = ends[at + 2] if after == mark else at
    return ends


def _code_ends(text: str, strings: list[int]) -> list[int]:
    """For each place in ``text``, where code that starts there ends: the backtick that closes it,
    outside the strings (``strings``, from :func:`_closes`) and names it quotes, or -1 where none
    does. A backtick before a word that a later one closes quotes a name in the code (BigQuery's
    ``orders.`odd col` ``). Worked out once, from the end, so reading words takes time in their
    length, whatever quotes they hold."""
    size = len(text)
    shut = {"'": strings, '"': _closes(text, '"')}
    tick = [-1] * (size + 2)
    found = [-1] * (size + 2)
    for at in range(size - 1, -1, -1):
        char = text[at]
        tick[at] = at if char == '`' else tick[at + 1]
        if char in shut:
            # A quote that nothing closes quotes nothing: it is a character of the code.
            end = shut[char][at + 1]
            found[at] = found[end + 1] if end >= 0 else found[at + 1]
        elif char == '`':
            name = tick[at + 1] if _word_char(text[at + 1 : at + 2] or ' ') else -1
            found[at] = found[name + 1] if name >= 0 and found[name + 1] >= 0 else at
        else:
            found[at] = found[at + 1]
    return found


def _spans(text: str) -> str:
    """``text``, words that may hold code spans (``rows are kept only where `x` is 1``), as
    markdown: the code shown as code, and the rest, strings quoted in words whatever backticks
    they hold, as :func:`prose`. A quote inside a word is an apostrophe, which quotes nothing."""

    def words(part: str) -> str:
        found = prose(part)
        if not found:
            return ' ' if part[:1].isspace() or part[-1:].isspace() else ''
        return (' ' if part[:1].isspace() else '') + found + (' ' if part[-1:].isspace() else '')

    strings = _closes(text, "'")
    ends = _code_ends(text, strings)
    parts: list[str] = []
    at = start = 0
    while at < len(text):
        char = text[at]
        if char == "'" and not (at and _word_char(text[at - 1])):
            # A string quoted in words holds no code.
            at = max(strings[at + 1], at) + 1
        elif char == '`' and (end := ends[at + 1]) > at + 1:
            # Two spans side by side would be one run of backticks: a space keeps them apart.
            between = words(text[start:at]) or (' ' if parts else '')
            parts += [between, code(text[at + 1 : end])]
            at = start = end + 1
        else:
            at += 1
    return ''.join([*parts, words(text[start:])]).strip()


_CHAIN = re.compile(r'(?<![\w$."/])(?:"[^"]+"|[A-Za-z_][\w$]*)(?:\.(?:"[^"]+"|[A-Za-z_][\w$]*))+(?![\w$/])')
"""A dotted name, as SQL writes a column or a table (``shop.main."orders".amount``), not part of a
file's path."""
_PART = re.compile(r'"[^"]+"|[A-Za-z_][\w$]*')
_QUOTED = re.compile(r"'(?:[^']|'')*'")
_CODE = re.compile(r'(?<![\\`])(`+)(?!`).+?(?<!`)\1(?!`)')
"""A code span, not a backtick :func:`prose` escapes."""


def _split(part: str, pattern: re.Pattern[str] | None, inside: str, outside: str) -> list[tuple[str, str]]:
    """``part`` in pieces, those ``pattern`` matches of the kind ``inside``, the rest ``outside``."""
    found, at = [], 0
    for match in pattern.finditer(part) if pattern is not None else ():
        found += [(part[at : match.start()], outside), (match[0], inside)]
        at = match.end()
    return [*found, (part[at:], outside)]


_WORDS_QUOTED = re.compile(r"(?<![\w'])'(?:[^']|'')*'(?![\w'])")
"""A string quoted in words: a quote inside or at the end of a word is an apostrophe."""


def _pieces(line: str, paths: re.Pattern[str] | None) -> list[tuple[str, str]]:
    """``line``, a line of markdown, in pieces, each with what it holds: ``names`` that may be
    renamed, ``text`` that names nothing (a path ``paths`` matches, or a string quoted in code),
    or names that are ``unsure``: a string quoted in words may be a name or a value, and code
    whose quotes do not pair cannot be told apart at all."""
    found: list[tuple[str, str]] = []
    at = 0
    for span in [*_CODE.finditer(line), None]:
        words = line[at : span.start() if span else len(line)]
        for part, kind in _split(words, paths, 'text', 'names'):
            found.extend(
                _split(part, _WORDS_QUOTED, 'unsure', 'names') if kind == 'names' else [(part, kind)]
            )
        if span is None:
            break
        for part, kind in _split(span[0], paths, 'text', 'names'):
            if kind == 'names' and part.count("'") % 2:
                kind = 'unsure'
            found.extend(_split(part, _QUOTED, 'text', 'names') if kind == 'names' else [(part, kind)])
        at = span.end()
    return found


def _qualified(name: str, tables: Collection[str]) -> int:
    """How many parts of the dotted ``name`` are a relation of ``tables`` it is in, or 0. A
    relation's name has :data:`_MOST_PARTS` parts at most, so only those are read, and a long
    chain of names takes time in its length."""
    parts = [m[0].strip('"') for m in itertools.islice(_PART.finditer(name), _MOST_PARTS)]
    for end in range(len(parts), 1, -1):
        if '.'.join(parts[:end]).lower() in tables:
            return end
    return 0


_MOST_PARTS = 4
"""The most parts a relation's name has: a catalog, a database, a schema and a table."""


def _local(text: str, tables: Collection[str], paths: re.Pattern[str] | None = None) -> str:
    """``text``, a line of markdown, with each relation the warehouse qualifies
    (``shop.main.orders``) by the name the project gives it (``orders``), where ``tables`` holds
    the qualified name: what a column is, in the model's words, not where the warehouse keeps it.
    Only names in the pieces :func:`_pieces` says may be renamed are."""
    if not tables:
        return text

    def chain(match: re.Match[str]) -> str:
        end = _qualified(match[0], tables)
        return '.'.join(_PART.findall(match[0])[end - 1 :]) if end else match[0]

    pieces = _pieces(text, paths)
    return ''.join(_CHAIN.sub(chain, part) if kind == 'names' else part for part, kind in pieces)


def _named(texts: list[str], tables: Collection[str], paths: Collection[str]) -> list[str]:
    """``texts``, markdown shown together, with relations by the project's names (:func:`_local`),
    outside fenced blocks and the paths of ``paths``. A relation named where it cannot be renamed
    for certain (:func:`_pieces`), or escaped by :func:`prose`, keeps its qualified name in all of
    them, so it is named one way."""
    if not tables:
        return texts
    # A path in a directory is no name (:data:`_CHAIN`); one at the root may begin with a relation's.
    rooted = {f for p in paths if '/' not in p and _qualified(p, tables) for f in (p, prose(p))}
    skip = re.compile('|'.join(map(re.escape, sorted(rooted, key=len, reverse=True)))) if rooted else None
    shown: list[list[tuple[str, bool]]] = []
    for text in texts:
        fenced, lines = False, []
        for line in text.split('\n'):
            if _FENCE.match(line):
                fenced = not fenced
            lines.append((line, fenced))
        shown.append(lines)
    kept = set(tables)
    for line, inside in (line for lines in shown for line in lines):
        for part, kind in [] if inside else _pieces(line, skip):
            if kind == 'text':
                continue
            # A name prose escapes (an underscore at its edge) is not found as a name.
            plain = {m[0] for m in _CHAIN.finditer(part)}
            for match in _CHAIN.finditer(part.replace('\\_', '_')):
                end = _qualified(match[0], kept)
                if end and (kind == 'unsure' or match[0] not in plain):
                    kept.discard('.'.join(p.strip('"') for p in _PART.findall(match[0])[:end]).lower())
    return [
        '\n'.join(line if inside else _local(line, kept, skip) for line, inside in lines) for lines in shown
    ]


_LISTS = {'partition_by': 'partitions by', 'order': 'orders by', 'group': 'groups by'}


def _changed_filter(label: str, before: str, after: str, many: bool = False) -> str | None:
    """A filter of the clause ``label`` that reads otherwise at the head, said exactly in a few
    words of one number or of ``many``, or None."""
    from sqlglot import exp

    noun = _noun(label, many)
    # What the condition is on, as the noun has it: rows or groups are the number's own.
    owned = noun if noun.startswith('the ') else f'{"their" if many else "its"} {noun}'

    was, now = _parsed(before, None), _parsed(after, None)
    if was is None or now is None:
        return None
    first = (
        [c.sql(comments=False) for c in was.flatten()]
        if isinstance(was, exp.And)
        else [was.sql(comments=False)]
    )
    second = (
        [c.sql(comments=False) for c in now.flatten()]
        if isinstance(now, exp.And)
        else [now.sql(comments=False)]
    )
    gained = [c for c in second if c not in first]
    lost = [c for c in first if c not in second]
    # What is shown is shown whole, so it is what must fit.
    if gained and not lost and len(''.join(gained)) <= BRIEF:
        return f'{noun} now also need {" and ".join(code(c) for c in gained)}'
    if lost and not gained and len(''.join(lost)) <= BRIEF:
        return f'{noun} no longer need {" and ".join(code(c) for c in lost)}'
    if len(gained) != 1 or len(lost) != 1:
        return None
    if len(gained[0] + lost[0]) <= BRIEF:
        return f'{noun} now need {code(gained[0])} (was {code(lost[0])})'
    part = _part(lost[0], gained[0], None)
    if part is not None and part[0] and part[1] and len(part[0] + part[1]) <= BRIEF:
        return f'the condition on {owned} has {code(part[1])} where it had {code(part[0])}'
    listed = _listed_part(_parsed(lost[0], None), _parsed(gained[0], None))
    return f'the condition on {owned} {listed}' if listed is not None else None


def _listed_part(was: Any, now: Any) -> str | None:
    """Where two expressions differ only in a list that one has more of (a ``PARTITION BY`` that
    gains a column), what it gains or loses, in a few words, or None."""
    if was is None or now is None:
        return None
    for old, new in zip(was.walk(), now.walk(), strict=False):
        if type(old) is not type(new):
            return None
        for key, verb in _LISTS.items():
            a, b = old.args.get(key), new.args.get(key)
            if not isinstance(a, list) or not isinstance(b, list) or a == b:
                continue
            gained = [n for n in b if n not in a]
            lost = [n for n in a if n not in b]
            if [n for n in a if n not in lost] != [n for n in b if n not in gained]:
                return None
            rest = old.copy(), new.copy()
            rest[0].set(key, None)
            rest[1].set(key, None)
            items = gained or lost
            text = ', '.join(n.sql(comments=False) for n in items)
            if (gained and lost) or rest[0] != rest[1] or len(text) > BRIEF:
                return None
            return f'now also {verb} {code(text)}' if gained else f'no longer {verb} {code(text)}'
    return None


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
    and ``reason``, with ``package`` (its directory) for a file of an installed package."""
    unchecked: list[str] = field(default_factory=list)
    """The numbers that were not compared, each named with why: one Konstruct proposed at the base
    that it no longer proposes at the head though its column is still there (a measure the change
    adds over it now holds it), one computed from a model that could not be read at one side, and
    the rows of one said for its formula alone past such a model. No all clear while any is."""
    rows: list[dict[str, Any]] = field(default_factory=list)
    """The models whose row logic (a join or filter condition) the change alters, where no number
    the review lists shows it, and whose rows reach columns: ``relation``, ``path``, ``added`` and
    ``removed`` (the conditions, as SQL) and ``columns`` (how many columns, its own and those
    downstream, it reaches). No all clear while any is."""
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
    past_unread: list[tuple[str, str, bool]] = field(default_factory=list, repr=False)
    """The last of :attr:`unchecked`, those of a model that could not be read at one side, each as
    the number's name, the models it is computed from with the side each could not be read at, and
    whether its rows alone were not checked (its formula was)."""
    tables: set[str] = field(default_factory=set, repr=False, compare=False)
    """The relations of the graph by the names the warehouse qualifies them with, lower case,
    whose last part names no other relation, qualified or not: the comment names them by that
    part, as the models do."""
    examples: list[ModelSynthesis] | None = None
    """With ``--synthesise``, the verdict on each column of each model the change alters: proved
    unchanged, changed with the smallest data that shows it, or not found to change within the
    search's budget (:mod:`konstruct.analysis.synthesis`)."""
    _said: dict[tuple[tuple[str, ...], ...], _Rows] = field(
        default_factory=dict, init=False, repr=False, compare=False
    )
    """What a change does to rows, by the conditions it removes, adds and moves: worked out once
    for the numbers of this review that share them, and kept as long as the review."""

    def _share(self) -> None:
        """Let the numbers of the review work out what the change does to their rows once for
        all of them that share the same conditions (:meth:`MeaningChange._rows`)."""
        for change in self.changes:
            change._said = self._said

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
            and not self.rows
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
            found += f'; {self._not_read(new=False)[0]} could not be read'
        for part in self._unchecked(declared or inferred):
            found += f'; {part}'
        if self.rows:
            found += f'; row logic changed in {len(self.rows)} model{"s" if len(self.rows) != 1 else ""}'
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
            'rows': self.rows,
            'warehouse': self.warehouse,
            'command': self.command,
            'diff': (
                {'summary': self.diff.summary(), 'counts': self.diff.counts()}
                if self.diff is not None
                else None
            ),
            'notes': self.notes,
            **({'examples': [m.to_dict() for m in self.examples]} if self.examples is not None else {}),
        }

    def _examples(self) -> list[str]:
        """The verdicts of ``--synthesise``, model by model: each column that changes with the
        smallest data that shows it, then those proved unchanged and those not proved either way."""
        if not self.examples:
            return []
        lines = [
            '**Smallest data that shows each change** (made by Konstruct from the SQL, no warehouse):',
            '',
        ]
        for model in self.examples:
            lines.append(f'- {code(model.model)}: {prose(model.summary().split(": ", 1)[1])}')
            lines += [f'  - {prose(line)}' for line in model.lines()]
        return [*lines, '']

    def _not_read(self, *, new: bool = True) -> tuple[str, int]:
        """What could not be read, as the comment names it, and how many: each changed model of
        the project (with ``new``, called new where each is), and each installed package once,
        however many of its files changed."""
        own = [u for u in self.unreadable if 'package' not in u]
        packages = len({u['package'] for u in self.unreadable if 'package' in u})
        added = sum(1 for u in own if u.get('new'))
        said = [_models(len(own), 'new') if new and added == len(own) else _models(len(own))] if own else []
        if packages:
            said.append(f'{packages} installed package{"s" if packages != 1 else ""}')
        return ' and '.join(said), len(own) + packages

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
        self._share()
        declared, inferred = self.declared, self.inferred
        breaking = len(self.breaking)
        broken = f'{breaking} breaking change{"s" if breaking != 1 else ""}' if breaking else ''
        if not declared:
            if self.unread:
                found = self._unread()
                return found[:1].upper() + found[1:]
            parts = []
            if self.unreadable:
                which, count = self._not_read()
                parts.append(
                    f'{which} could not be read, so {"its" if count == 1 else "their"} numbers '
                    'were not checked'
                )
            named = self._named(inferred)
            parts += _naming(named)
            more = len(inferred) - len(named)
            if more:
                models = len({c.model for c in inferred if c not in named})
                where = f', in {models} models,' if more > MANY and models > 1 else ''
                parts.append(
                    f'{more} {"more " if named else ""}number{"s" if more != 1 else ""} computed in the SQL'
                    f'{where} may change meaning (check each)'
                )
            if broken:
                parts.append(broken)
            parts += self._unchecked(inferred, title=True)
            if self.rows and not inferred:
                parts.append(self._rows())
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
        for part in self._unchecked(declared, title=True):
            found += f'; {part}'
        return found

    def _unchecked(self, listed: Sequence[MeaningChange], title: bool = False) -> list[str]:
        """What :attr:`unchecked` holds, as the first line (with ``title``) or the summary says it,
        after the numbers ``listed``: the proposals no longer made, then the numbers computed past
        a model that could not be read."""
        proposals = len(self.unchecked) - len(self.past_unread)
        found = []
        if proposals:
            plural = 's' if proposals != 1 else ''
            if not title:
                found.append(f'{proposals} proposed number{plural} could not be compared')
            elif listed:
                found.append(
                    f'{proposals} more proposed number{plural} {"were" if plural else "was"} not compared'
                )
            else:
                found.append(f'{proposals} number{plural} Konstruct proposed could not be compared')
        return [*found, *self._past()]

    def _past(self) -> list[str]:
        """The numbers computed past a model that could not be read, counted: those not checked,
        then those whose rows alone were not."""
        found = []
        whole = sum(1 for _, _, rows in self.past_unread if not rows)
        if whole:
            found.append(
                f'{whole} number{"s" if whole != 1 else ""} computed past a model that could not be read '
                f'{"were" if whole != 1 else "was"} not checked'
            )
        rows = len(self.past_unread) - whole
        if rows:
            found.append(f'the rows of {rows} number{"s" if rows != 1 else ""} were not checked')
        return found

    def _past_unread(self) -> list[str]:
        """The numbers computed past a model that could not be read at one side, as the comment
        lists them: one line counting them, then collapsed by the models and the side, and by
        whether their rows alone were not checked, each named up to :data:`LISTED`."""
        groups: dict[tuple[str, bool], list[str]] = {}
        for name, sides, rows in self.past_unread:
            groups.setdefault((sides, rows), []).append(name)
        lines = []
        for (sides, rows), names in groups.items():
            count = len(names)
            listed = ', '.join(prose(n) for n in names[:LISTED])
            if count > LISTED:
                listed += f' and {count - LISTED} more'
            numbers = f'{count} number{"s" if count != 1 else ""}'
            said = (
                f'the rows of {numbers} come through {prose(sides)}, which could not be read, so they '
                'were not checked'
                if rows
                else f'{numbers} computed from {prose(sides)}, which could not be read, '
                f'{"were" if count != 1 else "was"} not checked'
            )
            lines.append(f'- {said[:1].upper()}{said[1:]}: {listed}.')
        return [
            f'**Not checked:** {"; ".join(self._past())}.',
            '',
            '<details><summary>The numbers not checked, by the models that could not be read</summary>',
            '',
            *lines,
            '',
            '</details>',
            '',
        ]

    def _rows(self) -> str:
        """The models whose row logic changed, as the first line says it: what changed, where it
        can be shown exactly, and how many columns it reaches."""
        reached = sum(int(r['columns']) for r in self.rows)
        columns = f'{reached} column{"s" if reached != 1 else ""}'
        if len(self.rows) == 1:
            row = self.rows[0]
            said = _exact(row['removed'], row['added'])
            what = f': {said}' if said is not None else ''
            return f'row logic changed in {code(row["relation"])}{what}, which reaches {columns}; check the numbers computed over its rows'
        names = ', '.join(code(r['relation']) for r in self.rows[:3]) + (
            f' and {len(self.rows) - 3} more' if len(self.rows) > 3 else ''
        )
        return f'row logic changed in {len(self.rows)} models ({names}), which reach {columns}; check the numbers computed over their rows'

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
            if not change.exact:
                continue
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
        each; and last, counted in one line and collapsed beneath it, the numbers computed past a
        model that could not be read."""
        return self._markdown()[0]

    def _paths(self) -> set[str]:
        """The files the review names: those of the change, and those on each number's way."""
        found = {str(r['path']) for r in [*self.rows, *self.unreadable]}
        found |= {f for c in self.changes for f in c.files}
        if self.diff is not None:
            found |= {*self.diff.files, *(r.path for r in self.diff.relations)}
        return found

    def _markdown(self, after: str = '', pointing: bool = True) -> tuple[str, str]:
        """:meth:`markdown`, and ``after``, markdown shown below it, with relations named alike in
        both (:func:`_named`). Where ``pointing``, a filter too long to show points to the
        engineers' details, unless the markdown is cut inside them."""
        self._share()
        below = after
        detail = self.diff.summary() if self.diff is not None else ''
        if self.quiet:
            listed = _listed(self.diff) if self.diff is not None else ''
            quiet = f'**Konstruct:** no business number changes meaning{f" ({listed})" if listed else ""}.\n'
            if self.examples:
                quiet += '\n' + '\n'.join(self._examples())
            text, after = _named([quiet, after], self.tables, self._paths())
            return text, after
        lines = [f'### Konstruct: {self.title()}', '']
        if self.unread and self.changes:
            lines += [f'**Not checked:** {self._unread()}.', '']
        # Each changed file of a package once, though a file of snapshots holds several.
        packages: dict[str, dict[str, None]] = {}
        for item in self.unreadable:
            if 'package' in item:
                packages.setdefault(item['package'], {})[item['path']] = None
        for package, paths in sorted(packages.items()):
            named = [code(Path(p).relative_to(package).as_posix()) for p in paths]
            more = f' and {len(named) - 3} more' if len(named) > 3 else ''
            files = (
                f'changed file {named[0]}'
                if len(named) == 1
                else f'{len(named)} changed files ({", ".join(named[:3])}{more})'
            )
            lines.append(
                f'- **Not checked:** Konstruct does not compare the models of the installed package '
                f'{code(package)}, so the numbers of its {files} were not checked.'
            )
        own = [item for item in self.unreadable if 'package' not in item]
        entries = Counter(item['path'] for item in own)
        for item in own:
            # A file that builds several relations, as one of several snapshots does, names each.
            label = (
                f'{code(item["relation"])} in {code(item["path"])}'
                if entries[item['path']] > 1
                else code(item['path'])
            )
            what = f'the new model {label}' if item.get('new') else f'{label} at the {item["side"]}'
            lines.append(
                f'- **Not checked:** Konstruct could not read {what} '
                f'({prose(item["reason"])}), so {"the numbers it computes were" if item.get("new") else "its numbers were"} not checked.'
            )
        proposed = self.unchecked[: len(self.unchecked) - len(self.past_unread)]
        for text in proposed:
            lines.append(f'- **Not checked:** {prose(text)}.')
        for row in self.rows:
            shows = 'the column-level changes show {}' if pointing and self.diff is not None else ''
            said = _rows(tuple(row['removed']), tuple(row['added']), ()).lines(False, shows)
            count = int(row['columns'])
            columns = f'{count} column{"s" if count != 1 else ""}'
            where = f'in {code(row["relation"])} ({code(row["path"])})'
            if len(said) <= 1:
                what = said[0] if said else 'a condition on its rows changes'
                lines.append(
                    f'- **Rows:** {where}, {what}; it reaches {columns}, and no number listed here shows it.'
                )
                continue
            lines.append(
                f'- **Rows:** {where}, the conditions on its rows change; they reach {columns}, '
                'and no number listed here shows them:'
            )
            lines += [f'  - {p}' for p in said]
        if self.unreadable or proposed or self.rows:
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
            lines += self._possible(possible, bool(declared), max(LISTED - len(shown), 0), pointing)
        lines += self._examples()
        engineers = self._engineers(detail)
        if engineers:
            lines += [
                '<details><summary>For engineers: column-level changes, dbt build command, notes</summary>',
                '',
            ]
            lines += [*engineers, '', '</details>', '']
        # Last, after every number that changes and the engineers' details, so that a comment cut
        # to its length drops the numbers that were not checked before any that change.
        if self.past_unread:
            lines += self._past_unread()
        if self.warehouse:
            ran = f'the data effect ran on {prose(self.warehouse)}, read only'
        else:
            ran = f'for the data effect, run {code(self.command)}'
        lines.append(f'<sub>Konstruct compared {code(self.base)} with {code(self.head)}; {ran}.</sub>')
        text, after = _named(['\n'.join(lines) + '\n', after], self.tables, self._paths())
        cut = '<sub>The rest is cut, as a pull request comment holds no more; `konstruct review` prints it whole.</sub>'
        found = fitted(text, LIMIT, cut)
        if pointing and not _holds(text, found):
            return self._markdown(below, False)
        return found, after

    def comment(self, gate: Gate | None = None, limit: int = COMMENT, more: str | None = None) -> str:
        """The pull request comment: the review as :meth:`markdown` gives it, then the gate's result
        when it failed or there is something to review, within ``limit`` characters. The review is
        cut first, at a line outside any fenced block, with each collapsed section it leaves open
        closed; then the gate's findings; and a line then says the rest is in the job summary, at
        ``more`` when given. A filter too long to show points to the engineers' details only where
        the comment holds them whole."""
        shown = gate.markdown() if gate is not None and (not gate.passed or not self.quiet) else ''
        found, review = self._comment(shown, limit, more, True)
        return found if _holds(review, found) else self._comment(shown, limit, more, False)[0]

    def _comment(self, gate: str, limit: int, more: str | None, pointing: bool) -> tuple[str, str]:
        """:meth:`comment` with the gate's findings ``gate``, and the review it cuts."""
        review, shown = self._markdown(gate, pointing)
        whole = f'{review.rstrip()}\n\n{shown}' if shown else review
        if len(whole) <= limit:
            return whole, review
        rest = (
            f'<sub>The rest is in the [job summary]({more}).</sub>'
            if more
            else '<sub>The rest is in the job summary.</sub>'
        )
        room = limit - len(rest) - 4
        if shown:
            shown = fitted(shown, max(room - len(review) - 2, room // 2))
            kept = fitted(review, room - len(shown) - 2)
            return f'{kept.rstrip()}\n\n{shown.rstrip()}\n\n{rest}\n', review
        return f'{fitted(review, room).rstrip()}\n\n{rest}\n', review

    def _possible(
        self, possible: list[MeaningChange], other: bool, room: int, pointing: bool = True
    ) -> list[str]:
        """The numbers Konstruct proposes from the SQL that may change meaning: in ``room`` lines,
        numbers alike sharing one (:func:`_together`), and the rest by model, collapsed; filters
        too long to show point to the engineers' details where ``pointing``."""
        count = len(possible)
        label = (
            f'{count}{" other" if other else ""} number{"s" if count != 1 else ""} computed in the SQL may '
            'change meaning (proposed by Konstruct, check each)'
        )
        # Numbers that share a line are cut together, never split between the list and the rest.
        groups = _together(possible, {name for name, _, rows in self.past_unread if rows})
        visible = groups[:room]
        # Past SHARED names, a line counts the rest of its numbers, listed with those not listed.
        rest = [c for members in visible for c in members[SHARED:]]
        rest += [c for members in groups[room:] for c in members]
        lines: list[str] = []
        if visible:
            lines += [f'**{label}:**', '', *self._grouped(visible, pointing), '']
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

    def _grouped(self, groups: list[list[MeaningChange]], pointing: bool = True) -> list[str]:
        """Numbers Konstruct proposes from the SQL, grouped by :func:`_together`, as list items: what
        the change does to each group said once (:meth:`MeaningChange.reasons`), each condition
        on a line of its own when several change, and the first :data:`SHARED` numbers named; a
        number whose data moved on its own, with how it moved."""
        lines: list[str] = []
        for members in groups:
            many = len(members) > 1
            parts, conditions = members[0].reasons(many, pointing)
            listed = len(conditions) > 1
            header = [f'the conditions on {"their" if many else "its"} rows change']
            said = [*parts, *(header if listed else conditions)]
            if many and (parts or not listed):
                said[0] = _each(said[0])
            moved = None if many else members[0].movement()
            if moved:
                said.append(prose(moved))
            more = len(members) - SHARED
            names = _members(members[:SHARED]) + (f', and {more} more listed below' if more > 0 else '')
            lines.append(f'- {names}: {"; ".join(said)}{":" if listed else "."}')
            lines += [f'  - {c}' for c in conditions] if listed else []
        return lines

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
            added, table = _added(self.diff)
            lines += [f'**Column-level changes:** {prose(detail)}', '']
            lines += [*added, *([''] if added else []), table]
        # Numbers composed down to the same sentences are said once, the first SHARED named.
        composed: dict[tuple[str, ...], list[MeaningChange]] = {}
        for change in self.changes:
            if change.english:
                composed.setdefault(tuple(change.english), []).append(change)
        for english, changes in composed.items():
            names = [f'**{prose(c.name)}**' for c in changes[:SHARED]]
            listed = f'{", ".join(names[:-1])} and {names[-1]}' if len(names) > 1 else names[0]
            if len(changes) > SHARED:
                listed = f'{", ".join(names)}, and {len(changes) - SHARED} more'
            each = 'each composed down to its sources' if len(changes) > 1 else 'composed down to its sources'
            lines += [*([''] if lines else []), f'{listed}, {each}:']
            lines += [f'- {_spans(_unlabelled(e))}' for e in english]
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


_ENGINEERS = '<details><summary>For engineers:'
"""How the engineers' details, which a filter too long to show points to, start."""


def _holds(whole: str, cut: str) -> bool:
    """Whether ``cut``, ``whole`` as a comment holds it, holds the engineers' details of ``whole``
    whole, or ``whole`` has none."""
    start = whole.find(_ENGINEERS)
    return start < 0 or whole[start : whole.find('\n</details>', start)] in cut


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


_MONEY = re.compile(
    r'\b(amount|revenue|sales|total|price|cost|value|profit|margin|spend|balance|fee|tax|income|gmv|arr|mrr|ltv)s?\b'
)
_LABEL_WORDS = re.compile(r'\b(type|code|id|key|flag|status|category|name|label|is|has)\b')


def _weight(name: str) -> int:
    """Among numbers alike in all else, which a reader looks at first: an amount of money or a
    total before other numbers, and those before what reads as a label (a type, a code, a flag)."""
    lowered = name.lower()
    if _MONEY.search(lowered):
        return 0
    return 2 if _LABEL_WORDS.search(lowered) else 1


def _said(change: MeaningChange) -> str:
    """The change to a number in its readers' words, as markdown: each sentence short enough to
    read whole, and what the change does to it in a few words where none is."""
    kept = [found for p in change.plain if (found := _short(_unlabelled(p), SENTENCE)) is not None]
    if not kept:
        return change.brief()
    said = '; '.join(_spans(k) for k in kept)
    return said + ('; and more, too long to show here' if len(kept) < len(change.plain) else '')


def _naming(named: list[MeaningChange]) -> list[str]:
    """The numbers the first line names, each with what the change does to it, a phrase said once:
    numbers of one name that change alike in several models are one name, numbers that change
    alike are named together, and a number's model is beside its name where another it names has
    the same name and changes otherwise."""
    groups: dict[tuple[str, str], list[MeaningChange]] = {}
    for change in named:
        groups.setdefault((change.short.lower(), change.brief()), []).append(change)
    names = [short for short, _ in groups]
    said: dict[str, list[str]] = {}
    for (_, brief), changes in groups.items():
        short = prose(changes[0].short)
        if len(changes) > 1:
            name = f'{short} (in {len(changes)} models)'
        elif names.count(changes[0].short.lower()) > 1 and changes[0].model:
            name = f'{short} ({code(changes[0].model)})'
        else:
            name = short
        said.setdefault(brief, []).append(name)
    return [
        f'{" and ".join([", ".join(names[:-1]), names[-1]] if len(names) > 1 else names)}: {brief}'
        for brief, names in said.items()
    ]


def _computed(count: int, declared: list[MeaningChange]) -> str:
    """How many numbers computed in the SQL, other than the declared ones, as a first line says it."""
    other = 'other ' if declared else ''
    return f'{count} {other}number{"s" if count != 1 else ""} computed in the SQL'


def _models(count: int, kind: str = 'changed') -> str:
    return f'{count} {kind} model{"s" if count != 1 else ""}'


def _unmark(line: str) -> str:
    """A markdown line as plain text."""
    line = line.replace('**', '').replace(_JOINER, '').replace('&lt;', '<').replace('&gt;', '>')
    line = line.replace('&#64;', '@').replace('\\[', '[').replace('\\]', ']').replace('\\~', '~')
    line = line.replace('\\\\', '\\').replace('&amp;', '&')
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


def _unread_files(
    root: Path, changed: Diff, graph: Graph, base: str, head: str | None, user_settings: bool = True
) -> list[dict[str, Any]]:
    """The changed SQL files in the model or snapshot paths of a dbt project, or of a package
    installed in it, that no model or snapshot was read from, as the models the change alters that
    could not be read are: a change Konstruct did not read is no all clear. A file of the project is
    named for each side, of the commits ``base`` and ``head`` (None for the working tree), where it
    is and that side read nothing from it: not one the base read a model or snapshot from, as one
    the change disables, moves or deletes was, nor one dbt disables at the head. With
    ``user_settings`` false, the projects are read without the user's own dbt settings, as the
    review reads both sides."""
    from konstruct.analysis.diff import _configured, _trusted, file_at, run_git
    from konstruct.inputs import dbt
    from konstruct.inputs.dbt_commit import _snapshots
    from konstruct.inputs.dialect import Rendering

    here = root.resolve()
    top = Path(run_git(root, 'rev-parse', '--show-toplevel').strip()).resolve()
    bases: list[tuple[Path, str, DbtProject | None, Path | None, str]] = []
    for project in dbt.find_projects(root):
        project.user_settings = user_settings
        bases += [
            (b.resolve(), _NOT_READ, project, None, k)
            for k in ('model', 'snapshot')
            for b in project.paths.get(k, [])
        ]
        # A folder of packages that leads outside the repository holds none of its files: nothing
        # in it is listed or read.
        for installed in (i.resolve() for i in project.installs if i.resolve().is_relative_to(top)):
            # The packages installed at either side: those in the tree, and those of changed files,
            # which the change may have removed whole.
            folders = set(installed.iterdir()) if installed.is_dir() else set()
            for path in changed.files:
                if (top / path).is_relative_to(installed) and (top / path) != installed:
                    folders.add(installed / (top / path).relative_to(installed).parts[0])
            for folder in sorted(folders):
                # A package is read from a regular file of its own folder, as a profile is
                # (dbt.profile_paths), never through a link, which may lead outside the repository.
                if folder.is_symlink():
                    continue
                written = folder / 'dbt_project.yml'
                try:
                    mode: int | None = os.lstat(written).st_mode
                except OSError:
                    mode = None
                if mode is not None and not stat.S_ISREG(mode):
                    continue
                # A package the change removed is read from its dbt_project.yml at the base.
                text = None if mode is not None else file_at(top, base, written.relative_to(top).as_posix())
                read_in = (
                    dbt.read_project(folder, text=text) if mode is not None or text is not None else None
                )
                if read_in is not None:
                    bases += [
                        (b.resolve(), _PACKAGE_NOT_READ, None, folder.resolve(), k)
                        for k in ('model', 'snapshot')
                        for b in read_in.paths.get(k, [])
                    ]
    # The files each side read a model or snapshot from, or found to hold only what dbt disables
    # there: those the diff compared, at both; at the base, those the commit's files hold, which its
    # world is read from; at the head, those dbt disables, which the graph leaves out.
    compared = {str(r.path) for r in changed.relations}
    read = {'base': set(compared), 'head': set(compared)}
    candidates = []
    for path, status in sorted(changed.files.items()):
        try:
            relative = (top / path).relative_to(here).as_posix()
        except ValueError:
            continue
        if not relative.endswith('.sql') or relative in compared:
            continue
        where = next(
            (
                (why, project, package, kind)
                for b, why, project, package, kind in bases
                if (here / relative).is_relative_to(b)
            ),
            None,
        )
        if where is not None:
            candidates.append((relative, status, *where, path))
    # The target and vars the build read, from the konstruct.toml at the root, as a diff reads them.
    settings = _configured(root)
    target = settings.dbt_target if settings is not None else None
    given = {**(settings.dbt_vars if settings is not None else {}), **dbt.built_vars(graph)}
    trusted = _trusted(settings)
    rendering = Rendering(graph.meta)
    for project in {id(c[3]): c[3] for c in candidates if c[3] is not None}.values():
        own = [
            (here / c[0]).relative_to(project.root.resolve()).as_posix()
            for c in candidates
            if c[3] is project
        ]
        at = project.root.resolve().relative_to(here)
        read['base'] |= {(at / p).as_posix() for p in _read_at(project, top, base, own, trusted)}
        read['head'] |= {
            (at / p).as_posix()
            for p in _disabled_at(project, top, head, own, target, given, rendering, trusted)
        }
    found = []
    for relative, status, reason, _, package, kind, path in candidates:
        sides = [
            side
            for side in ('base', 'head')
            # A file is at the base unless the change adds it, and at the head unless it deletes it.
            if not (side == 'base' and status == 'A')
            and not (side == 'head' and status == 'D')
            and relative not in read[side]
        ]
        if not sides:
            continue
        # The relation a file builds: a model is named for its file, a snapshot by its block, one
        # entry for each block of a file that holds several, as the snapshots read are.
        text = file_at(top, base if status == 'D' else head, path) if kind == 'snapshot' else None
        names = [name for name, _ in _snapshots(text or '')] or [Path(relative).stem]
        for name in names:
            entry = {
                'path': relative,
                'relation': name,
                'side': ' and '.join(sides),
                'reason': reason,
                'new': status == 'A',
            }
            found.append(
                entry if package is None else {**entry, 'package': package.relative_to(here).as_posix()}
            )
    return found


def _disabled_at(
    project: DbtProject,
    top: Path,
    ref: str | None,
    paths: list[str],
    target: str | None,
    given: Mapping[str, Any],
    rendering: Rendering,
    trusted: bool,
) -> set[str]:
    """The files among ``paths`` (from the project's root) that hold only models or snapshots dbt
    disables at the commit ``ref``, or in the working tree with None, read as the build reads them:
    for the ``target`` configured, the adapter the build rendered for (``rendering``: that of
    the side's profile, else the dialect given or the repository's adapter) and with the vars it
    was ``given``, with the macros of its macro paths elsewhere in the folder built, and the files
    outside the project (a macro path above the folder built, a link out of it) only once it is
    ``trusted``."""
    from konstruct.inputs import dbt
    from konstruct.inputs.dbt_commit import disabled, project_at, write_macro_paths

    def read(side: DbtProject) -> set[str]:
        adapter = rendering.adapter(side, target)
        keep = dbt.kept_files(side, trusted)
        return disabled(side, paths, keep, target=dbt.target_name(side, target), vars=given, adapter=adapter)

    if ref is None:
        if not (trusted and project.above):
            return read(project)
        # A copy, as the review reads the project it was given for the rest of what it says.
        above = replace(project, paths=dict(project.paths))
        above.read_above()
        return read(above)
    with project_at(project, top, ref, lambda there, settings: _needed(there, paths, settings)) as there:
        if there is None:
            return set()
        write_macro_paths(project, there, top, ref, trusted)
        return read(there)


def _read_at(project: DbtProject, top: Path, ref: str, paths: list[str], trusted: bool) -> set[str]:
    """The files among ``paths`` (from the project's root) that the commit ``ref`` holds and its
    world reads a model or snapshot from, as a manifest made from its files does, whether dbt builds
    or disables what each holds (:func:`konstruct.inputs.dbt_commit.read_from`), reading the files
    outside the project only once it is ``trusted``."""
    from konstruct.inputs import dbt
    from konstruct.inputs.dbt_commit import project_at, read_from

    with project_at(project, top, ref, lambda there, settings: set(paths).__contains__) as there:
        return set() if there is None else read_from(there, paths, dbt.kept_files(there, trusted))


def _needed(project: DbtProject, paths: list[str], settings: frozenset[str]) -> Callable[[str], bool]:
    """Whether a file of ``project`` (a path from its root) is one that tells whether dbt disables
    the models and snapshots of ``paths``: those files themselves, the project's settings, the
    YAML of its paths, its macros and those of the packages installed in it, with their settings.
    Nothing else, such as a seed or a folder of data, is read."""
    root = project.root.resolve()
    folders = {
        kind: [b.resolve().relative_to(root).as_posix() for b in bases if b.resolve().is_relative_to(root)]
        for kind, bases in project.paths.items()
    }

    def inside(name: str, kind: str | None = None) -> bool:
        return any(
            f == '.' or name.startswith(f + '/')
            for k, listed in folders.items()
            if kind is None or k == kind
            for f in listed
        )

    wanted = set(paths) | settings

    def needed(name: str) -> bool:
        if name in wanted:
            return True
        if name.startswith('dbt_packages/'):
            # A package's settings and macros, as the renderer reads an installed package's.
            parts = name.split('/')
            return (len(parts) == 3 and parts[2] == 'dbt_project.yml') or (
                len(parts) > 3 and parts[2] == 'macros' and name.endswith('.sql')
            )
        if name.endswith(('.yml', '.yaml')):
            return inside(name)
        return name.endswith('.sql') and inside(name, 'macro')

    return needed


_NOT_READ = 'no model or snapshot was read from it'
_PACKAGE_NOT_READ = 'the models of an installed package are not compared'


def review(
    graph: Graph,
    root: Path,
    *,
    base: str | None = None,
    head: str | None = None,
    cache: bool = True,
    packages: Mapping[Path, Sequence[Package]] | None = None,
    user_settings: bool = True,
) -> Review:
    """The review of the change from ``base`` (default: the merge base with main) to ``head``
    (default: the working tree, whose meaning is read at HEAD), given the graph at the head.
    ``packages`` are the dbt packages fetched for a project, by its resolved directory, which the
    changed models are rendered with at both sides; with ``user_settings`` false, both sides are
    read without the user's own dbt settings, as for a fetched pull request.

    Raises:
        konstruct.analysis.diff.DiffError: The project is not in a git repository, a ref names no
            commit, or the project at either could not be built.
    """
    from konstruct.analysis.diff import default_base, diff, resolve_ref, run_git
    from konstruct.analysis.timeline import compare_worlds
    from konstruct.inputs import dbt

    root = Path(root)
    base_ref = base or default_base(root)
    changed = diff(graph, root, base=base, head=head, packages=packages, user_settings=user_settings)
    compared = compare_worlds(
        root, base_ref, head or 'HEAD', graph=graph, cache=cache, user_settings=user_settings
    )
    world, notes = compared.changes, compared.notes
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
            'new': r.status == 'added',
        }
        for r in changed.relations
        if r.unread
    ]
    base_commit = resolve_ref(root, base_ref)
    head_commit = resolve_ref(root, head) if head else None
    unreadable += _unread_files(root, changed, graph, base_commit, head_commit, user_settings)
    result = Review(
        base=changed.base,
        head=changed.shown_head,
        breaking=[
            {'relation': label, 'column': c.column, 'breaks': c.breaks} for label, c in changed.breaking
        ],
        unread=unread,
        unreadable=unreadable,
        notes=notes,
        base_commit=base_commit,
        head_commit=head_commit,
        diff=changed,
    )
    # A relation is named by its last part only where no other relation has that name, qualified
    # or not, at the head or, removed by the change, at the base.
    names = {str(n.relation or n.name).lower() for n in graph.relations()}
    names |= {r.label.lower() for r in changed.relations if r.status == 'removed'}
    result.tables = _unique_tables(names)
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
    unreadable_paths = {str(r['path']): r for r in unreadable if r['side'] != 'base and head'}
    # A formula that names a relation at or past such a model, at either side, is composed only as
    # far as it there, and reads as changed against one composed to source whether or not it is.
    past = _past_unread(graph, changed)
    # A number's formula or rows change through a file of the change on its way, or through what
    # reaches every model without being on any way: a macro, the project's configuration, a source's
    # YAML. With none of those changed, a number with no altered model on its way reads differently
    # only because of how it was read, and is left out.
    reached = _indirect(changed, {_path(n) for n in altered.values()})
    renames = _renamed_models(root, graph, changed, base_ref, head or 'HEAD')
    from konstruct.analysis.lock import Pinner

    head_side = _Head(
        Pinner(graph, Path(str(graph.meta.get('root') or root)), None),
        frozenset(
            column.id
            for relation in changed.relations
            if relation.node_id in graph.nodes
            for change in relation.columns
            if change.change == 'added' and (column := graph.column(str(relation.node_id), change.column))
        ),
        {str(relation.node_id): relation.before for relation in changed.relations if relation.node_id},
    )
    set_aside: set[str] = set()
    partial: list[MeaningChange] = []
    past_unread: list[tuple[str, str, str, bool]] = []
    for item in world:
        if item.kind == 'metric' and item.status == 'removed' and (item.before or {}).get('proposed'):
            # A number Konstruct no longer proposes whose column is still there was not compared.
            kept = [c for c in (item.before or {}).get('columns') or [] if _resolves(graph, str(c))]
            if kept:
                result.unchecked.append(
                    f'{item.name} is no longer proposed as a number at the head, though {kept[0]} '
                    'is still there, so it was not checked'
                )
        meaning = _meaning(
            graph, item, altered, dialect if isinstance(dialect, str) else None, changed, renames, head_side
        )
        if meaning is None or any(c.rpartition('.')[0] in unchecked for c in meaning.columns):
            continue
        lost = [unreadable_paths[f] for f in meaning.files if f in unreadable_paths]
        if lost:
            # Computed past a model that could not be read at one side: what it reads of that model
            # is composed so far there and in full at the other side. A formula composed to source
            # at both is compared; its rows, which come through that model, are not.
            set_aside.add(meaning.name)
            sides = _sides(lost)
            formula = (
                _meaning(
                    graph,
                    _without_rows(item),
                    altered,
                    dialect if isinstance(dialect, str) else None,
                    changed,
                    renames,
                    head_side,
                )
                if 'formula' in meaning.fields and not _names_past(item, past, dialect)
                else None
            )
            if formula is None:
                past_unread.append((_set_aside(meaning.name, sides), meaning.name, sides, False))
                continue
            meaning = formula
            partial.append(meaning)
            past_unread.append(
                (
                    f'the rows of {meaning.name} come through {sides}, which could not be read, so they '
                    'were not checked',
                    meaning.name,
                    sides,
                    True,
                )
            )
        if (
            meaning.traced
            and not meaning.files
            and not reached
            and meaning.status == 'changed'
            and set(meaning.fields) <= {'formula', 'rows'}
        ):
            continue
        result.changes.append(meaning)
    if unreadable_paths:
        # A number that reads alike at both sides, or whose change says nothing of its meaning, is
        # no more checked past such a model than one that reads otherwise.
        named = set_aside | {c.name for c in result.changes}
        numbers = {**compared.before.metrics, **compared.after.metrics}
        for name in sorted(set(compared.before.metrics) | set(compared.after.metrics)):
            columns = [str(c) for c in numbers[name].get('columns') or []]
            if name in named or not columns or any(c.rpartition('.')[0] in unchecked for c in columns):
                continue
            lost = _lost(graph, head_side.pinner, columns, unreadable_paths)
            if lost:
                past_unread.append((_set_aside(name, _sides(lost)), name, _sides(lost), False))
    # The proposals first, so the numbers past a model that could not be read are the last.
    result.unchecked += [text for text, *_ in past_unread]
    result.past_unread = [(name, sides, rows) for _, name, sides, rows in past_unread]
    result.changes.sort(key=MeaningChange.rank)
    # A number said for its formula alone shows nothing of its rows, so the row logic the change
    # alters on its way is still listed.
    shown = {f for c in result.changes if c not in partial for f in c.files}
    result.rows = [
        row
        for row in _row_changes(graph, changed)
        if row['path'] not in shown and row['relation'] not in unchecked
    ]
    return result


def _without_rows(change: WorldChange) -> WorldChange:
    """``change`` with the rows of its number set aside at both sides, as the same, and with
    nothing said of them."""
    said = set(change.worded.get('rows', []))
    return replace(
        change,
        before={**(change.before or {}), 'rows': []},
        after={**(change.after or {}), 'rows': []},
        fields={k: v for k, v in change.fields.items() if k != 'rows'},
        english=[s for s in change.english if s not in said],
        worded={k: v for k, v in change.worded.items() if k != 'rows'},
    )


def _past_unread(graph: Graph, changed: Diff) -> set[str]:
    """The relations, named in full and in lower case, of the models the change alters that could
    not be read at one side and of those built from them, directly or through others."""
    ids = {str(r.node_id) for r in changed.relations if r.unread and len(r.unread) == 1 and r.node_id}
    ids |= {d for i in list(ids) if i in graph.nodes for d in _downstream(graph, i)}
    return {(node.relation or node.name).lower() for i in ids if (node := graph.nodes.get(i)) is not None} - {
        ''
    }


def _names_past(change: WorldChange, past: set[str], dialect: Any) -> bool:
    """Whether the formula of ``change`` at either side names a relation of ``past``
    (:func:`_past_unread`), so it is composed only as far as it: a column qualified with the
    relation's name, or with its last parts (``mid`` or ``main.mid`` for ``shop.main.mid``). A
    formula that cannot be read may name one."""
    import sqlglot
    from sqlglot import exp

    from konstruct.core.sql import PARSE_ERRORS

    for side in (change.before, change.after):
        if not side or not (formula := side.get('formula')):
            continue
        try:
            tree = sqlglot.parse_one(_plain(str(formula)), read=dialect if isinstance(dialect, str) else None)
        except PARSE_ERRORS:
            return True
        for column in tree.find_all(exp.Column):
            named = '.'.join(p for p in (column.catalog, column.db, column.table) if p).lower()
            if named and any(r == named or r.endswith(f'.{named}') for r in past):
                return True
    return False


def _lost(
    graph: Graph, pinner: Pinner, columns: list[str], unreadable: Mapping[str, dict[str, Any]]
) -> list[dict[str, Any]]:
    """The models of ``unreadable`` (by their path) on the way of the number the columns
    ``columns`` name hold (:func:`_way`)."""
    from konstruct.analysis.query import QueryError, resolve_one

    found: dict[str, dict[str, Any]] = {}
    for label in columns:
        try:
            column = resolve_one(graph, label)
        except QueryError:
            continue
        for node in _way(graph, column, label, pinner):
            if (path := _path(node)) in unreadable:
                found.setdefault(path, unreadable[path])
    return list(found.values())


def _sides(unread: list[dict[str, Any]]) -> str:
    """The models ``unread`` (of :attr:`Review.unreadable`) by name and the side each could not be
    read at, up to :data:`LISTED` of them, then counted."""
    said = [f'{r["relation"]} at the {r["side"]}' for r in unread]
    if len(said) > LISTED:
        return f'{", ".join(said[:LISTED])} and {len(said) - LISTED} more'
    return ' and '.join(said)


def _set_aside(name: str, sides: str) -> str:
    return f'{name} is computed from {sides}, which could not be read, so it was not checked'


def _row_changes(graph: Graph, changed: Diff) -> list[dict[str, Any]]:
    """The models whose join or filter conditions the change alters and whose rows reach columns,
    with each condition that reads otherwise once comments, the readings of a table, a table the
    change renames with the same columns and a condition rewritten to keep the same rows are set
    aside. Each model's conditions are read in its own dialect, as the diff read them."""
    from konstruct.inputs.dialect import dialect_of

    found = []
    for relation in changed.relations:
        if not relation.conditions_added and not relation.conditions_removed:
            continue
        dialect = dialect_of(graph, relation.node_id)
        impact = relation.rows_impact or {}
        target = (impact.get('target') or {}).get('id')
        columns = graph.columns_of(target) if target and target in graph.nodes else []
        # A left join the change adds to a relation unique on its key keeps every row. The
        # column-level review lists a join by its ON alone, so the join is named for each relation
        # it reads, as the world names it, and what of it is kept is left out after.
        joins = {
            f'LEFT JOIN: {side.strip().rpartition(".")[0]}'
            for c in relation.conditions_added
            if c.startswith('LEFT JOIN ON: ')
            for part in _conjuncts(c)
            if part.count(' = ') == 1
            for side in part.split(' = ')
            if '.' in side.strip()
        }
        kept = [
            c
            for c in _without_kept_joins(
                graph,
                relation.conditions_removed,
                [*relation.conditions_added, *sorted(joins)],
                [graph.label(c) for c in columns],
            )
            if c not in joins
        ]
        renumbered = _renumbered(relation.conditions_removed, kept)
        # Where a condition stands against a QUALIFY or a LIMIT of the model is compared: its
        # conditions at the head, and at the base those less what the change adds, with what it
        # removes.
        node = graph.nodes.get(str(relation.node_id)) if relation.node_id else None
        now = [str(c) for c in node.attrs.get('conditions') or []] if node is not None else list(kept)
        was = [c for c in now if c not in relation.conditions_added] + list(relation.conditions_removed)
        steps = _deciding({'rows': was}, {'rows': now}, dialect)
        old = _condition_keys(relation.conditions_removed, renumbered, steps)
        new = _condition_keys(kept, renumbered, steps)
        removed, added = _renamed(
            [r for r in old if r not in new], [a for a in new if a not in old], graph, changed
        )
        removed, added = _alike(removed, added, dialect)
        if not removed and not added:
            continue
        own = len(columns)
        downstream = impact.get('columns') or []
        reached = own + (len(downstream) if isinstance(downstream, list) else int(downstream))
        if not reached:
            continue
        from konstruct.analysis.english import Plain

        conditions = [_plain(c) for c in (*removed, *added)]
        plain = Plain(dialect, [t for c in conditions for t in Plain.tables(_bare(c), dialect)])
        found.append(
            {
                'relation': relation.label,
                'path': relation.path,
                'removed': [_unlabelled(plain.sql(_plain(r))) for r in removed],
                'added': [_unlabelled(plain.sql(_plain(a))) for a in added],
                'columns': reached,
            }
        )
    return found


_QUALIFIER = re.compile(r'(?<![\w$])([A-Za-z_][\w$]*)\.(?=["`]?[A-Za-z_][\w$]*["`]?(?![\w$."`#]))')
"""The table a column is named by, as in ``shop.main.orders.amount``: the part before the column."""


_RELATION = re.compile(r'(^[A-Z ]*JOIN: (?:[\w$]+\.)*|#\((?:[\w$]+\.)*)([A-Za-z_][\w$]*)(?=\)|$)')
"""A relation named whole, by the last part of its name: the joined relation of ``LEFT JOIN:
shop.main.lines`` and the model a source is read through in ``"orders#(shop.main.lines)"``."""


def _renamed(
    removed: list[str], added: list[str], graph: Graph, changed: Diff
) -> tuple[list[str], list[str]]:
    """``removed`` and ``added`` with a table the change renames read alike at both: a relation the
    change adds, and one named at the base that the head no longer has, are both named
    ``renamed``, as what each holds is compared where it is computed."""
    new = {r.label.rpartition('.')[2] for r in changed.relations if r.status == 'added'}
    present = {n.name for n in graph.relations()}

    def gone(name: str) -> bool:
        return name in new or name not in present

    def alike(condition: str, names: set[str]) -> str:
        # A relation named whole is set apart first: its schema is no table of a column.
        out, last = [], 0
        for m in _RELATION.finditer(condition):
            out += [qualified(condition[last : m.start()], names), m[1], 'renamed' if m[2] in names else m[2]]
            last = m.end()
        return ''.join([*out, qualified(condition[last:], names)])

    def qualified(text: str, names: set[str]) -> str:
        return _QUALIFIER.sub(lambda m: 'renamed.' if m[1] in names else m[0], text)

    def named(condition: str) -> list[str]:
        whole = [m[2] for m in _RELATION.finditer(condition)]
        return whole + [m[1] for m in _QUALIFIER.finditer(_RELATION.sub(' ', condition))]

    olds = {n for c in removed for n in named(c) if gone(n)}
    news = {n for c in added for n in named(c) if n in new}
    if not olds or not news:
        return removed, added
    before, after = [alike(c, olds) for c in removed], [alike(c, news) for c in added]
    return [c for c, k in zip(removed, before, strict=True) if k not in after], [
        c for c, k in zip(added, after, strict=True) if k not in before
    ]


def _renamed_models(root: Path, graph: Graph, changed: Diff, base: str, head: str) -> dict[str, str]:
    """The models the change renames word for word, each by its relation at the base to its
    relation at the head: a SQL file the change removes whose text, as it was at ``base``, is the
    text of exactly one model the change adds, as it is at ``head``. dbt names a model by its
    file, so the base built it beside the new one under the old file's name."""
    from konstruct.analysis.diff import file_at, run_git

    added = [
        (node, r.path)
        for r in changed.relations
        if r.status == 'added' and r.kind == 'model' and r.node_id and (node := graph.nodes.get(r.node_id))
    ]
    if not added:
        return {}
    top = Path(run_git(root, 'rev-parse', '--show-toplevel').strip()).resolve()
    prefix = Path(root).resolve().relative_to(top)

    def at(ref: str, path: str) -> str | None:
        return file_at(top, ref, (prefix / path).as_posix() if str(prefix) != '.' else path)

    texts = [(node, at(head, path)) for node, path in added]
    found = {}
    for path in changed.paths:
        if not path.endswith('.sql') or at(head, path) is not None or (text := at(base, path)) is None:
            continue
        same = [node for node, other in texts if other == text and node.relation]
        if len(same) == 1:
            relation = str(same[0].relation)
            old = f'{relation.rpartition(".")[0]}.{Path(path).stem}'.lstrip('.')
            if old != relation and graph.node_for_relation(old) is None:
                found[old] = relation
    return found


def _as_renamed(facts: dict[str, Any], renames: dict[str, str]) -> dict[str, Any]:
    """``facts`` with each relation of ``renames`` named by its new name in their formula and rows."""
    if not renames:
        return facts
    pattern = re.compile(
        r'(?<![\w$."`])('
        + '|'.join(re.escape(old) for old in sorted(renames, key=len, reverse=True))
        + r')(?![\w$])'
    )

    def renamed(text: Any) -> Any:
        return pattern.sub(lambda m: renames[m[1]], text) if isinstance(text, str) else text

    return {
        **facts,
        'formula': renamed(facts.get('formula')),
        'rows': [renamed(r) for r in facts['rows']]
        if isinstance(facts.get('rows'), list)
        else facts.get('rows'),
    }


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


_MACRO = re.compile(r'\bKONSTRUCT_MACRO\(', re.IGNORECASE)


def _unlabelled(text: str) -> str:
    """``text`` as a reader is shown it: each table by its name, without the reading of it, a name
    with the dots and quotes a reading's label escapes, and a macro Konstruct could not render by
    what it is rather than by its placeholder."""
    text = _ESCAPED.sub(lambda m: '.' if m[0].lower() == '%2e' else '"', text)
    return _MACRO.sub('unrendered_macro(', _LABEL.sub(r'\2', text))


_ESCAPED = re.compile(r'(?<=[\w"])%(?:2e|22)(?=[\w"])', re.IGNORECASE)
"""A dot or a double quote as a reading's label escapes it inside a name (``orders%2eid``)."""


def _added(diff: Diff) -> tuple[list[str], str]:
    """The columns ``diff`` adds with nothing downstream, as one line for each relation with
    every name, and the column-level table without them: a row for each would be empty but for
    its name."""
    from konstruct.analysis.diff import code_cell

    lines, rows = [], set()
    for relation in diff.relations:
        added = [
            c.column for c in relation.columns if c.change == 'added' and not (c.impact or {}).get('total')
        ]
        if not added:
            continue
        count = len(added)
        names = ', '.join(code(c) for c in added[:ADDED])
        more = f' and {count - ADDED} more' if count > ADDED else ''
        lines.append(
            f'- {count} column{"s" if count != 1 else ""} added to {code(relation.label)}: {names}{more}'
        )
        rows |= {f'| {code_cell(f"{relation.label}.{c}")} | added |  |  |' for c in added}
    kept = [line for line in diff.markdown().split('\n')[1:] if line not in rows]
    table = _table('\n'.join(kept).strip())
    # A table left with its header alone says nothing.
    table = re.sub(r'^\| Column \| Change \| Detail \| Downstream \|\n\|[-|]+\|(?:\n\n|\n?$)', '', table)
    return lines, table


def _table(markdown: str) -> str:
    """The column-level review as a reader is shown it (:func:`_unlabelled`), without SQL
    comments, and without a row whose two sides then read alike or a condition removed and added
    alike: what tells them apart is not shown, so the row would say nothing changed."""
    lines = [_unlabelled(re.sub(r'\s*/\*.*?\*/', '', line)) for line in markdown.split('\n')]
    changed = re.compile(
        r'^\| (?P<name>.+?) \| changed \| (?P<before>`+ ?.*? ?`+) → (?P<after>`+ ?.*? ?`+) \|'
    )
    condition = re.compile(r'^\| (?P<name>.+?) rows \| condition (?P<how>added|removed) \| (?P<body>.*?) \|')
    found = {(m['name'], m['how'], m['body']) for line in lines if (m := condition.match(line))}
    kept = []
    for line in lines:
        same = changed.match(line)
        if same is not None and same['before'] == same['after']:
            continue
        moved = condition.match(line)
        if moved is not None:
            other = 'removed' if moved['how'] == 'added' else 'added'
            if (moved['name'], other, moved['body']) in found:
                continue
        kept.append(line)
    return '\n'.join(kept)


def _meaning(
    graph: Graph,
    change: WorldChange,
    altered: dict[str, Node],
    dialect: str | None,
    changed: Diff | None = None,
    renames: dict[str, str] | None = None,
    head: _Head | None = None,
) -> MeaningChange | None:
    """``change`` as a change of meaning, or None when it is not one: not a metric, a metric
    added, or one whose changed facts say nothing of what it means. ``renames`` names each model
    the change renames word for word by its new name (:func:`_renamed_models`); ``head`` is
    what the review composes conditions with at the head (:class:`_Head`)."""
    from konstruct.analysis.english import Plain

    facts = change.facts
    if change.kind != 'metric' or change.status == 'added':
        return None
    # A model renamed with its SQL as it was is the same table: the base reads it by the name the
    # head gives it, so a join to it is tested, and compared, as the head's is.
    was, now = _as_renamed(change.before or {}, renames or {}), change.after or {}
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
        # A left join to one row per key, added or taken away, keeps the rows of the number.
        was, now = (
            {**was, 'rows': _without_kept_joins(graph, now.get('rows'), was.get('rows'), held, head)},
            {**now, 'rows': _without_kept_joins(graph, was.get('rows'), now.get('rows'), held, head)},
        )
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
    steps = _deciding(was, now, dialect)
    old_rows = _condition_keys(was.get('rows'), renumbered, steps)
    new_rows = _condition_keys(now.get('rows'), renumbered, steps)
    old_rows = _aligned(
        tuple(old_rows), tuple(new_rows), str(was.get('formula') or ''), str(now.get('formula') or '')
    )
    removed, added = [r for r in old_rows if r not in new_rows], [r for r in new_rows if r not in old_rows]
    # What else at both sides reads a relation, so may drop the rows a join finds no match in it.
    rejecting = tuple(
        sorted(_rejecting(plain.sql(_plain(r)) for r in old_rows if r in new_rows))
        if any(' JOIN' in _clause(r) for r in (*removed, *added))
        else ()
    )
    if changed is not None:
        # A model the change renames, read word for word under its new name, joins the same rows.
        removed, added = _renamed(removed, added, graph, changed)
    removed, added = _alike(removed, added, dialect)
    removed = list(dict.fromkeys(plain.sql(_plain(r)) for r in removed))
    added = list(dict.fromkeys(plain.sql(_plain(r)) for r in added))
    # A condition that reads alike on both sides once readings are not named has moved to
    # another model: the same filter, applied elsewhere.
    moved = [r for r in removed if r in added]
    removed = [r for r in removed if r not in moved]
    added = [r for r in added if r not in moved]
    before = _cast_once(plain.sql(_plain(str(was['formula']))), dialect) if was.get('formula') else None
    after = _cast_once(plain.sql(_plain(str(now['formula']))), dialect) if now.get('formula') else None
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
        rejecting=rejecting,
        columns=[str(c) for c in facts.get('columns') or []],
        unit=unit,
        definition=_definition(graph, change),
        cast_only=before is not None and after is not None and _without_casts(before, dialect, after),
        part=_part(before, after, dialect) if before is not None and after is not None else None,
    )
    _measure(graph, result, altered, head.pinner if head is not None else None)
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
        steps = _deciding(was, now, dialect)
        old, new = (
            _condition_keys(was.get('rows'), renumbered, steps),
            _condition_keys(now.get('rows'), renumbered, steps),
        )
        removed, added = _alike([r for r in old if r not in new], [r for r in new if r not in old], dialect)
        return not removed and not added
    if fact != 'formula' or not was.get('formula') or not now.get('formula'):
        return False
    verdict = _verdict(str(was['formula']), str(now['formula']), dialect)
    return verdict is not None and verdict.equal


_TWICE = re.compile(r'CAST\(\s*\(*\s*CAST\(', re.IGNORECASE)


def _cast_once(sql: str, dialect: str | None) -> str:
    """``sql`` with a value cast twice to one type, as a cast in a model over one upstream composes,
    cast once, which gives the same value and reads as one cast."""
    if not _TWICE.search(sql):
        return sql
    from sqlglot import exp

    tree = _parsed(sql, dialect)
    if tree is None:
        return sql

    def once(node: exp.Expr) -> exp.Expr:
        inner = node.this.unnest() if isinstance(node, exp.Cast) else None
        if type(inner) is type(node) and isinstance(inner, exp.Cast) and inner.to == node.to:
            return inner.copy()
        return node

    return str(tree.transform(once).sql(dialect=dialect))


def _alike(removed: list[str], added: list[str], dialect: str | None) -> tuple[list[str], list[str]]:
    """``removed`` and ``added`` (conditions, as :func:`_condition_key` gives them) less each pair
    of one clause that keeps the same rows: conditions that compute the same truth for every row,
    a missing value counting as false, as a filter reads it (a flag written as a CASE of TRUE and
    FALSE, or a label a comparison cannot match spelt another way)."""
    removed, added = list(removed), list(added)
    for condition in list(removed):
        label, _, body = condition.partition(': ')
        match = next(
            (
                a
                for a in added
                if a.partition(': ')[0] == label and _same_rows(body, a.partition(': ')[2], dialect)
            ),
            None,
        )
        if match is not None:
            removed.remove(condition)
            added.remove(match)
    return removed, added


_NUMBERS = re.compile(r'(?<![\w.])\d+(?:\.\d*)?(?:e[+-]?\d+)?', re.IGNORECASE)


@functools.lru_cache(maxsize=4096)
def _same_rows(was: str, now: str, dialect: str | None) -> bool:
    """Whether two conditions keep the same rows (:func:`_alike`)."""
    from konstruct.analysis.identity import equivalent

    before, after = (f'COALESCE(({_uncast(_uncommented(_plain(c)), dialect)}), FALSE)' for c in (was, now))
    if sorted(_NUMBERS.findall(before)) != sorted(_NUMBERS.findall(after)):
        # The identity test's arithmetic is exact, where SQL divides whole numbers to a whole
        # number: ``x / 100`` and ``x / 100.0`` are kept apart.
        return False
    try:
        return equivalent(before, after, dialect=dialect).equal
    except ValueError:
        return False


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


_READ_AS = re.compile(r'(["`]?)(?<![\w$])([A-Za-z_][\w$]*)#(?=[\d(])((?:\d+(?:/\d+)*)?(?:\([^()"`]*\))*)\1')
"""A table named with a reading of it (:data:`_LABEL`), with the reading apart."""


@functools.lru_cache(maxsize=1024)
def _aligned(was: tuple[str, ...], now: tuple[str, ...], formula: str, then: str) -> list[str]:
    """``was``, a number's conditions at the base, with the readings of each relation read as often
    at both sides, more than once, numbered as they match ``now`` best: how Konstruct numbers two
    readings of one relation can change with the query around them, so the same join of each
    would read as another. Readings are renumbered only where the base's formula ``formula``,
    renumbered alike, is the head's ``then``, or names no reading of the relation at either side,
    as a self-join whose sides change places, read by its formula, joins other rows."""
    from itertools import permutations

    def readings(rows: Iterable[str]) -> dict[str, list[str]]:
        found: dict[str, set[str]] = {}
        for row in rows:
            for match in _READ_AS.finditer(row):
                found.setdefault(match[2], set()).add(match[3])
        return {r: sorted(labels) for r, labels in found.items()}

    def renumbered(text: str, relation: str, to: dict[str, str]) -> str:
        return _READ_AS.sub(
            lambda m: f'{m[1]}{m[2]}#{to.get(m[3], m[3])}{m[1]}' if m[2] == relation else m[0], text
        )

    before, after = readings(was), readings(now)
    rows = list(was)
    for relation, labels in before.items():
        theirs = after.get(relation, [])
        if not 1 < len(labels) == len(theirs) <= 4:
            continue
        named = any(f'{relation}#' in text for text in (formula, then))
        best, fewest = rows, len(set(rows) ^ set(now))
        for order in permutations(theirs):
            to = dict(zip(labels, order, strict=True))
            if named and renumbered(formula, relation, to) != then:
                continue
            found = [renumbered(r, relation, to) for r in rows]
            if (differ := len(set(found) ^ set(now))) < fewest:
                best, fewest = found, differ
        rows = best
    return rows


def _condition_key(
    condition: str, renumbered: Collection[str] = frozenset(), steps: _Deciding | None = None
) -> str:
    """A condition on a number's rows as the review compares it: without comments; with its clause
    alone, not where it stands against a window or a limit (``DISTINCT BEFORE WINDOW`` is
    ``DISTINCT``), as adding a window to a query keeps the rows its other clauses keep, save the
    windows and limits that decide the number (``steps``, :class:`_Deciding`), so a filter moved
    from before one to after it keeps other rows; with each relation of
    ``renumbered`` (:func:`_renumbered`) by its name, not by which reading of it a query makes
    (``"orders#1/2"`` is ``orders``); and with the columns a join sets equal in one order. Empty for
    what is not a condition on rows: how dbt materialises the model."""
    label, colon, body = _uncommented(condition).partition(': ')
    clause, _, after = label.partition(' BEFORE ')
    kept = _kept_steps(after.split(', ') if after else [], steps or _Deciding())
    label = f'{clause} BEFORE {", ".join(kept)}' if kept else clause
    if not colon:
        return label
    if clause in _CONFIG:
        return ''
    body = _NUMBERED.sub(lambda m: m[2] if m[2] in renumbered else m[0], body)
    if label.endswith('JOIN ON') and '(' not in body and (found := _and_parts(body)) is not None:
        # A join of columns written the other way round is the same join.
        parts = [
            ' = '.join(sorted(sides))
            if len(sides := p.split(' = ')) == 2 and all(map(_BARE.match, sides))
            else p
            for p in found
        ]
        body = ' AND '.join(sorted(parts))
    return f'{label}{colon}{body}'


class _Head(NamedTuple):
    """What the review composes a number's conditions with at the head, beyond the graph."""

    pinner: Pinner
    """Composes the graph's conditions down to source, as a number's pin does."""
    added: frozenset[str]
    """The ids of the columns the change adds to a relation."""
    before: Mapping[str, StatementLineage | None]
    """By the id of each relation whose file the change alters, the statement that wrote it at the
    base, or None where there was none that could be read."""


def _without_kept_joins(
    graph: Graph, was: Any, now: Any, held: list[str] | None = None, head: _Head | None = None
) -> list[str]:
    """The conditions ``now`` less those of a left join only ``now`` makes to a relation unique
    on the columns it is joined by, which keeps every row it is joined to and so changes no
    number's rows: its ON, the join itself, the grouping or the first-row QUALIFY that makes it
    unique, and the joined relation's own filters, which leave out rows of it, never of the left
    side; and those only ``now`` makes inside a query a model left joins keeping each row once,
    whose values the number does not read (:func:`_kept_inside`), which needs ``head``, the head's
    as it is whichever side is ``now``. ``held`` names the columns that hold the number, whose
    relation's conditions say whether a CTE it joins keeps one row per key. Called with the sides
    the other way round, it gives the base's conditions less a kept join only the base makes."""
    rows = [str(r) for r in now or []]
    renumbered = _renumbered(was, now)
    old = set(_condition_keys(was, renumbered))
    # A join is new when it reads differently once readings are renumbered; which relation it
    # joins, and what of it is kept, is told by the conditions as each reading writes them.
    added = {_condition_key(r): r for r in rows if (k := _condition_key(r, renumbered)) and k not in old}
    if not added:
        return rows
    joined = [k.partition(': ')[2] for k in added if k.startswith('LEFT JOIN: ')]
    keys = set(_condition_keys(rows))
    unique: set[str] | None = None
    dropped: set[str] = set()
    ons = [k for k in added if k.startswith('LEFT JOIN ON: ')]
    for relation in joined:
        grouped_join = _grouped_join(graph, relation, keys)
        if grouped_join:
            # A model left joins a query of its own grouped by the key it joins the relation by.
            dropped |= {f'LEFT JOIN: {relation}', *(grouped_join[0] & set(added))}
            bodies = _bodies(_joined_conditions(graph, relation, grouped_join[1]))
            dropped |= {k for k in added if k.partition(': ')[2] in bodies}
            continue
        # The join's ON names the relation, or composed down to source, the columns it passes on.
        # Renumbered, it can read as the other side's ON of another join (``orders#1`` and
        # ``orders#(d)`` are both ``orders``), so it is found among all of them by its reading.
        own = [k for k in keys if k.startswith('LEFT JOIN ON: ') and _reads(k, relation)] or (
            ons if len(joined) == 1 else []
        )
        pairs = [pair for k in own for pair in _pairs(k.partition(': ')[2])]
        if not own and not ons and _same_join(graph, relation, keys, old):
            # The join was there, to a CTE, and now names the model the CTE moved into.
            dropped.add(f'LEFT JOIN: {relation}')
            continue
        if not own or not pairs:
            continue
        grouped = {f'GROUP BY: {side}' for pair in pairs for side in pair if _reads(side, relation)}
        if not grouped or not grouped <= keys:
            if unique is None:
                unique = _unique_sources(graph)
            theirs = _joined_conditions(graph, relation, pairs)
            first = _first_rows(graph, relation, pairs, [*added, *_conditions_of(graph, held or [])])
            if _first_rows(graph, relation, pairs, theirs, own=True):
                # The joined model's own first-row QUALIFY, composed down to source, is of that model.
                first |= {k for k in added if k.partition(': ')[2] in _bodies(theirs)}
            if (
                not first
                and not _grouped_by(graph, relation, pairs)
                and not _unique_on(graph, relation, pairs, unique)
            ):
                continue
            grouped = first
        dropped |= {f'LEFT JOIN: {relation}', *own, *(grouped & set(added))}
        dropped |= {k for k in added if k.startswith('LEFT JOIN WHERE: ') and _reads(k, relation)}
        # The joined relation's own filters, composed down to source, leave out rows of it alone.
        bodies = _bodies(_joined_conditions(graph, relation, pairs))
        dropped |= {k for k in added if k.partition(': ')[2] in bodies}
    if set(added) - dropped and held and head is not None:
        dropped |= _kept_inside(graph, set(added) - dropped, set(_condition_keys(was)), held, head)
    return [r for r in rows if _condition_key(r) not in dropped]


def _kept_inside(graph: Graph, added: set[str], old: set[str], held: list[str], head: _Head) -> set[str]:
    """The conditions among ``added`` (as :func:`_condition_key` gives them, ``old`` being the
    other side's) of a query a model left joins keeping each of its rows once (the model's
    ``keyed_joins``), where the number the columns ``held`` name reads none of the columns the
    model reads from that query: not in its value, nor through any condition on the way to it, such
    as a filter on whether a row was found, a CASE over it or a later join on its value. The query's
    conditions then decide only values the number never reads, as long as the join kept each row
    once at the other side too: there its grouping and ON read as they do here and the base's SQL
    of the model recorded the same join as kept (:func:`_keyed_before`), or the join is new, with an
    ON the other side does not make, and every column read from it is new. Otherwise the join may
    have repeated rows before (a query grouped only now). A condition another model on the number's
    way, or the model outside the query, composes alike is that one's too."""
    owners = [n for n in graph.relations() if n.attrs.get('keyed_joins')]
    if not owners:
        return set()
    pinner = head.pinner
    reached, relations = _reached(graph, pinner, held)
    # A column with no formula (a Python model, or SQL that could not be read) may read anything of
    # what its model reads.
    opaque = {
        parent.id
        for i in reached
        if (node := graph.nodes.get(i)) is not None
        and pinner.opaque(node)
        and (parent := graph.parent_of(node)) is not None
    }

    def composed(owner: Node, text: str) -> set[str]:
        return {_condition_key(c) for c in pinner.condition(owner, text)[0]}

    found: set[str] = set()
    for owner in owners:
        if owner.id not in relations:
            continue
        conditions = [str(c) for c in owner.attrs.get('conditions') or []]
        for join in owner.attrs['keyed_joins']:
            inside = set(join['conditions'])
            mine = {k for i in inside for k in composed(owner, conditions[i])}
            if not mine & added:
                continue
            keying = {i: composed(owner, conditions[i]) for i in join['keys']}
            if _collated_on(keying, conditions):
                continue
            on = {k for i, keys in keying.items() if conditions[i].startswith('LEFT JOIN') for k in keys}
            names = {str(c).lower() for c in join['columns']}
            columns = {c.id for c in graph.columns_of(owner.id) if c.name.lower() in names}
            alike = all(keys <= old for keys in keying.values()) and _keyed_before(owner, join, head)
            new = (
                bool(columns) and columns <= head.added and not on & old and _keyed_before(owner, None, head)
            )
            after = _downstream(graph, owner.id)
            if (
                not (alike or new)
                or columns & reached
                or opaque & after
                or _rows_made(graph, relations & after, names)
            ):
                continue
            others = {
                k
                for relation in relations
                if relation in graph.nodes
                for i, text in enumerate(graph.nodes[relation].attrs.get('conditions') or [])
                if relation != owner.id or i not in inside
                for k in composed(graph.nodes[relation], str(text))
            }
            found |= (mine & added) - others
    return found


def _keyed_before(owner: Node, join: Mapping[str, Any] | None, head: _Head) -> bool:
    """Whether the base's SQL of ``owner`` made no rows with a set-returning function and, given a
    join of its ``keyed_joins``, recorded a join alike that kept each row once: grouped and joined
    by the same conditions. Its grouping and ON reading alike is not enough: the same text can be
    of a query that repeats its rows (two branches of a UNION ALL, an UNNEST beside the grouping).
    A relation whose file the change does not alter was written as it is."""
    if owner.id not in head.before:
        return True
    statement = head.before[owner.id]
    if statement is None or statement.makes_rows:
        return False
    if join is None:
        return True
    from konstruct.core.sql import canonical_condition

    conditions = [str(c) for c in owner.attrs.get('conditions') or []]
    keys = {canonical_condition(conditions[i]) for i in join['keys']}
    return any(
        {canonical_condition(statement.conditions[i]) for i in kept['keys']} == keys
        for kept in statement.keyed_joins
    )


def _reached(graph: Graph, pinner: Pinner, held: list[str]) -> tuple[set[str], set[str]]:
    """The ids of the columns a number held in the columns ``held`` names is computed from or its
    rows are decided by, on the way to source, as its pin walks them, and of the relations those
    are of (:meth:`konstruct.analysis.lock.Pinner.following`). A relation reached as a whole adds
    the columns its conditions read, not its own."""
    from konstruct.analysis.query import QueryError, resolve_one

    pending: list[Node] = []
    for label in held:
        found = _column_id(graph, label) if label.count('.') >= 3 else None
        if found is None:
            try:
                found = resolve_one(graph, label).id
            except QueryError:
                continue
        pending.append(graph.nodes[found])
    seen = {n.id for n in pending}
    relations: set[str] = set()
    while pending:
        owner, following = pinner.following(pending.pop())
        if owner is not None:
            relations.add(owner)
        for target, _, _ in following:
            if target.id not in seen:
                seen.add(target.id)
                pending.append(target)
    return {i for i in seen if (n := graph.nodes.get(i)) is not None and n.kind == 'column'}, relations


def _downstream(graph: Graph, relation: str) -> set[str]:
    """The ids of the relations built from ``relation``, directly or through others: only their
    values and rows can follow its values."""
    found: set[str] = set()
    pending = [relation]
    while pending:
        for edge in graph.out_edges(pending.pop(), 'feeds'):
            if edge.target not in found:
                found.add(edge.target)
                pending.append(edge.target)
    return found


def _rows_made(graph: Graph, relations: set[str], names: set[str]) -> bool:
    """Whether one of ``relations`` makes rows from its rows' values, so how many there are may
    follow a column named one of ``names``: with ``ROWS FROM`` naming one of them (an UNNEST
    joined), which records no columns it reads, or by selecting a set-returning function
    (``makes_rows``), which records no condition at all."""
    words = re.compile(rf'\b({"|".join(map(re.escape, sorted(names)))})\b', re.IGNORECASE) if names else None
    return any(
        node.attrs.get('makes_rows')
        or (
            words is not None
            and any(
                str(text).startswith('ROWS FROM') and words.search(str(text))
                for text in node.attrs.get('conditions') or []
            )
        )
        for relation in relations
        if (node := graph.nodes.get(relation)) is not None
    )


def _grouped_join(graph: Graph, relation: str, keys: set[str]) -> tuple[set[str], list[list[str]]] | None:
    """Where a model left joins ``relation`` through a query of its own grouped by the columns the
    join's ON reads of it, or by some of them, so the query holds one row per key: the ON and the
    grouping as the conditions ``keys`` compose them, and the ON's pairs, read at the model. None
    when no such join gives ``keys`` both.

    The grouping is of the joined query, not of the query that joins it, when it holds on every row
    the model reads of ``relation`` and on none it reads of another relation: grouped after the
    join, by the joined side's key, it would merge the rows the join repeats, and hold on both."""
    from konstruct.analysis.lock import Pinner

    node = graph.node_for_relation(relation.replace('"', '').partition('#')[0])
    if node is None or node.kind == 'column' or '#' in relation:
        return None
    name = (node.relation or '').lower()
    pinner: Any = None
    for owner in graph.nodes.values():
        nullable = owner.attrs.get('nullable')
        if owner.kind == 'column' or not isinstance(nullable, dict) or nullable.get(name) != 'LEFT':
            continue
        conditions = [str(c) for c in owner.attrs.get('conditions') or []]
        ons = [i for i, c in enumerate(conditions) if c.startswith('LEFT JOIN ON') and _reads(c, name)]
        groups = [
            i
            for i, c in enumerate(conditions)
            if c.partition(': ')[0].partition(' BEFORE ')[0] == 'GROUP BY'
            and all(_reads(k, name) for k in _top_level(c.partition(': ')[2]))
        ]
        if len(ons) != 1 or not groups:
            continue
        pairs = _pairs(conditions[ons[0]].partition(': ')[2])
        # A collation in the ON itself sets nothing equal (:func:`_pairs`); one on the other side's
        # key upstream compares it under that collation. The grouped side's own upstream collation
        # is the grouping's too, which holds one row per key under it.
        if any(_collated(graph, side) for pair in pairs for side in pair if not _reads(side, name)):
            continue
        joined = {side.lower() for pair in pairs for side in pair if _reads(side, name)}
        columns = graph.columns_of(owner.id)
        theirs = [c for c in columns if c.attrs.get('row_reading') == name]
        others = [c for c in columns if c.attrs.get('row_reading') not in (None, name)]
        for group in groups:
            by = {_uncast_name(k).lower() for k in _top_level(conditions[group].partition(': ')[2])}
            held = [c.attrs.get('row_conditions') for c in [*theirs, *others]]
            if (
                not by <= joined
                or not theirs
                or not others
                or not all(isinstance(h, list) for h in held)
                or not all(group in c.attrs['row_conditions'] for c in theirs)
                or any(group in c.attrs['row_conditions'] for c in others)
            ):
                continue
            if pinner is None:
                pinner = Pinner(graph, Path(str(graph.meta.get('root') or '.')), None)
            found = {
                _condition_key(text)
                for index in (ons[0], group)
                for text in pinner.condition(owner, conditions[index])[0]
            }
            if found <= keys:
                return found, pairs
    return None


def _same_join(graph: Graph, relation: str, keys: set[str], old: set[str]) -> bool:
    """Whether a left join to ``relation``, which the conditions ``keys`` name and the conditions
    ``old`` do not, joins as before: its ON is one of both sides, and the model's own conditions,
    composed down to source, are of both, so what it reads was read alike before, in a CTE."""
    ons = [k for k in keys if k.startswith('LEFT JOIN ON: ')]
    if not ons or not set(ons) <= old:
        return False
    pairs = [pair for k in ons for pair in _pairs(k.partition(': ')[2])]
    theirs = _bodies(_joined_conditions(graph, relation, pairs))
    return bool(theirs) and theirs <= {k.partition(': ')[2] for k in old}


def _reads(text: str, relation: str) -> bool:
    """Whether ``text`` names a column of ``relation``: of the relation itself, quoted or not, or of
    a source read through it (``raw."orders#(shop.main.d)".id`` or ``raw."orders#1/2(shop.main.d)".id``
    for ``shop.main.d``)."""
    plain = text.replace('"', '').replace('`', '')
    return f'{relation}.' in plain or re.search(rf'#[\d/]*\({re.escape(relation)}\)', plain) is not None


def _grouped_by(graph: Graph, relation: str, pairs: list[list[str]]) -> bool:
    """Whether the model ``relation`` names groups its rows by the columns it is joined by and by
    nothing else, so it holds one row per key."""
    node = graph.node_for_relation(relation.replace('"', '').partition('#')[0])
    if node is None or node.kind == 'column' or '#' in relation:
        return False
    names = {_uncast_name(side).rpartition('.')[2].strip('"`').lower() for pair in pairs for side in pair}
    names |= {column.name.lower() for column in _joined_columns(graph, node, pairs)}
    grouping = [
        _uncast_name(key).rpartition('.')[2].strip('"`').lower()
        for k in _condition_keys(node.attrs.get('conditions') or [])
        if k.startswith('GROUP BY: ')
        for key in _top_level(k.partition(': ')[2])
    ]
    return bool(grouping) and set(grouping) <= names


def _top_level(body: str) -> list[str]:
    """The parts of ``body`` a comma outside brackets and quotes parts: the keys of one GROUP BY."""
    parts, depth, quote, start = [], 0, '', 0
    for i, char in enumerate(body):
        if quote:
            quote = '' if char == quote else quote
        elif char in '\'"`':
            quote = char
        elif char in '([':
            depth += 1
        elif char in ')]':
            depth -= 1
        elif char == ',' and depth == 0:
            parts.append(body[start:i].strip())
            start = i + 1
    return [*parts, body[start:].strip()]


def _joined_columns(graph: Graph, node: Node, pairs: list[list[str]]) -> list[Node]:
    """The columns of the relation ``node`` that pass on, unchanged and through models that only
    pass it on, a column a side of ``pairs`` names in full: the columns a join composed down to
    source reads of it, under the names the relation gives them (``store_cd`` as ``store_code``)."""
    sides = {_column_id(graph, _uncast_name(side)) for pair in pairs for side in pair} - {None}
    return [column for column in graph.columns_of(node.id) if sides and _origin(graph, column) in sides]


def _origin(graph: Graph, column: Node) -> str:
    """The id of the column ``column`` passes on unchanged, through columns that each read one
    column and only pass it on; its own id when it computes its value."""
    seen = {column.id}
    while (
        len(edges := graph.out_edges(column.id, 'derived_from')) == 1
        and ((expression := column.attrs.get('expression')) is None or _BARE.match(str(expression)))
        and (target := graph.nodes.get(edges[0].target)) is not None
        and target.id not in seen
    ):
        column = target
        seen.add(column.id)
    return column.id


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


_CAST = re.compile(r'^\(*CAST\((?P<inner>.+) AS (?:VARCHAR|TEXT|STRING|NVARCHAR)\)\)*$', re.IGNORECASE)
"""A cast to text of no set length, which keeps distinct values apart."""
_COLLATE = re.compile(r'\bCOLLATE\b', re.IGNORECASE)


def _collated_on(keying: Mapping[int, set[str]], conditions: list[str]) -> bool:
    """Whether the ON of a join to a grouped query, composed to source (``keying``: the grouping's
    and the ON's conditions by their position in ``conditions``), compares under a collation the
    grouping does not group by: one on the other side's key, or applied after the grouping, so two
    keys of the grouping can match one row. A key grouped under a collation has one row per key
    under it."""
    grouped = {
        _unbracketed(k)
        for i, keys in keying.items()
        if not conditions[i].startswith('LEFT JOIN')
        for key in keys
        for k in _top_level(key.partition(': ')[2])
    }
    return any(
        _COLLATE.search(side) and _unbracketed(side) not in grouped
        for i, keys in keying.items()
        if conditions[i].startswith('LEFT JOIN')
        for key in keys
        for part in _conjuncts(key)
        for side in part.split(' = ')
    )


def _unbracketed(text: str) -> str:
    """``text`` without the brackets around all of it."""
    text = text.strip()
    while text.startswith('(') and text.endswith(')'):
        depth = 0
        for at, char in enumerate(text):
            depth += {'(': 1, ')': -1}.get(char, 0)
            if depth == 0 and at < len(text) - 1:
                return text  # the first bracket closes before the end, as in (a) = (b)
        text = text[1:-1].strip()
    return text


def _collated(graph: Graph, side: str) -> bool:
    """Whether the column ``side`` names is computed under a collation anywhere upstream: a model
    that selects ``code COLLATE NOCASE AS code`` makes a plain ``l.code = g.code`` on it compare
    under the collation, so ``a`` and ``A`` of a grouping by code match one row."""
    found = _column_id(graph, side)
    pending, seen = ([found] if found else []), set()
    while pending:
        node = graph.nodes.get(pending.pop())
        if node is None or node.id in seen:
            continue
        seen.add(node.id)
        if _COLLATE.search(str(node.attrs.get('expression') or '')):
            return True
        pending.extend(e.target for e in graph.out_edges(node.id, 'derived_from'))
    return False


def _pairs(on: str) -> list[list[str]]:
    """The sides each conjunct of the join condition ``on`` sets equal (:func:`_uncast_name`). A
    conjunct under a collation sets nothing equal: ``a`` and ``A`` match under ``NOCASE``, so two
    keys of one side can match one row of the other."""
    return [
        [_uncast_name(side) for side in part.split(' = ')]
        for part in _on_conjuncts(on)
        if part.count(' = ') == 1 and ' OR ' not in part and not _COLLATE.search(part)
    ]


def _uncast_name(side: str) -> str:
    """A join's side or a partition's column with a cast to text of no set length around it taken
    off: a key cast to text on both sides is joined by the same column. A cast to anything else
    stays, as it can make two values one (``'1'`` and ``'01'`` as a number), so the side names no
    column."""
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
    named = [graph.column(node.id, side.rpartition('.')[2].strip('"`')) for pair in pairs for side in pair]
    for column in [*named, *_joined_columns(graph, node, pairs)]:
        if column is not None:
            root = Path(str(graph.meta.get('root') or '.'))
            return [str(c) for c in Pinner(graph, root, None).pin(column).conditions]
    return []


def _bodies(conditions: list[str]) -> set[str]:
    return {k.partition(': ')[2] for k in _condition_keys(conditions) if ': ' in k}


def _unique_sources(graph: Graph) -> set[str]:
    """The ids of the columns known unique (:func:`konstruct.semantics.ontology.unique_columns`)
    and of each column that passes one of those on unchanged, alone, in a model that keeps each of
    the rows it reads at most once (:func:`_keeps_rows_once`). Uniqueness flows only downstream: a
    unique column computed from another, by a grouping, a filter, a DISTINCT or an inner join, says
    nothing of the column it reads."""
    from konstruct.semantics.ontology import unique_columns

    found = set(unique_columns(graph))
    pending = list(found)
    kept: dict[str, bool] = {}
    while pending:
        for edge in graph.in_edges(pending.pop(), 'derived_from'):
            node = graph.nodes.get(edge.source)
            relation = graph.parent_of(node) if node is not None and node.kind == 'column' else None
            if node is None or relation is None or node.id in found:
                continue
            expression = node.attrs.get('expression')
            if expression is None or not _BARE.match(str(expression)):
                continue
            if len(graph.out_edges(node.id, 'derived_from')) != 1:
                continue
            if relation.id not in kept:
                kept[relation.id] = _keeps_rows_once(relation)
            if kept[relation.id]:
                found.add(node.id)
                pending.append(node.id)
    return found


_ONCE = frozenset(
    (
        'WHERE',
        'HAVING',
        'QUALIFY',
        'DISTINCT',
        'DISTINCT ON',
        'GROUP BY',
        'LIMIT',
        'OFFSET',
        'ORDER BY',
        'SAMPLE',
    )
)
"""The conditions that keep some of a query's rows, or merge them, and never repeat one."""


def _keeps_rows_once(relation: Node) -> bool:
    """Whether the model ``relation`` returns each row it reads at most once, as far as its
    conditions tell: it joins nothing, makes no rows of its own (``makes_rows``, ``ROWS FROM``), and
    only filters, groups (by plain keys, not by ROLLUP, CUBE or GROUPING SETS, which return a row
    in each grouping), makes distinct or limits. A set operation that keeps every row records no
    condition, but its columns are no single column passed on."""
    if relation.attrs.get('makes_rows'):
        return False
    for text in relation.attrs.get('conditions') or []:
        label, _, body = str(text).partition(': ')
        if label.partition(' BEFORE ')[0] not in _ONCE:
            return False
        if label.startswith('GROUP BY') and re.search(
            r'\b(ROLLUP|CUBE|GROUPING SETS)\b', body, re.IGNORECASE
        ):
            return False
    return True


def _unique_on(graph: Graph, relation: str, pairs: list[list[str]], unique: set[str]) -> bool:
    """Whether a join by ``pairs`` matches at most one row of ``relation`` to each row: every pair
    sets equal a column of ``relation`` known unique (:func:`_unique_sources`). A side of a pair
    names that column, or, composed down to source, the column it passes on unchanged; uniqueness
    of the other side says nothing of how many rows of ``relation`` match."""
    node = graph.node_for_relation(relation.replace('"', '').partition('#')[0])

    def theirs(side: str) -> set[str]:
        found = _column_id(graph, side)
        if _reads(side, relation):
            return {found} if found else set()
        if node is None or node.kind == 'column' or found is None:
            return set()
        return {c.id for c in graph.columns_of(node.id) if _origin(graph, c) == found}

    return bool(pairs) and all(any(theirs(side) & unique for side in pair) for pair in pairs)


class _Deciding(NamedTuple):
    """Where the windows and limits that decide a number stand on its way to source, each by how
    many steps come after it (as a condition before it counts them, nearest first): a filter that
    lists a step at one of these places stands before it."""

    windows: frozenset[int] | None = frozenset()
    """Of the windows: a QUALIFY's, by the steps its own label lists. None when a window decides it
    whose place is not recorded (a condition or a formula that reads a window function), so where a
    filter stands is compared against every window."""
    limits: frozenset[int] = frozenset()
    """Of the limits: a LIMIT's or an OFFSET's, by the steps its own label lists."""


_OVER = re.compile(r'\bOVER\b', re.IGNORECASE)


@functools.lru_cache(maxsize=4096)
def _reads_window(sql: str, dialect: str | None) -> bool:
    """Whether ``sql``, a formula or the body of a condition, calls a window function, over a
    window written in place or one a WINDOW clause names (``OVER w``, with no parenthesis). SQL
    that cannot be read may, when it says ``OVER``, which every window function does."""
    from sqlglot import exp

    if not _OVER.search(sql):
        return False
    tree = _parsed(_plain(sql), dialect)
    return tree is None or tree.find(exp.Window) is not None


def _read_steps(facts: Mapping[str, Any], dialect: str | None) -> _Deciding:
    """Where the windows and limits that decide the number of ``facts`` (its ``rows`` and
    ``formula``) stand (:class:`_Deciding`). A window that only computes a column the number does
    not read decides nothing."""
    windows: set[int] | None = set()
    limits: set[int] = set()
    if _reads_window(str(facts.get('formula') or ''), dialect):
        windows = None
    for row in dict.fromkeys(str(r) for r in facts.get('rows') or []):
        clause, _, after = row.partition(': ')[0].partition(' BEFORE ')
        place = len(after.split(', ')) if after else 0
        if clause in ('LIMIT', 'OFFSET'):
            limits.add(place)
        elif clause == 'QUALIFY':
            if windows is not None:
                windows.add(place)
        elif _reads_window(row.partition(': ')[2], dialect):
            windows = None
    return _Deciding(None if windows is None else frozenset(windows), frozenset(limits))


def _deciding(was: Mapping[str, Any], now: Mapping[str, Any], dialect: str | None) -> _Deciding:
    """Where the windows and limits that decide the number stand at either side
    (:func:`_read_steps`): where a condition stands against those is compared, and against any
    others is not."""
    before, after = _read_steps(was, dialect), _read_steps(now, dialect)
    if not (_windowed(was, dialect) and _windowed(now, dialect)):
        # A window added to the query keeps the rows the filters before it keep.
        return _Deciding(frozenset(), before.limits | after.limits)
    windows = None if before.windows is None or after.windows is None else before.windows | after.windows
    return _Deciding(windows, before.limits | after.limits)


def _windowed(facts: Mapping[str, Any], dialect: str | None) -> bool:
    """Whether the way of the number of ``facts`` has a window: a condition stands against one,
    or reads one, or its formula does (:func:`_reads_window`)."""
    rows = [str(r) for r in facts.get('rows') or []]
    return _reads_window(str(facts.get('formula') or ''), dialect) or any(
        'WINDOW' in row.partition(': ')[0].partition(' BEFORE ')[2].split(', ')
        or row.startswith('QUALIFY')
        or _reads_window(row.partition(': ')[2], dialect)
        for row in rows
    )


def _kept_steps(steps: list[str], deciding: _Deciding) -> list[str]:
    """``steps`` (``WINDOW`` and ``LIMIT``, nearest first, as a condition's label lists them) that
    decide the number (:class:`_Deciding`): each at a place, counted from the last, where one of
    its kind decides it."""
    kept = []
    for at, step in enumerate(steps):
        place = len(steps) - 1 - at
        if (step == 'WINDOW' and (deciding.windows is None or place in deciding.windows)) or (
            step == 'LIMIT' and place in deciding.limits
        ):
            kept.append(step)
    return kept


def _condition_keys(
    rows: Any, renumbered: Collection[str] = frozenset(), steps: _Deciding | None = None
) -> list[str]:
    """The conditions of ``rows`` as :func:`_condition_key` gives them, each once, in order."""
    return [k for k in dict.fromkeys(_condition_key(str(r), renumbered, steps) for r in rows or []) if k]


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


def _way(graph: Graph, column: Node, label: str, pinner: Pinner | None) -> list[Node]:
    """The relations on the way of ``column`` (which ``label`` names) to source: its own, those its
    trace reaches through what it is computed from and the columns that filter its rows, and with
    ``pinner``, those the pin walks through each one's rows."""
    from konstruct.analysis.query import trace

    parent = graph.parent_of(column) if column.kind == 'column' else None
    walk = trace(graph, column.id)
    reached: dict[str, Node] = {parent.id: parent} if parent is not None else {}
    for item in [*walk.columns, *walk.filtered_by, *walk.relations]:
        node = graph.nodes.get(item.id)
        owner = graph.parent_of(node) if node is not None and node.kind == 'column' else node
        if owner is not None:
            reached.setdefault(owner.id, owner)
    if pinner is not None:
        # A trace stops at the columns that filter or group a relation, so a count of rows
        # (``count(*)``), computed from no column, reaches none of the models its rows come from
        # beyond the one it reads; the pin walks on through each one's rows to source.
        for relation in _reached(graph, pinner, [label])[1]:
            if (node := graph.nodes.get(relation)) is not None:
                reached.setdefault(node.id, node)
    return list(reached.values())


def _measure(
    graph: Graph, result: MeaningChange, altered: dict[str, Node], pinner: Pinner | None = None
) -> None:
    """The models the change alters on ``result``'s way, reached through the columns it is
    computed from and through the filters and joins of their rows, all the way to source as
    ``pinner`` composes its rows; where its data effect is measured; and the exposures reading what
    the change alters that read it."""
    from konstruct.analysis.history import Commit
    from konstruct.analysis.query import QueryError, impact, resolve_one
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
        touched = [n for n in _way(graph, column, label, pinner) if n.id in altered]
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


def synthesised(
    result: Review,
    graph: Graph,
    root: Path,
    *,
    ontology: Ontology | None = None,
    databases: int | None = None,
    seconds: float | None = None,
) -> Review:
    """``result`` with the verdict of :func:`konstruct.analysis.synthesis.synthesise` on each column
    of each dbt model the change alters (its file differs between the base and the head, or it
    calls a macro the change alters and renders differently) and of each model a number of the
    review is measured at, with no data read: each model's SQL at both
    sides composed down to sources, then each column proved unchanged or shown to change on the
    smallest source rows found. Each side's models are rendered with that side's macros."""
    from konstruct.analysis import synthesis
    from konstruct.analysis.diff import file_at, run_git
    from konstruct.semantics.ontology import derive

    root = Path(root)
    top = Path(run_git(root, 'rev-parse', '--show-toplevel').strip()).resolve()
    prefix = root.resolve().relative_to(top)

    def where(path: str) -> str:
        return (prefix / path).as_posix() if str(prefix) != '.' else path

    if result.head_commit:
        listed = run_git(top, 'diff', '--name-only', result.base_commit, result.head_commit)
    else:
        listed = run_git(top, 'diff', '--name-only', result.base_commit)
    changed = set(listed.split())
    wanted: dict[str, Node] = {}
    for node in sorted(graph.relations(), key=lambda n: n.id):
        if (
            node.kind in ('model', 'snapshot')
            and 'dbt' in node.origins
            and node.path
            and where(_path(node)) in changed
        ):
            wanted[node.id] = node
    for change in result.changes:
        column = graph.nodes.get(change.column_id or '')
        relation = graph.parent_of(column) if column is not None else None
        if relation is not None and relation.kind in ('model', 'snapshot') and 'dbt' in relation.origins:
            wanted.setdefault(relation.id, relation)

    def texts(node: Node, side: str) -> str | None:
        path = _path(node)
        if not path:
            return None
        return file_at(top, result.base_commit if side == 'base' else result.head_commit, where(path))

    # A model whose file is the same at both sides may call a macro the change alters, directly
    # or through other macros.
    revisions = [result.base_commit, result.head_commit]
    called = {
        name
        for path in changed
        if path.endswith('.sql')
        for ref in revisions
        for name, _ in _DEFINITION.findall(file_at(top, ref, path) or '')
    }
    rendered: list[Node] = []
    if called:
        defined: dict[str, str] = {}
        for ref in revisions:
            found = run_git(top, 'grep', '-l', '-E', r'\{%-?\s*macro\s', *([ref] if ref else []), check=False)
            for line in found.splitlines():
                path = line.split(':', 1)[1] if ref else line
                for name, body in _DEFINITION.findall(file_at(top, ref, path) or ''):
                    defined[name] = defined.get(name, '') + body
        while True:
            more = {n for n, body in defined.items() if n not in called and _calls(body, called)}
            if not more:
                break
            called |= more
        for node in sorted(graph.relations(), key=lambda n: n.id):
            if node.kind in ('model', 'snapshot') and 'dbt' in node.origins and node.id not in wanted:
                text = texts(node, 'head') or texts(node, 'base') or ''
                if _calls(text, called):
                    rendered.append(node)

    keys: dict[str, list[str]] = {}
    for entity in (ontology or derive(graph)).entities:
        for found in entity.keys:
            relation_label, _, name = found.rpartition('.')
            keys.setdefault(relation_label, []).append(name)
    options: dict[str, Any] = {}
    if databases is not None:
        options['databases'] = databases
    if seconds is not None:
        options['seconds'] = seconds
    result.examples = synthesis.synthesise(
        graph,
        root,
        wanted.values(),
        texts,
        keys=keys,
        commits=(result.base_commit, result.head_commit),
        rendered=rendered,
        **options,
    )
    result.warehouse = SYNTHESISED
    return result


_DEFINITION = re.compile(r'\{%-?\s*macro\s+(\w+)\s*\((.*?)\{%-?\s*endmacro', re.DOTALL)
"""A Jinja macro's definition: its name, and its arguments and body."""


def _calls(text: str, names: set[str]) -> bool:
    """Whether ``text`` calls a macro of ``names``, by itself or through a package's prefix."""
    return any(re.search(rf'\b{re.escape(name)}\s*\(', text) for name in names)

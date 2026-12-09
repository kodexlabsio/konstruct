"""The world model (:mod:`konstruct.semantics.world`) as facts that two builds can be compared by,
and the comparison: what a change to a data stack changed in the business's meaning.

Each kind of fact is keyed by what names it: an entity and a metric by name, a relationship by its
two entities and the columns that join them, a property by its entity and name. A formula and the
joins, filters and grouping a metric is computed over are composed down to source columns, so a
model added on the way that only passes columns on changes nothing, and evidence keeps what kind
of evidence it is but not the file or line it is in, so moving a file or editing elsewhere in it
changes nothing either.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from konstruct._core import (
    WORLD_MAX_CONDITION,
    Formulas,
    bounded_condition,
    condition_id,
    unique_keys,
    world_resolved,
)
from konstruct._core import world_diff as _diffed
from konstruct._core import world_of as _world_of
from konstruct.core.graph import Graph

if TYPE_CHECKING:
    from konstruct.analysis.history import Commit
    from konstruct.semantics.ontology import Ontology

__all__ = [
    'KINDS',
    'MAX_CONDITION',
    'Formulas',
    'World',
    'WorldChange',
    'condition_id',
    'unique_keys',
    'world_diff',
    'world_of',
]

KINDS = ('entity', 'relationship', 'property', 'metric')
"""What a world holds, in the order changes are listed."""
_PLURAL = {
    'entity': 'entities',
    'relationship': 'relationships',
    'property': 'properties',
    'metric': 'metrics',
}


@dataclass
class World:
    """The facts of one world that two builds are compared by."""

    entities: dict[str, dict[str, Any]] = field(default_factory=dict)
    relationships: dict[str, dict[str, Any]] = field(default_factory=dict)
    properties: dict[str, dict[str, Any]] = field(default_factory=dict)
    metrics: dict[str, dict[str, Any]] = field(default_factory=dict)
    dialect: str | None = None
    """The SQL dialect its formulas and conditions are written in."""
    notes: list[str] = field(default_factory=list)
    """What the build of this world could not read, and why."""
    digests: dict[str, str] = field(default_factory=dict)
    """Each property column's formula digest (see :class:`Formulas`), by the column's label."""
    texts: dict[str, str] = field(default_factory=dict)
    """The composed formula of a digest, for those composed: not compared, only worded."""
    conditions: dict[str, str] = field(default_factory=dict)
    """Each condition on the rows of a metric, held once by its id (see :func:`condition_id`),
    which the metrics' ``rows`` list: many metrics share one relation's conditions."""

    def of(self, kind: str) -> dict[str, dict[str, Any]]:
        """The facts of one kind (``entity``, ``relationship``, ``property`` or ``metric``)."""
        found: dict[str, dict[str, Any]] = getattr(self, _PLURAL[kind])
        return found

    def to_dict(self) -> dict[str, Any]:
        return {
            'entities': self.entities,
            'relationships': self.relationships,
            'properties': self.properties,
            'metrics': self.metrics,
            'dialect': self.dialect,
            'notes': self.notes,
            'digests': self.digests,
            'texts': self.texts,
            'conditions': self.conditions,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> World:
        return cls(
            entities=dict(data.get('entities') or {}),
            relationships=dict(data.get('relationships') or {}),
            properties=dict(data.get('properties') or {}),
            metrics=dict(data.get('metrics') or {}),
            dialect=data.get('dialect'),
            notes=list(data.get('notes') or []),
            digests=dict(data.get('digests') or {}),
            texts=dict(data.get('texts') or {}),
            conditions=dict(data.get('conditions') or {}),
        )

    def resolved(self, facts: dict[str, Any]) -> dict[str, Any]:
        """A metric's ``facts`` with its ``rows``, and each column's, as the conditions' texts, not
        their ids."""
        return world_resolved(facts, self.conditions)


def world_of(
    graph: Graph,
    ontology: Ontology | None = None,
    root: Path | None = None,
    previous: World | None = None,
    formulas: Formulas | None = None,
    every: bool = True,
) -> World:
    """The world of ``graph`` as facts to compare: its ontology's entities and relationships, each
    entity's properties with the digest of their composed formulas, and every metric, proposals
    included, with the conditions on its rows, its trust and its approvals. ``root`` is the project
    the graph was built from, whose files the conditions' composition may read.

    A property's formula is compared by its digest (:class:`Formulas`), and its text composed only
    where it will be worded: where the digest differs from the ``previous`` world's, so the worlds
    of a range compose only what their SQL changed, or with no previous world, for every column
    unless ``every`` is false. ``formulas`` is the graph's :class:`Formulas`, when the caller keeps
    it to compose texts of this world later."""
    return World(**_world_of(graph, ontology, root, previous, formulas, every))


def _bounded(text: str) -> str:
    """``text`` (``WHERE: ...``), or past :data:`MAX_CONDITION`, its clause and its digest."""
    return bounded_condition(text)


MAX_CONDITION = WORLD_MAX_CONDITION
"""The longest condition on a metric's rows a world holds in full; a longer one is held by its
clause and the digest of its text, as :data:`konstruct.core.sql.MAX_CANONICAL` holds a formula."""


# Comparing two worlds


@dataclass
class WorldChange:
    """One thing whose meaning changed between two worlds."""

    kind: str
    """``entity``, ``relationship``, ``property`` or ``metric``."""
    name: str
    """What names it in the later world (in the earlier one, for one removed)."""
    status: str
    """``added``, ``removed``, ``renamed`` (and perhaps changed besides) or ``changed``."""
    before: dict[str, Any] | None = None
    """Its facts in the earlier world; None when it was added."""
    after: dict[str, Any] | None = None
    """Its facts in the later world; None when it was removed."""
    fields: dict[str, tuple[Any, Any]] = field(default_factory=dict)
    """For one renamed or changed, each fact that differs, with its value before and after."""
    renamed_from: str | None = None
    """For one renamed, its name in the earlier world."""
    english: list[str] = field(default_factory=list)
    """The change in plain English, one sentence for each part of it."""
    approval: Commit | None = None
    """For a metric, the first commit that approved it at or after this change, by ancestry."""
    effect: Any = None
    """For a metric whose formula or rows changed, what the change does on today's data
    (:class:`konstruct.analysis.effect.Effect`), once ``konstruct verify --effect`` ran it."""
    effect_column: str | None = None
    """The column or relation whose change ``effect`` is of."""
    worded: dict[str, list[str]] = field(default_factory=dict, repr=False, compare=False)
    """``english`` by the fact each sentence is about, and under ``note`` the release note's
    words for a change of required filters."""

    @property
    def facts(self) -> dict[str, Any]:
        """Its facts in the later world, or in the earlier one when it was removed."""
        return self.after if self.after is not None else self.before or {}

    def mirrored(self) -> WorldChange:
        """The same change read the other way, from the later world to the earlier one."""
        status = {'added': 'removed', 'removed': 'added'}.get(self.status, self.status)
        return WorldChange(
            kind=self.kind,
            name=self.renamed_from if self.renamed_from is not None else self.name,
            status=status,
            before=self.after,
            after=self.before,
            fields={k: (a, b) for k, (b, a) in self.fields.items()},
            renamed_from=self.name if self.renamed_from is not None else None,
        )

    def headline(self) -> str:
        """What changed, in a few words."""
        if self.status == 'renamed':
            return f'{self.kind} {self.name!r}: renamed from {self.renamed_from!r}'
        if self.status == 'changed':
            return f'{self.kind} {self.name!r}: {", ".join(self.fields)} changed'
        return f'{self.kind} {self.name!r}: {self.status}'

    def to_dict(self) -> dict[str, Any]:
        return {
            'kind': self.kind,
            'name': self.name,
            'status': self.status,
            'headline': self.headline(),
            'renamed_from': self.renamed_from,
            'fields': [{'name': k, 'before': b, 'after': a} for k, (b, a) in self.fields.items()],
            'before': _shown(self.before),
            'after': _shown(self.after),
            'english': self.english,
            'approval': self.approval.to_dict() if self.approval is not None else None,
            'effect': self.effect.to_dict() if self.effect is not None else None,
            'effect_column': self.effect_column,
        }


_UNSHOWN = frozenset({'by_column', 'digest'})
"""Facts a world keeps that its JSON does not show with a thing's facts: a digest is shown only
where it changed, among the fields that did."""


def _shown(facts: dict[str, Any] | None) -> dict[str, Any] | None:
    return {k: v for k, v in facts.items() if k not in _UNSHOWN} if facts is not None else None


def world_diff(a: World, b: World) -> list[WorldChange]:
    """What changed from world ``a`` to world ``b``, by kind and then by name. Something that is
    gone and something new with the same signature (an entity's keys, a metric's columns, formula
    and definition, a property's entity and composed formulas), where exactly one of each has it,
    is one thing renamed. The diff of a world with itself is empty, and ``world_diff(b, a)`` is
    ``world_diff(a, b)`` with each change mirrored."""
    return [WorldChange(*row) for row in _diffed(a, b)]

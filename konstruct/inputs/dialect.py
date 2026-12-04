"""The SQL dialect a build reads SQL in, where it came from, the adapter type a dbt project's
profile names, and the dialect each model's SQL was read in.

A build reads its SQL in the dialect ``--dialect`` or ``konstruct.toml`` names, else the adapter of
a dbt manifest, else that of a warehouse it connects to, else the type of a dbt profile's target,
else sqlglot's default, which reads standard SQL. A wrong dialect reads strings as columns, or
columns as strings, so nothing else is taken to name one. Each dbt project's SQL is read in its
own, which a model records where it is not the build's (:func:`dialect_of`, which only some
analyses read)."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from konstruct.core.graph import Graph, Node
    from konstruct.inputs.dbt import DbtProject

TYPE_LENGTH = 64
"""The longest adapter type a profile or manifest may name."""

_TYPE = re.compile(rf'[a-z0-9_]{{1,{TYPE_LENGTH}}}')

SOURCES = ('option', 'configuration', 'manifest', 'warehouse', 'profile', 'default')
"""Where a build's SQL dialect came from, in the order they are consulted: ``--dialect`` (or the
``dialect`` the Python API is given), ``dialect`` in konstruct.toml, the adapter of a dbt manifest,
a warehouse the build connected to, the type of a dbt profile's target, and sqlglot's default when
none of them names one."""


@dataclass(frozen=True)
class Choice:
    """The SQL dialect a build reads its SQL in, where it came from (one of :data:`SOURCES`) and
    the evidence: for ``manifest`` and ``profile``, the dbt project whose manifest or profile
    named it."""

    dialect: str | None
    source: str
    evidence: tuple[str, ...] = field(default_factory=tuple)


def described(meta: Mapping[str, Any]) -> str:
    """The dialect a graph was built in and why (:func:`describe`), from its ``meta``."""
    return describe(meta.get('dialect'), meta.get('dialect_source'))


def describe(dialect: str | None, source: str | None) -> str:
    """``dialect`` and why it was chosen (see :class:`Choice`), in one line: for example
    ``bigquery (from the dbt profile)``. A graph built before the source was recorded gives only
    the dialect."""
    name = dialect or 'sqlglot default'
    why = {
        'option': 'given with --dialect',
        'configuration': 'set in the configuration',
        'manifest': 'the adapter of the dbt manifest',
        'warehouse': 'from the warehouse',
        'profile': 'from the dbt profile',
        'default': 'none found; pass --dialect',
    }.get(source or '')
    return f'{name} ({why})' if why else name


def profile_type(project: DbtProject, target: str | None) -> str | None:
    """The adapter type of the project's dbt profile's target, as dbt names it (``snowflake``,
    ``bigquery``), read as data, without trust (:func:`konstruct.inputs.dbt.profile_target`;
    ``target`` is ``[dbt] target``), or, where the profile has no such target or names it with a
    template, the type every target shares. A type written as a template is not read, as
    rendering it would read the environment, nor is one that is not plain text
    (:func:`plain_type`)."""
    from konstruct.inputs.dbt import profile_target

    chosen = profile_target(project, target)
    if chosen is None:
        return None
    # Whichever target is meant, where the profile has none of its name or the name is a
    # template, every target agreeing names the type.
    outputs = [chosen.output] if chosen.output is not None else chosen.outputs.values()
    kinds = {plain_type(output.get('type')) for output in outputs}
    return kinds.pop() if len(kinds) == 1 else None


def render_adapter(kind: str | None) -> str | None:
    """The adapter type ``kind`` (a profile's, :func:`profile_type`) for models dbt has not
    compiled to be rendered for, as dbt would render them: only one whose SQL Konstruct reads, as
    their SQL is then read in its dialect."""
    from konstruct.core.sql import dialect_for

    return kind if dialect_for(kind) else None


def unread_adapter(project: str, kind: str) -> str:
    """The warning for a dbt adapter type, a manifest's or a profile's, whose dialect Konstruct
    does not read."""
    return (
        f'dbt: {project}: adapter type {kind} is not a dialect Konstruct reads; '
        'the dialect is chosen as if no adapter were named'
    )


def plain_type(value: Any) -> str | None:
    """An adapter type as written, in lower case; None for one that is not text, is a template,
    is longer than :data:`TYPE_LENGTH` or holds a character other than a letter, a digit and an
    underscore, which no adapter is named with and which would reach a warning, REPORT.md and
    graph.json as the text of a file Konstruct does not trust."""
    if not isinstance(value, str):
        return None
    value = value.strip().lower()
    return value if _TYPE.fullmatch(value) else None


def dialect_of(graph: Graph, node: Node | str | None) -> str | None:
    """The SQL dialect the SQL of ``node``, a dbt model, was read in: its project's, which
    ``attrs.dialect`` records where it differs from the build's (``meta.dialect``), else the
    build's. ``konstruct diff`` and the changed models of ``konstruct review`` parse a model's SQL
    again in this dialect, so one project's profile is not applied to another project's SQL there.
    The analyses of the world's formulas, conditions and rows (``konstruct.semantics.world``,
    ``world_facts``, ``rows``, ``ontology`` and ``ossie``), the exports (``export``, ``compiled``
    and ``odcs``) and the rest of ``review``'s reading of a number read the build's dialect, which
    in a repository whose projects name different adapters is the first project's."""
    found = graph.nodes.get(node) if isinstance(node, str) else node
    attrs = found.attrs if found is not None else {}
    dialect = attrs['dialect'] if 'dialect' in attrs else graph.meta.get('dialect')
    return dialect if isinstance(dialect, str) else None

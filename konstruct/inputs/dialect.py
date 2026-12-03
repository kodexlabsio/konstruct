"""The SQL dialect a build reads SQL in, where it came from, and the dialect a dbt project's
profile names.

A build reads its SQL in the dialect ``--dialect`` or ``konstruct.toml`` names, else the adapter of
a dbt manifest, else that of a warehouse it connects to, else the type of a dbt profile's target,
else sqlglot's default, which reads standard SQL. A wrong dialect reads strings as columns, or
columns as strings, so nothing else is taken to name one."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from konstruct.inputs.dbt import DbtProject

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


def from_profile(project: DbtProject, target: str | None, warn: Callable[[str], None]) -> str | None:
    """The dialect the type of the project's dbt profile's target names, read as data, without
    trust (:func:`konstruct.inputs.dbt.profile_target`; ``target`` is ``[dbt] target``), or, where
    the profile has no such target or names it with a template, the type every target shares. A
    type written as a template is not read, as rendering it would read the environment, and a
    type sqlglot has no dialect for is named to ``warn`` and names none."""
    from konstruct.core.sql import dialect_for
    from konstruct.inputs.dbt import profile_target

    chosen = profile_target(project, target)
    if chosen is None:
        return None
    # Whichever target is meant, where the profile has none of its name or the name is a
    # template, every target agreeing names the type.
    outputs = [chosen.output] if chosen.output is not None else chosen.outputs.values()
    kinds = {_plain(output.get('type')) for output in outputs}
    kind = kinds.pop() if len(kinds) == 1 else None
    if kind is None:
        return None
    dialect = dialect_for(kind)
    if dialect is None:
        warn(f'dbt: {project.name}: profile type {kind} is not a dialect Konstruct reads; using the default')
    return dialect


def _plain(value: Any) -> str | None:
    if not isinstance(value, str) or '{{' in value or '{%' in value or not value.strip():
        return None
    return value.strip().lower()

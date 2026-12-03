"""The SQL dialect of a dbt project that nothing names: read from its profile's target, or else
inferred from what only one engine's SQL and configuration contain.

A build reads its SQL in the dialect ``--dialect`` or ``konstruct.toml`` names, else the adapter
of the project's dbt manifest, else the type of its profile's target, else a warehouse it connects
to. Only when none of these names one is the dialect inferred, and only from strong signals: an
adapter's own model configuration (``partition_by`` with a ``field``, ``snowflake_warehouse``,
``dist``), functions that one engine alone has (``SAFE_CAST``, ``DIV0``), and BigQuery's backtick
names. A project written for several adapters, whose macros or ``target.type`` branches name more
than one, or whose signals point to more than one engine, keeps sqlglot's default, which reads
standard SQL: a wrong dialect reads strings as columns, or columns as strings."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from konstruct.inputs.dbt import DbtProject

SOURCES = ('option', 'configuration', 'manifest', 'profile', 'warehouse', 'inferred', 'default')
"""Where a build's SQL dialect came from, in the order they are consulted: ``--dialect`` (or the
``dialect`` the Python API is given), ``dialect`` in konstruct.toml, the adapter of a dbt manifest,
the type of a dbt profile's target, a warehouse the build connected to, the project's files, and
sqlglot's default when none of them names one."""

# What only one engine's SQL or model configuration contains, each with the name a build reports
# it by, a word its pattern needs, and the pattern, matched against the lower-cased text. A
# function another engine also has (IFF, which Databricks has too; FLATTEN, which Spark has for
# arrays of arrays) is not one, nor is a configuration several adapters share (cluster_by, which
# BigQuery, Snowflake and Databricks all read).
_SIGNALS: dict[str, tuple[tuple[str, str, str], ...]] = {
    'bigquery': (
        ('partition_by', 'partition_by', r'partition_by[\'"]?\s*[:=]\s*\{?\s*[\'"]?field[\'"]?\s*:'),
        ('require_partition_filter', 'require_partition_filter', r'\brequire_partition_filter\b'),
        ('backtick names', '`', r'`[a-z0-9_-]+\.[a-z0-9_-]+(?:\.[a-z0-9_-]+)?`'),
        ('SAFE_CAST', 'safe_cast', r'\bsafe_cast\s*\('),
        ('SAFE_DIVIDE', 'safe_divide', r'\bsafe_divide\s*\('),
        ('SAFE.', 'safe.', r'\bsafe\.[a-z_]+\s*\('),
        ('FORMAT_DATE', 'format_', r'\bformat_(?:date|datetime|timestamp)\s*\('),
        ('GENERATE_DATE_ARRAY', 'generate_', r'\bgenerate_(?:date|timestamp)_array\s*\('),
        ('TIMESTAMP_TRUNC', '_trunc', r'\b(?:timestamp|datetime)_trunc\s*\('),
    ),
    'snowflake': (
        ('snowflake_warehouse', 'snowflake_warehouse', r'\bsnowflake_warehouse\b'),
        ('transient', 'transient', r'\btransient[\'"]?\s*[:=]\s*(?:true|false)\b'),
        ('copy_grants', 'copy_grants', r'\bcopy_grants\b'),
        ('DIV0', 'div0', r'\bdiv0(?:null)?\s*\('),
        ('TRY_TO_NUMBER', 'try_to_', r'\btry_to_(?:number|decimal|numeric|double|date|timestamp\w*)\s*\('),
        ('OBJECT_CONSTRUCT', '_construct', r'\b(?:object|array)_construct\s*\('),
        ('LATERAL FLATTEN', 'flatten', r'\blateral\s+flatten\s*\(|\bflatten\s*\(\s*input\s*=>'),
    ),
    'redshift': (
        ('dist', 'dist', r'\bdist[\'"]?\s*[:=]\s*[\'"]'),
        ('sort_type', 'sort_type', r'\bsort_type\b'),
    ),
    'databricks': (
        ('location_root', 'location_root', r'\blocation_root\b'),
        ('liquid_clustered_by', 'liquid_clustered_by', r'\bliquid_clustered_by\b'),
        ('zorder', 'zorder', r'\bzorder\b'),
        ('tblproperties', 'tblproperties', r'\btblproperties\b'),
    ),
    'duckdb': (('read_csv_auto', 'read_', r'\bread_(?:csv_auto|parquet|json_auto)\s*\('),),
}
_PATTERNS = {pattern: re.compile(pattern) for signals in _SIGNALS.values() for _, _, pattern in signals}

# A macro dispatched to one adapter (`{% macro bigquery__date_diff(...) %}`) and a branch on the
# adapter (`target.type == 'snowflake'`, `target.type in ('bigquery', 'spark')`).
_BRANCH = re.compile(r'target\.type\s*(?:==|!=|\bnot\s+in\b|\bin\b)\s*(\([^)]*\)|\[[^\]]*\]|[\'"]\w+[\'"])')


@cache
def _adapters() -> tuple[re.Pattern[str], re.Pattern[str]]:
    """The patterns of a dispatched macro's adapter and of an adapter's name in a branch, for the
    adapters Konstruct knows the dialect of."""
    from konstruct.core.sql import DIALECTS

    names = '|'.join(sorted(DIALECTS, key=lambda name: (-len(name), name)))
    return (
        re.compile(rf'{{%-?\s*macro\s+({names})__\w+'),
        re.compile(rf'[\'"]({names})[\'"]'),
    )


# The files read: a model's SQL, its YAML and the project's configuration. A larger file is
# generated, not written by hand.
_SUFFIXES = ['.sql', '.yml', '.yaml']
_LARGEST = 1 << 20
_STRONG = 2
"""The signals of one engine a project's files must show, of different kinds, for it to be the
dialect: one could be a model copied from elsewhere, or a word in a comment."""


@dataclass(frozen=True)
class Choice:
    """The SQL dialect a build reads its SQL in, where it came from (one of :data:`SOURCES`) and
    the evidence: for ``inferred``, the signals found, those most files show first; for
    ``default``, the engines the project's files point to, when they point to more than one; for
    ``profile``, the target read."""

    dialect: str | None
    source: str
    evidence: tuple[str, ...] = field(default_factory=tuple)

    def describe(self) -> str:
        """The dialect and why, as the build summary and REPORT.md say it."""
        return describe(self.dialect, self.source, self.evidence)


def described(meta: Mapping[str, Any]) -> str:
    """The dialect a graph was built in and why (:func:`describe`), from its ``meta``."""
    evidence = meta.get('dialect_evidence')
    return describe(
        meta.get('dialect'), meta.get('dialect_source'), evidence if isinstance(evidence, list) else ()
    )


def describe(dialect: str | None, source: str | None, evidence: Iterable[str] = ()) -> str:
    """``dialect`` and why it was chosen (see :class:`Choice`), in one line: for example
    ``bigquery (inferred from SAFE_CAST, partition_by and backtick names; pass --dialect to
    override)``. A graph built before the source was recorded gives only the dialect."""
    items = list(evidence)
    name = dialect or 'sqlglot default'
    if source == 'option':
        return f'{name} (given with --dialect)'
    if source == 'configuration':
        return f'{name} (set in the configuration)'
    if source == 'manifest':
        return f'{name} (the adapter of the dbt manifest)'
    if source == 'profile':
        return (
            f"{name} (the type of the dbt profile's target {items[0]})"
            if items
            else f'{name} (the dbt profile)'
        )
    if source == 'warehouse':
        return f'{name} (from the warehouse)'
    if source == 'inferred' and items:
        # The three signals most files show: the rest are in graph.json.
        return f'{name} (inferred from {_joined(items[:3])}; pass --dialect to override)'
    if source == 'default' and items:
        return f'{name} (the project is written for {_joined(items)}; pass --dialect)'
    if source == 'default':
        return f'{name} (none found; pass --dialect)'
    return name


def _joined(items: list[str]) -> str:
    return items[0] if len(items) == 1 else f'{", ".join(items[:-1])} and {items[-1]}'


def choose(
    project: DbtProject,
    keep: Callable[[Iterable[Path]], list[Path]] = list,
    target: str | None = None,
) -> Choice:
    """The dialect of a dbt project that names none in its manifest: the type of its profile's
    target (:func:`profile_type`), else the one its files point to (:func:`infer`), else sqlglot's
    default. ``keep`` chooses which files may be read, as for the project's models; ``target`` is
    the target konstruct.toml names (:func:`konstruct.inputs.dbt.target_name`)."""
    named = profile_type(project, target)
    if named is not None:
        return Choice(named[0], 'profile', (named[1],))
    return infer(_texts(project, keep))


def profile_type(project: DbtProject, target: str | None = None) -> tuple[str, str] | None:
    """The dialect the project's dbt profile names, read as data from the first profiles.yml that
    has the profile (:func:`konstruct.inputs.dbt.profile_paths`), and the target it was read from:
    the target dbt would use (:func:`konstruct.inputs.dbt.target_name`), or, where the profile
    has no such target, the type every target shares. A type written as a template is not read,
    as rendering it would read the environment; nothing in the profile is expanded, and a target
    whose type is a template names none."""
    import yaml

    from konstruct.core import yamlio
    from konstruct.core.sql import dialect_for
    from konstruct.inputs import dbt

    if not project.profile:
        return None
    for path in dbt.profile_paths(project):
        try:
            profiles = yamlio.read(path) if path.is_file() else None
        except (OSError, yaml.YAMLError):
            continue
        profile = profiles.get(project.profile) if isinstance(profiles, dict) else None
        if not isinstance(profile, dict):
            continue
        outputs = profile.get('outputs')
        outputs = (
            {str(k): v for k, v in outputs.items() if isinstance(v, dict)}
            if isinstance(outputs, dict)
            else {}
        )
        types = {name: kind for name, output in outputs.items() if (kind := _plain(output.get('type')))}
        named = dbt.target_name(project, target)
        if named in types:
            return dialect_for(types[named]) or types[named], named
        if named not in outputs and len(set(types.values())) == 1:
            first = sorted(types)[0]
            return dialect_for(types[first]) or types[first], first
        return None
    return None


def _plain(value: Any) -> str | None:
    if not isinstance(value, str) or '{{' in value or '{%' in value or not value.strip():
        return None
    return value.strip().lower()


def _texts(project: DbtProject, keep: Callable[[Iterable[Path]], list[Path]]) -> dict[Path, str]:
    """The project's own files: dbt_project.yml and the SQL and YAML under its model, snapshot,
    macro and test paths, not those of its packages, each as text."""
    from konstruct._core import Tree
    from konstruct.inputs.dbt import SKIP_DIRS

    roots = [p for kind in ('model', 'snapshot', 'macro', 'test') for p in project.paths.get(kind, [])]
    files = [project.root / 'dbt_project.yml']
    for root in roots:
        if root.is_dir():
            walked = Tree(str(root), sorted(SKIP_DIRS)).files(suffixes=_SUFFIXES, fold=True)
            files.extend(Path(name) for name, _ in walked)
    texts: dict[Path, str] = {}
    for path in keep(files):
        try:
            if path.stat().st_size <= _LARGEST:
                texts[path] = path.read_text(encoding='utf-8', errors='replace')
        except OSError:
            continue
    return texts


def infer(texts: Mapping[Path, str]) -> Choice:
    """The dialect a project's files point to (``texts``, each file's text), with the signals
    that point to it. One is chosen only when the files are written for one adapter (their
    dispatched macros and ``target.type`` branches name at most one) and show at least
    :data:`_STRONG` kinds of its signals and none of another engine's; otherwise sqlglot's
    default, with the engines the files point to when there are several."""
    from konstruct.core.sql import dialect_for

    dispatched, named = _adapters()
    adapters: set[str] = set()
    found: dict[str, dict[str, int]] = {}
    for text in texts.values():
        text = text.lower()
        if 'macro' in text:
            adapters.update(dialect_for(m.group(1)) or '' for m in dispatched.finditer(text))
        if 'target.type' in text:
            for branch in _BRANCH.finditer(text):
                adapters.update(dialect_for(m.group(1)) or '' for m in named.finditer(branch.group(1)))
        for engine, signals in _SIGNALS.items():
            for name, word, pattern in signals:
                if word in text and _PATTERNS[pattern].search(text):
                    kinds = found.setdefault(engine, {})
                    kinds[name] = kinds.get(name, 0) + 1
    pointed = sorted(adapters | set(found))
    if len(pointed) != 1 or len(found.get(pointed[0], ())) < _STRONG:
        return Choice(None, 'default', tuple(pointed) if len(pointed) > 1 else ())
    engine = pointed[0]
    # The signals most files show first, so the summary leads with what the project is made of.
    ranked = sorted(found[engine], key=lambda name: (-found[engine][name], name))
    return Choice(engine, 'inferred', tuple(ranked))

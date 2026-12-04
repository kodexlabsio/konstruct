"""The SQL dialect a build reads SQL in, where it came from, the adapter type a dbt project's
profile names, and the dialect each model's SQL was read in.

A build reads its SQL in the dialect ``--dialect`` or ``konstruct.toml`` names, else the adapter of
a dbt manifest, else that of a warehouse it connects to, else the type of a dbt profile's target,
else the one dbt adapter the repository's own files name (:func:`infer`: its Python requirements,
CI workflows, example profiles and dispatch configuration), else sqlglot's default, which reads
standard SQL. A wrong dialect reads strings as columns, or columns as strings, so the SQL itself is
never taken to name one. Each dbt project's SQL is read in its own, which a model records where it
is not the build's (:func:`dialect_of`, which only some analyses read). The models dbt has not
compiled are rendered for the adapter the profile names, else for that of the dialect given, else
for the one the repository names (:func:`adapter_for`)."""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from konstruct.core.graph import Graph, Node
    from konstruct.inputs.dbt import DbtProject

TYPE_LENGTH = 64
"""The longest adapter type a profile or manifest may name."""

_TYPE = re.compile(rf'[a-z0-9_]{{1,{TYPE_LENGTH}}}')

SOURCES = ('option', 'configuration', 'manifest', 'warehouse', 'profile', 'repository', 'default')
"""Where a build's SQL dialect came from, in the order they are consulted: ``--dialect`` (or the
``dialect`` the Python API is given), ``dialect`` in konstruct.toml, the adapter of a dbt manifest,
a warehouse the build connected to, the type of a dbt profile's target, the one adapter the
repository's files name (:func:`infer`), and sqlglot's default when none of them names one."""


@dataclass(frozen=True)
class Choice:
    """The SQL dialect a build reads its SQL in, where it came from (one of :data:`SOURCES`) and
    the evidence: for ``manifest`` and ``profile``, the dbt project whose manifest or profile
    named it; for ``repository``, the files that name its adapter; for ``default``, the adapters
    the repository's files name where they name several, none of them in a profile alone."""

    dialect: str | None
    source: str
    evidence: tuple[str, ...] = field(default_factory=tuple)


def described(meta: Mapping[str, Any]) -> str:
    """The dialect a graph was built in and why (:func:`describe`), from its ``meta``."""
    evidence = meta.get('dialect_evidence')
    return describe(
        meta.get('dialect'),
        meta.get('dialect_source'),
        [e for e in evidence if isinstance(e, str)] if isinstance(evidence, list) else (),
    )


def describe(dialect: str | None, source: str | None, evidence: Sequence[str] = ()) -> str:
    """``dialect`` and why it was chosen (see :class:`Choice`), in one line: for example
    ``bigquery (from the dbt profile)``, ``clickhouse (from requirements.txt)``, or, where the
    repository names several adapters, ``sqlglot default (the repository names bigquery and
    duckdb; pass --dialect)``. A graph built before the source was recorded gives only the
    dialect."""
    name = dialect or 'sqlglot default'
    why = {
        'option': 'given with --dialect',
        'configuration': 'set in the configuration',
        'manifest': 'the adapter of the dbt manifest',
        'warehouse': 'from the warehouse',
        'profile': 'from the dbt profile',
        'repository': f'from {_listed(evidence, 3)}' if evidence else 'from the repository',
        'default': f'the repository names {_listed(evidence)}; pass --dialect'
        if evidence
        else 'none found; pass --dialect',
    }.get(source or '')
    return f'{name} ({why})' if why else name


def _listed(items: Sequence[str], most: int | None = None) -> str:
    """``a``, ``a and b`` or ``a, b and c``; past ``most``, the first ``most`` and a count."""
    shown = list(items[:most] if most else items)
    if most and len(items) > most:
        return f'{", ".join(shown)} and {len(items) - most} more'
    return shown[0] if len(shown) == 1 else f'{", ".join(shown[:-1])} and {shown[-1]}'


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


ADAPTERS = frozenset(
    {
        *('athena', 'bigquery', 'clickhouse', 'databricks', 'doris', 'dremio', 'duckdb', 'exasol'),
        *('fabric', 'hive', 'materialize', 'mysql', 'oracle', 'postgres', 'presto', 'redshift'),
        *('risingwave', 'singlestore', 'snowflake', 'spark', 'sqlite', 'sqlserver', 'starrocks'),
        *('synapse', 'teradata', 'trino'),
    }
)
"""The dbt adapters a repository's files are taken to name (:func:`infer`): those whose dialect
Konstruct reads. A package named ``dbt-<name>`` is one only for these names, as dbt's own and its
plugins' packages (``dbt-core``, ``dbt-utils``, ``dbt-prql``) are named the same way."""

_FROM_DIALECT = {'tsql': 'sqlserver', 'spark2': 'spark'}


def adapter_of(dialect: str | None) -> str | None:
    """The dbt adapter type a model is rendered for when it is read in the sqlglot ``dialect``:
    the adapter of that name, but ``sqlserver`` for ``tsql`` and ``spark`` for ``spark2``."""
    if not dialect:
        return None
    name = dialect.lower()
    return _FROM_DIALECT.get(name, name)


EVIDENCE = (
    'requirements*.txt',
    'pyproject.toml',
    'setup.cfg',
    'Pipfile',
    'environment.yml',
    'environment.yaml',
    '*profiles*.yml',
    '*profiles*.yaml',
)
"""The files of a repository :func:`infer` reads, wherever they are in it, with the CI workflows
in ``.github/workflows``."""

EVIDENCE_FILES = 200
"""The most files :func:`infer` reads, the nearest the repository's top first."""
EVIDENCE_SIZE = 1 << 20
"""The largest file :func:`infer` reads, in bytes."""
_ABOVE = 4
"""How many folders above the project :func:`infer` looks for the top of its git repository."""

# A package named dbt-<adapter> where a requirement, an install or a dependency names one: not
# within a word, a path or a URL (dbt-labs/dbt-utils).
_PACKAGE = re.compile(r'(?<![\w./@-])dbt-([a-z][a-z0-9]*(?:-[a-z0-9]+)*)', re.IGNORECASE)


@dataclass(frozen=True)
class Inference:
    """What a repository's own files say of the dbt adapter its projects run on (:func:`infer`):
    each adapter they name with the files that name it, nearest the top first, and the adapters a
    profiles file among them names."""

    named: tuple[tuple[str, tuple[str, ...]], ...] = ()
    profiled: frozenset[str] = frozenset()
    read: tuple[Path, ...] = ()
    """The files read, for the build to watch."""

    @property
    def adapter(self) -> str | None:
        """The adapter the files name: the only one, else the only one a profiles file names;
        None where they name none, or several."""
        names = [name for name, _ in self.named]
        if len(names) == 1:
            return names[0]
        profiled = [name for name in names if name in self.profiled]
        return profiled[0] if len(profiled) == 1 else None

    def choice(self) -> Choice | None:
        """The dialect of :attr:`adapter`, from ``repository`` with the files that name it; where
        the files name several adapters and none is chosen, sqlglot's default with their names;
        None where they name none."""
        from konstruct.core.sql import dialect_for

        adapter = self.adapter
        if adapter is not None:
            return Choice(dialect_for(adapter), 'repository', dict(self.named)[adapter])
        if self.named:
            return Choice(None, 'default', tuple(sorted(name for name, _ in self.named)))
        return None


def infer(root: Path) -> Inference:
    """The dbt adapter the repository at ``root`` names in its own files, read as text and never
    run: a ``dbt-<adapter>`` package in its Python requirements (``requirements*.txt``,
    ``pyproject.toml``, ``setup.cfg``, ``Pipfile``, ``environment.yml``) or installed by a CI
    workflow (``.github/workflows``), the ``type`` of each target of a profiles file anywhere in it
    (``profiles.yml``, ``sample_profiles.yml``, ``ci/profiles.yml``). Only the :data:`ADAPTERS`
    are taken, and a dbt project's own ``profiles.yml``, beside its ``dbt_project.yml``, is not
    read: it names that project's adapter alone.

    The files are those under ``root`` as discovery finds a project's: not in a hidden folder, a
    folder a walk skips (``dbt_packages``, ``target``, ``.venv``), ``site-packages`` or a virtual
    environment (a folder holding ``pyvenv.cfg``), where each installed adapter ships a sample
    profile. Where ``root`` is a folder of a git repository, the files directly in each folder above
    it up to the repository's top are read too (where a repository built from GitHub keeps its
    requirements and workflows), with the workflows of each folder from ``root`` to the top. A
    link is never followed, to a file or to a folder (``.github/workflows`` linked to the reader's
    ``~/.dbt``), and a file whose real path is not under the top is not read: only regular files of
    the repository, of at most :data:`EVIDENCE_SIZE` bytes, and at most :data:`EVIDENCE_FILES` of
    them."""
    from konstruct._core import Tree
    from konstruct.inputs.dbt import SKIP_DIRS

    # The real path, so the folders above are those the project is in, not those of a link to it.
    root = Path(root).resolve()
    # The folders up to the top of the git repository the project is in, if it is in one.
    folders = [root]
    for above in root.parents[:_ABOVE]:
        if (folders[-1] / '.git').exists():
            break
        folders.append(above)
    if not (folders[-1] / '.git').exists():
        folders = [root]
    top = folders[-1]
    walk = Tree(str(root), sorted(SKIP_DIRS | _INSTALLED))
    walked = [
        Path(name)
        for name, link in walk.files(patterns=[*EVIDENCE, 'dbt_project.yml', 'pyvenv.cfg'])
        if not link
    ]
    # The profiles.yml beside a dbt_project.yml is that project's own profile, which names the
    # adapter of that project alone (profile_type), never another project's.
    own = {p.parent / 'profiles.yml' for p in walked if p.name == 'dbt_project.yml'}
    environments = {p.parent for p in walked if p.name == 'pyvenv.cfg'}
    found = [
        p
        for p in walked
        if p.name not in ('dbt_project.yml', 'pyvenv.cfg')
        and p not in own
        and not environments.intersection(p.parents)
    ]
    for folder in folders:
        workflows = folder / '.github' / 'workflows'
        if _folder(folder / '.github') and _folder(workflows):
            found += _listed_files(workflows, ('*.yml', '*.yaml'))
        if folder != root:
            beside = (folder / 'dbt_project.yml').exists()
            found += [p for p in _listed_files(folder, EVIDENCE) if not (beside and p.name == 'profiles.yml')]
    found = sorted(set(found), key=lambda p: (len(p.relative_to(top).parts), p.relative_to(top).as_posix()))
    named: dict[str, list[str]] = {}
    profiled: set[str] = set()
    read: list[Path] = []
    for path in found[:EVIDENCE_FILES]:
        text = _text(path, top)
        if text is None:
            continue
        read.append(path)
        shown = path.relative_to(top).as_posix()
        if fnmatchcase(path.name, '*profiles*.y*ml'):
            adapters = _profile_adapters(text)
            profiled |= adapters
        else:
            adapters = {name for m in _PACKAGE.finditer(text) if (name := _package(m.group(1))) is not None}
        for adapter in sorted(adapters):
            named.setdefault(adapter, []).append(shown)
    return Inference(
        tuple((name, tuple(files)) for name, files in sorted(named.items())), frozenset(profiled), tuple(read)
    )


_INSTALLED = frozenset({'site-packages', 'node_modules'})
"""Folders of installed packages, beside :data:`konstruct.inputs.dbt.SKIP_DIRS`, whose files are
not the repository's own: an adapter ships ``dbt/include/<adapter>/sample_profiles.yml``."""


def _folder(path: Path) -> bool:
    """Whether ``path`` is a folder and not a link to one."""
    try:
        return stat.S_ISDIR(os.lstat(path).st_mode)
    except OSError:
        return False


def _listed_files(folder: Path, patterns: Sequence[str]) -> list[Path]:
    try:
        names = sorted(p.name for p in folder.iterdir())
    except OSError:
        return []
    return [folder / n for n in names if any(fnmatchcase(n, pattern) for pattern in patterns)]


def _text(path: Path, top: Path) -> str | None:
    """The text of a regular file that is not a link, whose real path is under ``top`` (no folder
    on the way to it is a link elsewhere) and that holds at most :data:`EVIDENCE_SIZE` bytes."""
    try:
        found = os.lstat(path)
        if not stat.S_ISREG(found.st_mode) or found.st_size > EVIDENCE_SIZE:
            return None
        if not path.resolve().is_relative_to(top):
            return None
        return path.read_bytes().decode('utf-8', 'replace')
    except (OSError, RuntimeError):
        return None


def _package(name: str) -> str | None:
    """The adapter a ``dbt-<name>`` package is, ``athena`` for ``dbt-athena-community``."""
    name = name.lower().removesuffix('-community')
    return name if name in ADAPTERS else None


def _yaml(text: str) -> Any:
    import yaml

    from konstruct.core import yamlio

    try:
        return yamlio.load(text)
    except (yaml.YAMLError, ValueError):
        return None


def _profile_adapters(text: str) -> set[str]:
    """The adapters the targets of a profiles file name, as :func:`plain_type` reads a type."""
    found = _yaml(text)
    kinds: set[str] = set()
    for profile in found.values() if isinstance(found, dict) else ():
        outputs = profile.get('outputs') if isinstance(profile, dict) else None
        for output in outputs.values() if isinstance(outputs, dict) else ():
            kind = plain_type(output.get('type')) if isinstance(output, dict) else None
            if kind in ADAPTERS:
                kinds.add(kind)
    return kinds


def adapter_for(
    project: DbtProject, target: str | None, given: str | None, inferred: Callable[[], Inference]
) -> str | None:
    """The adapter type the models of ``project`` dbt has not compiled are rendered for, as dbt
    would render them, so ``adapter.dispatch`` chooses its macros: the type its profile names
    (:func:`render_adapter`); else, where the profile names none, that of the dialect ``given``
    (``--dialect`` or konstruct.toml, :func:`adapter_of`); else, where the project has no profile
    at all, the adapter the repository's files name (``inferred``, :func:`infer`)."""
    from konstruct.inputs.dbt import profile_target

    kind = profile_type(project, target)
    if kind:
        return render_adapter(kind)
    if given:
        return adapter_of(given)
    if profile_target(project, target) is None:
        return inferred().adapter
    return None


def given_dialect(meta: Mapping[str, Any]) -> str | None:
    """The dialect a graph was built with that was given, not found: by ``--dialect`` or
    konstruct.toml, which a reading of the project at a commit renders and reads its models with
    as the build did."""
    dialect = meta.get('dialect')
    return (
        dialect
        if isinstance(dialect, str) and meta.get('dialect_source') in ('option', 'configuration')
        else None
    )


def inferred_of(meta: Mapping[str, Any]) -> Inference:
    """The adapter a graph's build took from the repository's files (:func:`infer`), for a reading
    of the project at a commit, which renders the models of a project without a profile for it as
    the build did; none where the build took none."""
    dialect = meta.get('dialect')
    adapter = adapter_of(dialect) if isinstance(dialect, str) else None
    if meta.get('dialect_source') != 'repository' or adapter is None:
        return Inference()
    evidence = meta.get('dialect_evidence')
    files = tuple(e for e in evidence if isinstance(e, str)) if isinstance(evidence, list) else ()
    return Inference(((adapter, files),))


class Rendering:
    """The adapter a reading of a project's files, at a commit or in the working tree, renders the
    models dbt has not compiled for, as the build of the graph whose ``meta`` it is did
    (:func:`adapter_for`): the dialect the build was given, and the adapter it took from the
    repository's files, else the one the files at ``root`` name, read once, when a project
    without a profile asks."""

    def __init__(self, meta: Mapping[str, Any], root: Path) -> None:
        self.given = given_dialect(meta)
        self.root = root
        self.found = inferred_of(meta) if meta.get('dialect_source') == 'repository' else None

    def inferred(self) -> Inference:
        if self.found is None:
            self.found = infer(self.root)
        return self.found

    def adapter(self, project: DbtProject, target: str | None) -> str | None:
        return adapter_for(project, target, self.given, self.inferred)

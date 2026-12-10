"""dbt projects: find them, make sure their artefacts exist, and load them into the graph."""

from __future__ import annotations

import contextlib
import logging
import os
import re
import shutil
import stat
import subprocess
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from fnmatch import fnmatch
from pathlib import Path, PurePath
from typing import TYPE_CHECKING, Any

import yaml

from konstruct._core import Tree, read_artefact, relation_name
from konstruct._core import file_identity as identity
from konstruct.core import jsonio, yamlio
from konstruct.core.graph import Graph, Node, NodeKind
from konstruct.inputs.jinja import dispatch_order, known_packages, project_vars

if TYPE_CHECKING:
    from konstruct.inputs.packages import Package

log = logging.getLogger(__name__)

SKIP_DIRS = frozenset(
    {
        '.git',
        '.venv',
        'venv',
        'node_modules',
        'dbt_packages',
        'dbt_modules',
        'target',
        'logs',
        'konstruct-out',
    }
)
RELATION_TYPES: dict[str, NodeKind] = {'model': 'model', 'seed': 'seed', 'snapshot': 'snapshot'}


@dataclass
class DbtProject:
    root: Path
    name: str
    target_path: Path
    profile: str | None = None
    source_paths: list[Path] = field(default_factory=list)
    found: list[int] | None = None
    """``dbt_project.yml`` as it was just before it was read (``konstruct._core.file_identity``)."""
    paths: dict[str, list[Path]] = field(default_factory=dict)
    """The paths of each kind of file, by its key in dbt_project.yml without ``-paths``
    (``model``, ``seed``, ``snapshot``, ``macro``, ``test``)."""
    warnings: list[str] = field(default_factory=list)
    """What reading ``dbt_project.yml`` left out, for the build to report."""
    outside: list[str] = field(default_factory=list)
    """The resource paths ``dbt_project.yml`` names outside the project, which are not read."""
    repository: Path | None = None
    """The root of the repository the project is in, whose profiles.yml files are read only as
    its own (:func:`profile_paths`); None for the project's own root."""
    user_settings: bool = True
    """Whether the user's own dbt settings are read with the project's: ``DBT_PROFILES_DIR``,
    ``DBT_TARGET`` and ``~/.dbt/profiles.yml``. Not for a repository built from GitHub, whose build
    depends on the repository alone."""
    profiles: dict[Path, Any] = field(default_factory=dict, repr=False, compare=False)
    """Each profiles.yml read for the project, by its path, parsed once however many readers ask
    for it (the dialect, the warehouse connected to and the target models are rendered for). It
    lasts as long as the project, which each build reads afresh, so a file changed between two
    builds is read again."""
    installs: list[Path] = field(default_factory=list)
    """The folders dbt installs the project's packages in: its ``packages-install-path`` (by
    default ``dbt_packages``), and ``dbt_modules``, where dbt installed them before 1.0."""

    above: list[str] = field(default_factory=list)
    """The macro paths ``dbt_project.yml`` names above the folder the build reads
    (:attr:`boundary`) but in the git repository that holds it, which only a trusted project reads
    (:meth:`read_above`)."""

    @property
    def boundary(self) -> Path:
        """The folder the build reads (:attr:`repository`, else the project's root), resolved,
        which the project's macro paths may lead anywhere in: an untrusted project reads nothing
        above it."""
        return (self.repository or self.root).resolve()

    def read_above(self) -> None:
        """Read the macro paths :attr:`above` the build's folder too, as a trusted project may."""
        found = [self.root / entry for entry in self.above]
        self.paths['macro'] = [*self.paths.get('macro', []), *found]
        self.source_paths = [*self.source_paths, *found]
        self.above = []

    @property
    def macro_paths(self) -> list[Path] | None:
        """The folders dbt reads macros from, as ``macro-paths`` names them whatever they are
        called; None when the paths were not read, for the renderer's default ``macros/``."""
        return self.paths.get('macro')

    @property
    def manifest_path(self) -> Path:
        return self.target_path / 'manifest.json'

    @property
    def catalog_path(self) -> Path:
        return self.target_path / 'catalog.json'


@dataclass
class ModelSql:
    """SQL Konstruct will analyse for one dbt node, and how good that SQL is."""

    node_id: str
    relation: str
    sql: str
    compiled: bool
    upstream: list[str]
    columns_asked: list[str] = field(default_factory=list)
    """The relations whose columns the render asked the warehouse for
    (``adapter.get_columns_in_relation``), which Konstruct's sandbox does not have: what the SQL
    builds from them, such as the NULL Fivetran's staging models write for each column a relation
    lacks, is not what dbt builds."""


@dataclass
class DbtLoad:
    project: DbtProject
    dialect: str | None
    models: list[ModelSql]
    default_catalog: str | None
    default_schema: str | None
    manifest_checksum: str | None
    has_catalog: bool = True
    counts: dict[str, int] = field(default_factory=dict)
    catalogued: set[str] = field(default_factory=set)
    """The nodes whose columns the catalog lists."""
    semantic: dict[str, Any] | None = None
    """The project's semantic layer (MetricFlow), as :func:`semantic_layer` reads it, when it
    declares one."""
    packages: frozenset[str] = frozenset()
    """The packages whose macros the sandbox renders: those installed, fetched or in the manifest."""
    adapter: str | None = None
    """The adapter type dbt's manifest names, whether or not Konstruct reads its dialect; None for
    a manifest made from the project's files, which no adapter made."""


# The names of dbt's context a template calls a method of, which are not packages.
_CONTEXT = frozenset(
    {
        'adapter', 'api', 'builtins', 'caller', 'config', 'context', 'dbt', 'exceptions', 'flags',
        'graph', 'invocation_args_dict', 'loop', 'model', 'modules', 'project', 'selected_resources',
        'self', 'target', 'this',
    }
)  # fmt: skip
_OPENER = re.compile(r'\{[{%#]')
_CLOSER = {'{{': '}}', '{%': '%}', '{#': '#}'}
_CALL = re.compile(r'(?<![\w.\'"])([A-Za-z_]\w*)\.([A-Za-z_]\w*)\s*\(')
_LOCAL = re.compile(r'^\{%-?\s*(?:set|for|macro\s+\w+\s*\()\s*([\w\s,]*)')


def unknown_macros(template: str, project: str, packages: Iterable[str]) -> list[str]:
    """The macros of packages Konstruct does not know that ``template``, a model's file, calls
    (``fivetran_utils.fill_staging_columns``), in the order it first calls them: a call of a name
    that is neither ``project``, one of ``packages``, a name of dbt's context nor one the template
    sets. The sandbox renders each as a placeholder with no name."""
    tags = _tags(template)
    local = {name for tag in tags if (m := _LOCAL.match(tag)) for name in re.findall(r'\w+', m[1])}
    known = {project, *packages, *_CONTEXT, *local}
    return list(
        dict.fromkeys(f'{ns}.{name}' for tag in tags for ns, name in _CALL.findall(tag) if ns not in known)
    )


def _tags(template: str) -> list[str]:
    """The expression and statement tags of ``template`` (``{{ }}``, ``{% %}``), in order, in one
    pass: a comment is skipped, as Jinja runs nothing in it, and a tag that never closes is not one.
    Each opener's closer is looked for from the opener on, and once a kind of tag is found never to
    close, no later opener of it is looked at, so no part of the text is read more than twice."""
    tags: list[str] = []
    unclosed: set[str] = set()
    at = 0
    while (found := _OPENER.search(template, at)) is not None:
        opener, start = found[0], found.start()
        end = -1 if opener in unclosed else template.find(_CLOSER[opener], start + 2)
        if end < 0:
            unclosed.add(opener)
            at = start + 2
            continue
        if opener != '{#':
            tags.append(template[start : end + 2])
        at = end + 2
    return tags


def find_projects(root: Path, tree: Tree | None = None) -> list[DbtProject]:
    """The dbt projects under ``root``, in the order the walk meets their folders, but the packages
    installed in one of them; ``tree`` is a walk of ``root`` already made."""
    tree = tree or Tree(str(root), sorted(SKIP_DIRS))
    projects = []
    for name, _ in tree.files(patterns=['dbt_project.yml']):
        project = read_project(Path(name).parent, root)
        if project:
            projects.append(project)
    # A package installed in another project (its packages-install-path) is that project's
    # package, read as dbt_packages/ is, not a project of its own.
    installed = [i.resolve() for p in projects for i in p.installs]
    return [p for p in projects if not any(p.root.resolve().is_relative_to(i) for i in installed)]


def read_project(root: Path, repository: Path | None = None, text: str | None = None) -> DbtProject | None:
    """The dbt project at ``root``, in the repository at ``repository`` (by default, ``root``), read
    from its dbt_project.yml, or from ``text``, the file as a commit holds it, where the project is
    not in the working tree."""
    found = identity(root / 'dbt_project.yml')
    try:
        config = (yamlio.load(text) if text is not None else yamlio.read(root / 'dbt_project.yml')) or {}
    except (OSError, yaml.YAMLError) as error:
        log.warning('cannot read %s: %s', root / 'dbt_project.yml', error)
        return None
    if not isinstance(config, dict):
        return None
    name = str(config.get('name', root.name))
    paths: dict[str, list[Path]] = {}
    warnings = []
    outside: list[str] = []
    above: list[str] = []
    here = (repository or root).resolve()
    for key, default in (
        ('model-paths', ['models']),
        ('seed-paths', ['seeds']),
        ('snapshot-paths', ['snapshots']),
        ('macro-paths', ['macros']),
        ('test-paths', ['tests']),
    ):
        listed = config.get(key, default)
        kept = []
        for entry in listed if isinstance(listed, list) else []:
            if not isinstance(entry, str):
                continue
            if _leaves(entry) and key == 'macro-paths':
                # A monorepo's projects share macros from a folder beside them
                # (``../../dbt_macros``): one in the folder the build reads is read, as dbt reads
                # it; one above it, in the git repository that holds it, waits for trust.
                if _stays_in(root, entry, here):
                    kept.append(root / entry)
                    continue
                if _stays_in(root, entry, repository_root(here)):
                    above.append(entry)
                    continue
            if _leaves(entry):
                warnings.append(f'dbt: {name}: {key} names {entry}, outside the project, so it is not read')
                outside.append(entry)
                continue
            kept.append(root / entry)
        paths[key.removesuffix('-paths')] = kept
    installs = []
    named = _plain(config, 'packages-install-path')
    # A path written as a template is not rendered (it would read the environment): dbt's default.
    for entry in (named or 'dbt_packages', 'dbt_modules'):
        if not _leaves(entry) and os.path.normpath(entry) != os.curdir and root / entry not in installs:
            installs.append(root / entry)
    return DbtProject(
        root=root,
        name=name,
        target_path=root / str(config.get('target-path', 'target')),
        profile=config.get('profile'),
        source_paths=[p for listed in paths.values() for p in listed],
        found=found,
        paths=paths,
        warnings=warnings,
        outside=outside,
        above=above,
        repository=repository,
        installs=installs,
    )


def _leaves(entry: str) -> bool:
    """Whether a path in dbt_project.yml leads outside the project: it is absolute (or names a
    drive), or climbs out with ``..``. A project's own folders are inside it, so such a path is
    never read, trusted or not: it would have the build walk a folder elsewhere on the machine and
    record every file there. The one exception is a macro path that stays in the folder the build
    reads (:func:`_stays_in`): models, seeds and the rest are keyed by their paths in the project,
    which one outside it has none of. A path with a NUL byte names no file in the project, or
    anywhere, so it is outside it too."""
    path = PurePath(entry)
    return '\0' in entry or bool(path.anchor) or PurePath(os.path.normpath(path)).parts[:1] == (os.pardir,)


def repository_root(start: Path) -> Path:
    """The top of the git repository ``start`` is in: the nearest folder, ``start`` or one above
    it, that holds ``.git`` (a folder, or the file of a worktree); ``start`` itself, resolved,
    where none does. Found from the folders alone: git is not run."""
    here = start.resolve()
    for folder in (here, *here.parents):
        if os.path.lexists(folder / '.git'):
            return folder
    return here


def _stays_in(root: Path, entry: str, top: Path) -> bool:
    """Whether a relative path in dbt_project.yml, from the project's ``root``, is in the
    repository whose top is ``top``, both as written and once its links are followed."""
    if PurePath(entry).anchor:
        return False
    named = Path(os.path.normpath(root.resolve() / entry))
    return named.is_relative_to(top) and _resolves_within(root / entry, top)


def _resolves_within(path: Path, top: Path) -> bool:
    """Whether ``path``, once its links are followed, is ``top`` or under it; never one that cannot
    be followed, such as a path with a NUL byte, which names no file."""
    try:
        return path.resolve().is_relative_to(top)
    except (OSError, RuntimeError, ValueError):
        return False


def macro_keep(
    project: DbtProject, keep: Callable[[Iterable[Path]], list[Path]] | None
) -> Callable[[Iterable[Path]], list[Path]]:
    """What chooses the project's macro files: a file in the folder the build reads, once its links
    are followed, is read, as its macro paths may lead anywhere in it
    (:attr:`DbtProject.boundary`); ``keep`` chooses among the rest (a link out of that folder, or
    a macro path above it, read only when the project is trusted), and without it none of them is
    read."""
    top = project.boundary

    def kept(files: Iterable[Path]) -> list[Path]:
        listed = list(files)
        inside = {f for f in listed if _resolves_within(f, top)}
        rest = [f for f in listed if f not in inside]
        chosen = set(keep(rest)) if keep is not None and rest else set()
        return [f for f in listed if f in inside or f in chosen]

    return kept


def kept_files(project: DbtProject, trusted: bool) -> Callable[[Iterable[Path]], list[Path]]:
    """What chooses which of the project's files are read where no build's configuration does (a
    diff, a review): all of them once the project is trusted, and until then only those in the
    folder the build reads (:attr:`DbtProject.boundary`) once their links are followed, as an
    untrusted build reads them."""
    if trusted:
        return list
    top = project.boundary

    def kept(files: Iterable[Path]) -> list[Path]:
        return [f for f in files if _resolves_within(f, top)]

    return kept


DEFAULT_TARGET = 'prod'
"""The target a model is read for when nothing names one: the numbers the business reads are
built by production, so a model is read as a production target builds it, not as a developer's
``dev`` target samples it."""


def profile_paths(project: DbtProject) -> list[Path]:
    """The profiles.yml files dbt reads the project's profile from, in dbt's order: the one in
    ``DBT_PROFILES_DIR`` (relative to the project, where dbt runs), the project's own, and
    ``~/.dbt/profiles.yml``; only the project's own where the user's settings are not read
    (:attr:`DbtProject.user_settings`). A file of the repository (the project's own, or one in a
    folder ``DBT_PROFILES_DIR`` names that is in the repository, as named or once its links are
    followed) is left out when it is not a regular file of the repository (a symbolic link, or one
    that leads outside it), so a repository cannot have its profile read from elsewhere on the
    machine; only the user chooses a file outside it."""
    own = project.root / 'profiles.yml'
    found = [own] if _own_file(own, project.root) else []
    if not project.user_settings:
        return found
    repository = project.repository or project.root
    folder = os.environ.get('DBT_PROFILES_DIR')
    if folder:
        named = project.root / folder / 'profiles.yml'
        if not _in_repository(named.parent, repository) or _own_file(named, repository):
            found.insert(0, named)
    return [*found, Path.home() / '.dbt' / 'profiles.yml']


def _in_repository(folder: Path, repository: Path) -> bool:
    """Whether ``folder`` is in the repository, where it is named (a link there to elsewhere is
    the repository's) or where its links lead (a link elsewhere to the repository's folder)."""
    named = Path(os.path.normpath(folder.absolute()))
    if named.is_relative_to(Path(os.path.normpath(repository.absolute()))):
        return True
    try:
        return folder.resolve().is_relative_to(repository.resolve())
    except (OSError, RuntimeError):
        return True  # a folder that cannot be resolved is read only as the repository's own


def _own_file(path: Path, root: Path) -> bool:
    """Whether ``path`` is a regular file, not a symbolic link, that is inside ``root``."""
    try:
        return stat.S_ISREG(os.lstat(path).st_mode) and path.resolve().is_relative_to(root.resolve())
    except OSError:
        return False


_ENV_VAR_CALL = re.compile(
    r"\{\{\s*env_var\(\s*['\"]([^'\"]+)['\"]\s*(?:,\s*['\"]([^'\"]*)['\"]\s*)?\)\s*(?:\|\s*\w+\s*)?\}\}"
)


def render_profile_value(value: Any, expand: bool) -> Any:
    """A profile value with dbt's ``env_var()`` read from the environment. An untrusted profile
    is never expanded: a value that would read the environment is kept as written."""
    if isinstance(value, str) and expand:
        rendered = _ENV_VAR_CALL.sub(lambda m: os.environ.get(m.group(1), m.group(2) or ''), value)
        return None if '{{' in rendered or '{%' in rendered else rendered
    return value


def _profiles(path: Path) -> Any:
    """What a profiles.yml holds; None where it is not a regular file or cannot be read."""
    try:
        if not stat.S_ISREG(path.stat().st_mode):
            return None
        return yamlio.read(path)
    except (OSError, yaml.YAMLError):
        return None


def _environment_target(project: DbtProject) -> str | None:
    """``DBT_TARGET``, where the user's settings are read (:attr:`DbtProject.user_settings`)."""
    return (os.environ.get('DBT_TARGET') or None) if project.user_settings else None


DBT_DEFAULT_TARGET = 'dev'
"""The target dbt reads when the profile names none."""


@dataclass(frozen=True)
class ProfileTarget:
    """The target of a dbt project's profile, as :func:`profile_target` chooses it."""

    path: Path
    """The profiles.yml it was read from."""
    name: str | None
    """Its name: ``[dbt] target``, else ``DBT_TARGET``, else the profile's ``target``; None when
    none names one (its settings are then :data:`DBT_DEFAULT_TARGET`'s) or the name is a template
    not read."""
    output: dict[str, Any] | None
    """Its settings, ``env_var()`` read only where expanded; None when the profile has no such
    target, or its name is a template not read."""
    outputs: dict[str, dict[str, Any]]
    """Every target of the profile, as written."""


def profile_target(
    project: DbtProject,
    configured: str | None = None,
    expand: Callable[[Path], bool] | None = None,
) -> ProfileTarget | None:
    """The target of the project's dbt profile, the one reader of it: from the first profiles.yml
    (:func:`profile_paths`) that has the profile, where dbt reads only the first that exists.
    The target is ``configured`` (``[dbt] target``), else ``DBT_TARGET``, else the profile's ``target``, else :data:`DBT_DEFAULT_TARGET`. ``expand`` says of each file whether
    its ``env_var()`` calls may read the environment (by default none may): an unexpanded value
    is kept as written, and a target's name written as a template names none."""
    if not project.profile:
        return None
    for path in profile_paths(project):
        if path not in project.profiles:
            project.profiles[path] = _profiles(path)
        profiles = project.profiles[path]
        profile = profiles.get(project.profile) if isinstance(profiles, dict) else None
        if not isinstance(profile, dict):
            continue
        expanded = expand(path) if expand else False
        given = configured or _environment_target(project) or profile.get('target')
        named = render_profile_value(given, expanded)
        name = named.strip() if isinstance(named, str) and named.strip() and not _templated(named) else None
        outputs = profile.get('outputs')
        outputs = (
            {str(k): v for k, v in outputs.items() if isinstance(v, dict)}
            if isinstance(outputs, dict)
            else {}
        )
        output = outputs.get(name or DBT_DEFAULT_TARGET) if name or given is None else None
        found = ProfileTarget(
            path,
            name,
            None if output is None else {k: render_profile_value(v, expanded) for k, v in output.items()},
            outputs,
        )
        return found
    return None


def _templated(value: str) -> bool:
    return '{{' in value or '{%' in value


def target_name(project: DbtProject, configured: str | None = None) -> str:
    """The name ``target.name`` gives in the project's models, as dbt would compile them: that of
    the profile's target (:func:`profile_target`), read as data, else ``configured`` or
    ``DBT_TARGET``, else :data:`DEFAULT_TARGET` when there is no profile, it names no target, or
    its target is written as a template, which rendering would read the environment for."""
    chosen = profile_target(project, configured)
    return (chosen.name if chosen else None) or configured or _environment_target(project) or DEFAULT_TARGET


def target_location(project: DbtProject, target: str) -> tuple[str | None, str | None]:
    """What ``target.schema`` and ``target.database`` give in the project's models for the target
    ``target`` (:func:`target_name`): the schema and database of that output of the project's
    profile (:func:`profile_target`), by the names each adapter gives them (a BigQuery ``dataset``
    and ``project``, a Postgres ``dbname``), or DuckDB's own defaults. Each is None where no profile
    gives it, or gives it as a template, which rendering would read from the environment. Only
    read, as data."""
    chosen = profile_target(project, target)
    output = chosen.output if chosen is not None else None
    if output is None:
        return None, None
    schema, database = _plain(output, 'schema', 'dataset'), _plain(output, 'database', 'project', 'dbname')
    if str(output.get('type', '')).lower() == 'duckdb':
        # dbt-duckdb's schema is main unless set, and its database is the file's name.
        file = output.get('path')
        named = _plain(output, 'path')
        stem = 'memory' if file in (None, ':memory:') else Path(named).stem if named else None
        schema, database = schema or 'main', database or stem
    return schema, database


def _plain(output: dict[str, Any], *keys: str) -> str | None:
    """The first of ``keys`` a profile's output or dbt_project.yml gives, as written; None for a
    template."""
    value = next((output[k] for k in keys if output.get(k) is not None), None)
    text = str(value).strip() if isinstance(value, (str, int)) else ''
    return text if text and '{{' not in text and '{%' not in text else None


def built_vars(graph: Graph | None) -> dict[str, Any]:
    """The vars a graph's build was given (``meta.dbt_vars``: ``--vars``, not ``[dbt] vars``),
    which a reading of the project at another commit puts over that commit's own ``[dbt] vars``,
    as the build put them over the working tree's, so that both sides of a change read alike. A
    graph.json the repository commits is the repository's to write, so vars it records that
    ``--vars`` would refuse (:func:`konstruct.engine.config.bounded_vars`) are left out, with a
    warning."""
    from konstruct.engine.config import ConfigError, bounded_vars

    found = graph.meta.get('dbt_vars') if graph is not None else None
    if found is None:
        return {}
    try:
        return bounded_vars(found, 'meta.dbt_vars')
    except ConfigError:
        # The reason would quote the graph's text, which the repository chose, on the terminal.
        log.warning(
            'meta.dbt_vars in graph.json cannot be read as dbt vars; each commit is read without them'
        )
        return {}


def target_environment(root: Path | None = None) -> dict[str, Any]:
    """What of :func:`target_name` comes from outside a repository: ``DBT_TARGET``,
    ``DBT_PROFILES_DIR`` and, by their digests, every profiles.yml it can read that is not in the
    repository at ``root`` (the user's own, and the one in ``DBT_PROFILES_DIR``, relative to
    ``root``), so that what is kept of a reading of a commit is not used for another target."""
    import hashlib

    paths = [Path.home() / '.dbt' / 'profiles.yml']
    if os.environ.get('DBT_PROFILES_DIR'):
        paths.append((root or Path.cwd()) / os.environ['DBT_PROFILES_DIR'] / 'profiles.yml')
    digests = {}
    for path in paths:
        try:
            digests[str(path)] = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
        except OSError:
            digests[str(path)] = None
    return {
        'DBT_TARGET': os.environ.get('DBT_TARGET'),
        'DBT_PROFILES_DIR': os.environ.get('DBT_PROFILES_DIR'),
        'profiles.yml': digests,
    }


# Tests as dbt YAML declares them


@dataclass
class TestDeclaration:
    """One generic test a dbt YAML file declares, on a model, seed, snapshot or source table, or on
    one of its columns."""

    __test__ = False  # not a pytest test class

    resource: str
    """``model``, ``seed``, ``snapshot`` or ``source``."""
    owner: str
    """The model's, seed's or snapshot's name, or for a source ``source.table``."""
    column: str | None
    """The column it tests, or None for a test of the whole relation."""
    test: str
    """The test as written, with any package (``dbt_utils.unique_combination_of_columns``)."""
    custom_name: str | None = None
    """The name a declaration gives the test (``name:``), if it gives one."""
    kwargs: dict[str, Any] = field(default_factory=dict)
    """Its arguments, with dbt 1.10's ``arguments:`` read as the arguments themselves."""
    config: dict[str, Any] = field(default_factory=dict)
    """Its configuration as dbt reads it: :data:`TEST_CONFIG` written beside its arguments or
    under ``arguments:``, and its own ``config``. A config beside the arguments that is false or
    empty gives way to the ``config`` whenever the test has one, and a null is left out, as in
    dbt; a test that gives one config truthy both ways, which dbt refuses to parse, is read by its
    ``config``."""
    id_kwargs: dict[str, Any] = field(default_factory=dict)
    """What the test's id in a manifest made from the project's files hashes: its arguments as
    Konstruct read them before it read the configs dbt allows beside them as config, so that the
    ids in a graph stay as they were."""

    def enabled(self, rendered: Callable[[str], str] | None = None) -> bool:
        """Whether dbt runs and lists the test, by its ``enabled`` config, a template rendered by
        ``rendered`` (read as enabled without it): dbt neither runs nor lists one turned off."""
        return truth(self.config.get('enabled', True), rendered)

    @property
    def short(self) -> str:
        """The test's name without its package (``unique_combination_of_columns``)."""
        return self.test.rsplit('.', 1)[-1]

    @property
    def package(self) -> str | None:
        return self.test.rsplit('.', 1)[0] if '.' in self.test else None

    @property
    def label(self) -> str:
        """The test as a change names it: its name as written, then any name it is given
        (``unique (order_key_is_unique)``)."""
        return f'{self.test} ({self.custom_name})' if self.custom_name else self.test


def yaml_tests(data: Any) -> list[TestDeclaration]:
    """Every generic test one parsed dbt YAML file declares, in the order it declares them. An
    entry that is not a test (a number, an empty mapping) is left out."""
    found: list[TestDeclaration] = []
    if not isinstance(data, dict):
        return found

    def add(resource: str, owner: str, column: str | None, entries: Any) -> None:
        for entry in entries if isinstance(entries, list) else []:
            declared = _test_declaration(resource, owner, column, entry)
            if declared is not None:
                found.append(declared)

    def declared(entry: dict[str, Any]) -> Any:
        return entry.get('data_tests') or entry.get('tests')

    for kind in ('models', 'seeds', 'snapshots'):
        for item in data.get(kind) or []:
            if not isinstance(item, dict) or not item.get('name'):
                continue
            name = str(item['name'])
            add(kind[:-1], name, None, declared(item))
            for column in item.get('columns') or []:
                if isinstance(column, dict) and column.get('name'):
                    add(kind[:-1], name, str(column['name']), declared(column))
    for source in data.get('sources') or []:
        if not isinstance(source, dict):
            continue
        for table in source.get('tables') or []:
            if isinstance(table, dict) and table.get('name'):
                owner = f'{source.get("name")}.{table["name"]}'
                add('source', owner, None, declared(table))
                for column in table.get('columns') or []:
                    if isinstance(column, dict) and column.get('name'):
                        add('source', owner, str(column['name']), declared(column))
    return found


def truth(value: Any, rendered: Callable[[str], str] | None = None) -> bool:
    """Whether dbt reads a config such as ``enabled`` as true: text but ``false``, ``no``, ``off``
    and ``0``, a template as ``rendered`` gives it (true without it), and a null as false."""
    if isinstance(value, bool):
        return value
    if not isinstance(value, str):
        return value is not None and value != 0
    if '{{' in value or '{%' in value:
        value = rendered(value) if rendered is not None else 'true'
    return value.strip().lower() not in ('false', 'no', 'off', '0')


TEST_CONFIG = (
    'severity',
    'tags',
    'enabled',
    'where',
    'limit',
    'warn_if',
    'error_if',
    'fail_calc',
    'store_failures',
    'store_failures_as',
    'sql_header',
    'meta',
    'database',
    'schema',
    'alias',
)
"""The configs a generic test may give beside its arguments or under ``arguments:``, as dbt reads
them (its ``CONFIG_ARGS``)."""


def _test_declaration(resource: str, owner: str, column: str | None, entry: Any) -> TestDeclaration | None:
    if isinstance(entry, str):
        return TestDeclaration(resource, owner, column, entry)
    if not isinstance(entry, dict) or not entry:
        return None
    if 'test_name' in entry:
        # The long form: the test's arguments beside its own name and test_name.
        test, custom = str(entry['test_name']), entry.get('name')
        args = {k: v for k, v in entry.items() if k not in ('test_name', 'name')}
    else:
        key, value = next(iter(entry.items()))
        test = str(key)
        args = dict(value) if isinstance(value, dict) else {}
        custom = args.pop('name', None)
    arguments = args.pop('arguments', None)
    arguments = arguments if isinstance(arguments, dict) else {}
    id_kwargs = {**{k: v for k, v in args.items() if k not in ('severity', 'where', 'config')}, **arguments}
    # dbt reads what is under ``arguments:`` as if written beside it before it takes out the
    # configs; each changes what passing the test says of the rows.
    kwargs = {**args, **arguments}
    beside = {key: kwargs.pop(key) for key in TEST_CONFIG if key in kwargs}
    own = kwargs.pop('config', None)
    # dbt takes a config beside the arguments that is false or empty from the test's ``config``
    # whenever it has one, even a ``config`` that does not give it, and leaves out a null. It
    # refuses to parse a test that gives one truthy both ways, which Konstruct reads by its config.
    lifted = {key: value for key, value in beside.items() if value or own is None}
    given = {**lifted, **(own if isinstance(own, dict) else {})}
    config = {key: value for key, value in given.items() if value is not None}
    name = str(custom) if custom else None
    return TestDeclaration(resource, owner, column, test, name, kwargs, config, id_kwargs)


def _newest_source_mtime(project: DbtProject) -> float:
    newest = (project.root / 'dbt_project.yml').stat().st_mtime
    for base in project.source_paths:
        if not base.is_dir():
            continue
        for path in base.rglob('*'):
            if path.suffix in ('.sql', '.yml', '.yaml', '.csv', '.py', '.md') and path.is_file():
                newest = max(newest, path.stat().st_mtime)
    return newest


def _names_a_missing_file(project: DbtProject) -> bool:
    """Whether the manifest names a file of the project that is no longer there: a deleted or
    moved model, seed or YAML file leaves no file newer than the manifest."""
    try:
        manifest = jsonio.loads(project.manifest_path.read_bytes())
    except (OSError, ValueError):
        return True
    items = [*(manifest.get('nodes') or {}).values(), *(manifest.get('sources') or {}).values()]
    for item in items:
        if not isinstance(item, dict) or item.get('package_name') != project.name:
            continue
        path = item.get('original_file_path')
        if isinstance(path, str) and path and not (project.root / path).exists():
            return True
    return False


def files_behind(project_root: Path, manifest: dict[str, Any], item: dict[str, Any]) -> list[Path]:
    """The files besides its own that a dbt node's compiled SQL and configuration follow from:
    ``dbt_project.yml``, ``packages.yml``, the YAML that gives its properties, the YAML of the
    sources it reads, and the files of the macros it calls, directly or through other macros,
    where they are in the project or its installed packages."""
    found = [project_root / 'dbt_project.yml', project_root / 'packages.yml']
    patch = item.get('patch_path')
    if isinstance(patch, str) and patch:
        found.append(project_root / patch.split('://', 1)[-1])
    depends = item.get('depends_on') or {}
    for node_id in depends.get('nodes') or []:
        source = (manifest.get('sources') or {}).get(node_id)
        if isinstance(source, dict) and source.get('original_file_path'):
            found.append(project_root / str(source['original_file_path']))
    found += [path for _, path in macros_of(project_root, manifest, item)]
    return [f for f in dict.fromkeys(found) if f.is_file()]


def macros_of(
    project_root: Path, manifest: dict[str, Any], item: dict[str, Any]
) -> Iterator[tuple[dict[str, Any], Path]]:
    """Each macro a node calls, directly or through other macros, with the file that defines it in
    the project or an installed package."""
    every = manifest.get('macros') or {}
    pending, seen = list((item.get('depends_on') or {}).get('macros') or []), set()
    while pending:
        macro_id = pending.pop()
        macro = every.get(macro_id)
        if macro_id in seen or not isinstance(macro, dict):
            continue
        seen.add(macro_id)
        path = macro_file(project_root, item, macro)
        if path is not None:
            yield macro, path
        pending.extend((macro.get('depends_on') or {}).get('macros') or [])


def macro_file(project_root: Path, item: dict[str, Any], macro: dict[str, Any]) -> Path | None:
    """The file that defines ``macro``: in the project of ``item``, or in an installed package;
    None for dbt's own and an adapter's macros, which are not files of the project."""
    path = macro.get('original_file_path')
    if not isinstance(path, str) or not path:
        return None
    package = macro.get('package_name')
    if package == item.get('package_name'):
        return project_root / path
    installed = project_root / 'dbt_packages' / str(package) / path
    return installed if installed.is_file() else None


def artefacts_stale(
    project: DbtProject, vars: Mapping[str, Any] | None = None, recorded: Mapping[str, Any] | None = None
) -> bool:
    """Whether dbt's artefacts need dbt to run again: the manifest is missing, older than the
    project's files or names one that is gone, or was made with vars (``recorded``,
    :func:`made_with`) other than the ``vars`` a build reads the project with, since dbt decides
    which models a var enables, and compiles their SQL, when it writes the manifest."""
    return not project.manifest_path.is_file() or not same_vars(vars, recorded) or _older(project)


def _older(project: DbtProject) -> bool:
    return _newest_source_mtime(project) > project.manifest_path.stat().st_mtime or _names_a_missing_file(
        project
    )


def same_vars(one: Mapping[str, Any] | None, other: Mapping[str, Any] | None) -> bool:
    """Whether two sets of vars are the same, as dbt reads them: ``1`` is not ``true``, nor
    ``1.0``, as Python's own comparison would have it."""
    return jsonio.dumps(dict(one or {}), sort_keys=True) == jsonio.dumps(dict(other or {}), sort_keys=True)


VARS_CACHE = 'dbt-vars'
"""The directory in the user's cache (:func:`konstruct.engine.snapshot.user_cache`) that records
the vars Konstruct last ran dbt with, one file for each manifest (:func:`made_with`)."""
_MAX_RECORD_BYTES = 1024 * 1024
_MANIFEST_HEAD = 64 * 1024
"""How much of a manifest's start is read for its ``invocation_id``: dbt writes ``metadata``
first, with the id among its first keys, before the environment it records."""
_INVOCATION = re.compile(rb'"invocation_id"\s*:\s*"([0-9A-Za-z-]{1,64})"')


def invocation(manifest_path: Path) -> str | None:
    """The ``invocation_id`` dbt wrote at the start of a manifest, which is new for every run of
    dbt; None when the file cannot be read or has none."""
    try:
        with manifest_path.open('rb') as file:
            head = file.read(_MANIFEST_HEAD)
    except OSError:
        return None
    found = _INVOCATION.search(head)
    return found.group(1).decode('ascii') if found is not None else None


def _vars_record(project: DbtProject) -> tuple[Path, str] | None:
    """Where the vars of the project's manifest are recorded, and the manifest's resolved path,
    which names the record; None where the user has no cache (in CI), or where the manifest's path
    cannot be resolved (a link that leads to itself), as for a manifest that is not there."""
    import hashlib

    from konstruct.engine import snapshot

    directory = snapshot.user_cache(VARS_CACHE)
    if directory is None:
        return None
    try:
        manifest = str(project.manifest_path.resolve())
    except (OSError, RuntimeError):  # RuntimeError: a loop of links, before Python 3.13
        return None
    return (
        directory / f'{hashlib.sha256(manifest.encode("utf-8", "surrogateescape")).hexdigest()}.json',
        manifest,
    )


def made_with(project: DbtProject) -> dict[str, Any]:
    """The vars the project's manifest was made with: those Konstruct gave dbt in the run that
    wrote it (:func:`record_vars`), else none. The record is the manifest's, whatever output
    directory a build writes to, and holds the ``invocation_id`` of that run, so a manifest dbt
    wrote since, run by hand or by another tool, is read as made with no vars. It is read only from
    a file and directory that are the user's own, as Konstruct's other caches are."""
    from konstruct.engine import snapshot
    from konstruct.engine.config import ConfigError, bounded_vars

    located = _vars_record(project)
    current = invocation(project.manifest_path)
    if located is None or current is None:
        return {}
    path, manifest = located
    try:
        if not (snapshot.private(path.parent) and snapshot.private(path)):
            return {}
        if path.stat().st_size > _MAX_RECORD_BYTES:
            return {}
        found = jsonio.loads(path.read_bytes())
    except (OSError, ValueError):
        return {}
    if (
        not isinstance(found, dict)
        or found.get('manifest') != manifest
        or found.get('invocation_id') != current
    ):
        return {}
    try:
        return bounded_vars(found.get('vars'), 'the record of dbt vars')
    except ConfigError:
        return {}


def record_vars(project: DbtProject, vars: Mapping[str, Any] | None) -> None:
    """Record that dbt has just written the project's manifest with ``vars``, in the user's cache
    (:func:`made_with`). Without vars there is nothing to record, as a manifest without a record is
    read as made with none. A record that cannot be written is left unwritten: a later build with
    the same vars then runs dbt again."""
    from konstruct.engine import snapshot

    located = _vars_record(project)
    if located is None:
        return
    path, manifest = located
    current = invocation(project.manifest_path)
    with contextlib.suppress(OSError):
        if not vars or current is None:
            path.unlink(missing_ok=True)
        elif snapshot.private_directory(path.parent):
            record = {'version': 1, 'manifest': manifest, 'invocation_id': current, 'vars': dict(vars)}
            jsonio.write_text(path, jsonio.dumps(record))
            # Under a umask that lets the group write, made_with would refuse it, and dbt would
            # run on every build; an existing file keeps its mode when written over, so set it.
            path.chmod(0o600)


def ensure_artefacts(
    project: DbtProject,
    *,
    run_dbt: bool,
    graph: Graph,
    why_not: str = 'running dbt is disabled',
    vars: Mapping[str, Any] | None = None,
) -> str:
    """Run ``dbt docs generate`` (or ``dbt parse``) when the artefacts are missing or stale.
    Returns what happened, for the build summary.

    Args:
        project: The dbt project.
        run_dbt: Whether dbt may run.
        graph: The graph that receives the warnings.
        why_not: Why dbt is not run when ``run_dbt`` is false, for the warning and the summary.
        vars: The vars dbt is given, as its ``--vars``. A manifest :func:`made_with` others is
            stale, and the vars of a run of dbt are recorded as soon as it succeeds
            (:func:`record_vars`).
    """
    made = made_with(project)
    if not artefacts_stale(project, vars, made):
        return 'artefacts up to date'
    missing = not project.manifest_path.is_file()
    older = not missing and _older(project)
    state = 'missing' if missing else 'older than the project files' if older else 'made with other vars'

    def other_vars(why: str) -> None:
        if not missing and not same_vars(vars, made):
            graph.warn(
                f'dbt: {project.name}: target/manifest.json was not made with the vars this build is '
                f'given ([dbt] vars and --vars), and {why}; the models it enables, and their compiled '
                'SQL, follow the vars dbt was run with: run dbt with the same vars, or let Konstruct run it'
            )

    if not run_dbt:
        if missing:
            graph.warn(
                f'dbt: {project.name}: target/manifest.json is missing and {why_not}; the models are '
                "read from their files, rendered by Konstruct's own sandbox"
            )
            return f'no manifest; {why_not}; models read from their files'
        if older:
            graph.warn(f'dbt: {project.name}: target/manifest.json is {state}; using it anyway')
        other_vars(why_not)
        return f'manifest is stale; {why_not}' if older else f'manifest was made with other vars; {why_not}'
    dbt = shutil.which('dbt')
    if dbt is None:
        if missing or older:
            graph.warn(
                f'dbt: {project.name}: target/manifest.json is {state} and dbt is not on PATH; '
                'run `dbt docs generate` in the project'
            )
        other_vars('dbt is not on PATH')
        return f'manifest {"is" if missing or older else "was"} {state} and dbt is not on PATH'
    env = dict(os.environ)
    # Konstruct makes no network requests of its own beyond the warehouses; dbt's anonymous usage
    # events would be one, so they are turned off for the runs Konstruct starts.
    env['DBT_SEND_ANONYMOUS_USAGE_STATS'] = 'false'
    env['DO_NOT_TRACK'] = '1'
    if (project.root / 'profiles.yml').is_file() and 'DBT_PROFILES_DIR' not in env:
        env['DBT_PROFILES_DIR'] = str(project.root)
    for command in (['docs', 'generate'], ['parse']):
        log.info('running dbt %s in %s', ' '.join(command), project.root)
        # Konstruct only parses and compiles, so a require-dbt-version pin need not block it.
        given = ['--vars', jsonio.dumps(dict(vars))] if vars else []
        result = subprocess.run(
            [dbt, *command, '--quiet', '--no-version-check', *given],
            cwd=project.root,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode == 0:
            record_vars(project, vars)
            if command == ['parse']:
                graph.warn(
                    f'dbt: {project.name}: `dbt docs generate` failed, so models are read from '
                    'uncompiled SQL and warehouse column types come from other inputs'
                )
            return f'ran dbt {" ".join(command)}'
        graph.warn(
            f'dbt: {project.name}: `dbt {" ".join(command)}` failed: {dbt_error(result.stdout + result.stderr)}'
        )
    return 'dbt failed'


_ANSI = re.compile(r'\x1b\[[0-9;]*m')
_TIMESTAMP = re.compile(r'^\d\d:\d\d:\d\d\s+')


def dbt_error(output: str, limit: int = 400) -> str:
    """The useful part of dbt's error output, on one line."""
    lines = [_TIMESTAMP.sub('', _ANSI.sub('', line)).strip() for line in output.splitlines()]
    lines = [line for line in lines if line]
    for index, line in enumerate(lines):
        if 'Encountered an error' in line:
            lines = lines[index + 1 :]
            break
    else:
        errors = [line for line in lines if 'error' in line.lower()]
        lines = errors or lines[-3:]
    text = ' '.join(line for line in lines if not line.startswith('Error encountered in '))
    text = text or (lines[-1] if lines else 'no output')
    return text if len(text) <= limit else text[: limit - 3] + '...'


def parse_relation_name(name: str | None, dialect: str | None) -> str | None:
    """The key of a relation name as a manifest writes it, in the SQL dialect of its adapter."""
    return relation_name(name, dialect) if name else None


def _description(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


_REF = re.compile(
    r"\{\{\s*ref\(\s*['\"]([^'\"]+)['\"]\s*(?:,\s*['\"]([^'\"]+)['\"]\s*)?(?:,\s*v(?:ersion)?\s*=\s*[^)]*)?\)\s*\}\}"
)
_SOURCE = re.compile(r"\{\{\s*source\(\s*['\"]([^'\"]+)['\"]\s*,\s*['\"]([^'\"]+)['\"]\s*\)\s*\}\}")


def render_refs(raw: str, manifest: dict[str, Any]) -> str:
    """Best-effort rendering of uncompiled dbt SQL: resolve ref() and source(), drop other Jinja."""

    by_name: dict[str, str] = {}
    by_package: dict[tuple[str, str], str] = {}
    for node in manifest.get('nodes', {}).values():
        if node.get('resource_type') in RELATION_TYPES and node.get('relation_name'):
            by_name.setdefault(node['name'], node['relation_name'])
            by_package[(node['package_name'], node['name'])] = node['relation_name']
    sources: dict[tuple[str, str], str] = {
        (s['source_name'], s['name']): s['relation_name']
        for s in manifest.get('sources', {}).values()
        if s.get('relation_name')
    }
    return _render_refs_in(raw, by_name, by_package, sources)


def _render_refs_in(
    raw: str,
    by_name: dict[str, str],
    by_package: dict[tuple[str, str], str],
    sources: dict[tuple[str, str], str],
) -> str:
    from konstruct.core.sql import strip_templating

    def ref(match: re.Match[str]) -> str:
        first, second = match.group(1), match.group(2)
        if second:
            return by_package.get((first, second), second)
        return by_name.get(first, first)

    def source(match: re.Match[str]) -> str:
        return sources.get((match.group(1), match.group(2)), f'{match.group(1)}.{match.group(2)}')

    return strip_templating(_SOURCE.sub(source, _REF.sub(ref, raw)))


def unsure_enabled(models: list[str]) -> str:
    """What to say of the models kept although whether dbt enables them cannot be told
    (:attr:`konstruct.inputs.dbt_commit.ManifestAt.unsure_enabled`), naming the first ten: a
    package whose every model asks one of its macros, not installed, would fill a screen."""
    count = f'{len(models)} model' + ('' if len(models) == 1 else 's')
    named = ', '.join(models[:10]) + (f' and {len(models) - 10} more' if len(models) > 10 else '')
    return (
        f'whether dbt enables {count} depends on what Konstruct does not know (a macro or name '
        'nothing defines, a var or env_var without a default, the adapter, a block around '
        f'config(), or Jinja that does not close), so {"it is" if len(models) == 1 else "they are"} '
        f'kept: {named}'
    )


def _from_files(
    project: DbtProject,
    keep: Callable[[Iterable[Path]], list[Path]] | None,
    target: str,
    graph: Graph,
    packages: Sequence[Package] | None,
    vars: Mapping[str, Any] | None,
    adapter: str | None,
) -> Any:
    """The manifest of a project dbt has not parsed, made from its files alone
    (:func:`konstruct.inputs.dbt_commit.files_manifest`) for ``adapter``, as dbt's own artefacts
    are read."""
    import tempfile

    from konstruct.inputs.dbt_commit import files_manifest

    unsure: list[str] = []
    made = files_manifest(
        project,
        keep or kept_files(project, False),
        target=target,
        unsure=unsure,
        packages=packages,
        vars=vars,
        adapter=adapter,
    )
    if unsure:
        graph.warn(f'dbt: {project.name}: {unsure_enabled(unsure)}')
    with tempfile.TemporaryDirectory(prefix='konstruct-manifest-') as directory:
        path = Path(directory) / 'manifest.json'
        path.write_text(jsonio.dumps(made), encoding='utf-8')
        return read_artefact(path)


def load(
    project: DbtProject,
    graph: Graph,
    *,
    dialect: str | None,
    keep: Callable[[Iterable[Path]], list[Path]] | None = None,
    target: str | None = None,
    packages: Sequence[Package] | None = None,
    vars: Mapping[str, Any] | None = None,
    adapter: str | None = None,
) -> DbtLoad | None:
    """Add a dbt project's nodes, columns, tests and exposures to ``graph``, its SQL read in
    ``dialect``, else that of the manifest's adapter, when sqlglot has one. ``keep`` chooses
    which files may be read to render uncompiled models (by default, those an untrusted project
    may read, :func:`kept_files`); ``target`` is the
    target konstruct.toml names them to be read for (:func:`target_name`); ``packages`` are the
    packages Konstruct fetched for a project without ``dbt_packages/``
    (:mod:`konstruct.inputs.packages`), whose macros the models are rendered with; ``vars`` go
    over the project's own wherever a model, a macro or the project's YAML reads one
    (:func:`konstruct.inputs.jinja.project_vars`); ``adapter`` is the adapter type the models of
    a project without a manifest are rendered for, as dbt would render them for its profile's
    (:func:`konstruct.inputs.dialect.render_adapter`), so ``adapter.dispatch`` chooses that
    adapter's macros: it names no dialect itself."""
    # The SQL parser, which finding a project and reading its configuration do not need.
    from konstruct.core.sql import dialect_for
    from konstruct.inputs.dialect import plain_type

    named = target_name(project, target)
    made = not project.manifest_path.is_file()
    manifest = (
        _from_files(project, keep, named, graph, packages, vars, adapter)
        if made
        else read_artefact(project.manifest_path)
    )
    if manifest is None:
        graph.warn(f'dbt: {project.name}: no readable manifest at {project.manifest_path}')
        return None
    catalog = read_artefact(project.catalog_path)
    named_adapter = None if made else plain_type(manifest.adapter_type())
    dialect = dialect or dialect_for(named_adapter)
    root = project.root
    graph_root = Path(str(graph.meta.get('root', root)))
    # The project's {% docs __overview__ %} block, which dbt's documentation site opens on.
    overview = manifest.overview(project.name)
    if overview:
        graph.meta.setdefault('overviews', {})[project.name] = overview
    known = known_packages(root, manifest.macro_packages()) | {p.name for p in packages or ()}
    variables = project_vars(root, manifest.project_name(), known, vars)
    found = manifest.load(
        graph,
        catalog,
        project.name,
        root,
        graph_root,
        dialect,
        project.macro_paths,
        macro_keep(project, keep),
        variables,
        named,
        packages=None if packages is None else [p.spec() for p in packages],
        dispatch=dispatch_order(root),
    )
    models = [ModelSql(*row) for row in found['models']]
    for at, relations in found['columns_asked'].items():
        models[at].columns_asked = list(relations)
    for name in found['package_clashes']:
        graph.warn(
            f'dbt: {project.name}: the dbt package {name} is named like a name every model sees '
            '(a name of dbt or Jinja, the project or one of its macros), so its macros are not used'
        )
    for path, names, total, callers in found['unparsed_macros']:
        graph.warn(f'dbt: {project.name}: {_unparsed(path, graph_root, names, total, callers)}')
    for name, cause, calls in found['unfollowed_overrides']:
        graph.warn(
            f"dbt: {project.name}: the project's macro {name}() {_UNFOLLOWED[cause]}, so "
            f'{calls} call{"" if calls == 1 else "s"} of it resolve{"s" if calls == 1 else ""} as '
            f"dbt's own {name}()"
        )
    if found['run_hooks']:
        # on-run-start and on-run-end: SQL dbt runs around the build, which can change any table.
        graph.meta.setdefault('dbt_run_hooks', {})[project.name] = found['run_hooks']
    if found['build_macros']:
        # Macros of the project or a package that replace how dbt creates views and tables.
        graph.meta.setdefault('dbt_build_macros', {})[project.name] = found['build_macros']
    if found['unrendered']:
        by_name, by_package, sources = found['tables']
        for at, raw in found['unrendered'].items():
            models[at].sql = _render_refs_in(raw, by_name, by_package, sources)

    def rel_path(item: dict[str, Any]) -> str | None:
        path = item.get('original_file_path')
        if not path:
            return None
        return os.path.relpath(root / str(path), str(graph_root))

    sections = {k: v for k in ('semantic_models', 'metrics') if isinstance(v := manifest.section(k), dict)}
    layer = semantic_layer(sections, rel_path)
    semantic = _layer_metrics(layer)
    if semantic:
        graph.meta.setdefault('dbt_metrics', []).extend(semantic)
    return DbtLoad(
        project=project,
        dialect=dialect,
        models=models,
        default_catalog=found['default_catalog'],
        default_schema=found['default_schema'],
        manifest_checksum=found['manifest_checksum'],
        has_catalog=catalog is not None,
        catalogued=found['catalogued'],
        counts=found['counts'],
        semantic=layer if layer['models'] or layer['metrics'] else None,
        packages=frozenset(known),
        adapter=named_adapter,
    )


# Why calls of a project's override of ref() or source() were not followed, as the renderer
# names it, in the words of the warning.
_UNFOLLOWED = {
    'unknown': 'reads what Konstruct cannot know',
    'depth': (
        'calls an override of ref() or source() more than 8 deep, as one that sends each name on to '
        'another without end does'
    ),
    'arguments': (
        'calls an override of ref() or source() with more than 8 arguments, or one that is not text '
        'of up to 1,024 bytes, a number, a boolean or none'
    ),
}


def _unparsed(path: str, graph_root: Path, names: list[str], total: int, callers: int) -> str:
    """What to say of a macro file with ``total`` macros that do not parse, the first of them
    ``names``, which ``callers`` models call: the file's other macros are read, as dbt reads each of
    a file's macros on its own."""
    where = os.path.relpath(path, graph_root) if path else 'a macro file'
    one = total == 1
    listed = ', '.join(names) + (f' and {total - len(names):,} more' if total > len(names) else '')
    macros = f'the macro{"" if one else "s"} {listed} do{"es" if one else ""} not parse'
    them = 'it' if one else 'them'
    models = f'{callers} model{"" if callers == 1 else "s"} call{"s" if callers == 1 else ""} {them}'
    return f'{where}: {macros}; {models} and {"is" if callers == 1 else "are"} read without {them}'


def headed_seeds(
    graph: Graph, project: DbtProject, keep: Callable[[Iterable[Path]], list[Path]] | None = None
) -> set[str]:
    """The project's seeds whose columns are all known without a catalog, each given the columns of
    its CSV header that its YAML does not list: the header names every column dbt loads, so
    ``select *`` over the seed, and over the models that read it, expands to known columns. Only a
    regular CSV file inside the project and outside ``.git``, reached through no link, is read, and
    only its first line, split at the seed's ``delimiter``. The header is also the node's
    ``listing``, in the file's order."""
    import csv
    import io

    root = project.root.resolve()
    graph_root = Path(str(graph.meta.get('root', project.root)))
    found = set()
    for node in graph.relations():
        if node.kind != 'seed' or 'dbt' not in node.origins or not node.path:
            continue
        if node.attrs.get('package') not in (None, project.name):
            continue
        path = (graph_root / node.path).absolute()
        try:
            resolved = path.resolve()
            if resolved != path or not resolved.is_relative_to(root) or not resolved.is_file():
                continue
            if resolved.suffix.lower() != '.csv' or '.git' in resolved.relative_to(root).parts:
                continue  # a seed is a CSV file, and nothing in git's own directory is one
            if keep is not None and not keep([resolved]):
                continue
            with resolved.open('rb') as file:
                first = file.readline(1_000_000).decode('utf-8', errors='replace')
        except OSError:
            continue
        delimiter = node.attrs.get('delimiter')
        if not (isinstance(delimiter, str) and len(delimiter) == 1 and delimiter not in '\r\n"'):
            delimiter = ','
        reader = csv.reader(io.StringIO(first.removeprefix('\ufeff')), delimiter=delimiter)
        header = [c.strip() for c in next(reader, [])]
        if not header or not all(header):
            continue
        known = node.attrs.get('listing')
        if known is None:
            # What the file says, in its order: the names only, since a header has no types.
            # `quoted` is whether dbt quotes the names when it loads the seed: its `quote_columns`, or
            # None for the adapter's own default.
            quote = node.attrs.get('quote_columns')
            node.attrs['listing'] = [
                {
                    'name': name,
                    'type': None,
                    'source': 'header',
                    'quoted': quote if isinstance(quote, bool) else None,
                }
                for name in header
            ]
        elif [str(e.get('name')) for e in known] != header:
            # A catalog written before the file changed: the two disagree, so neither is trusted.
            node.attrs['listing'] = []
        names = {c.name.lower() for c in graph.columns_of(node.id)}
        for name in header:
            if name.lower() not in names:
                graph.add_column(node, name, origin='dbt')
                names.add(name.lower())
        found.add(node.id)
    return found


def semantic_layer(
    manifest: dict[str, Any], rel_path: Callable[[dict[str, Any]], str | None]
) -> dict[str, Any]:
    """dbt's semantic layer (MetricFlow) as the manifest has it, as plain data: each semantic model
    with the dbt node it reads, its entities, dimensions and measures, and each metric with its
    type, the measure or metrics it is made of and the filters it and each input apply, as dbt
    writes them (``{{ Dimension('order__status') }} = 'done'``). Only read, never run:
    :mod:`konstruct.semantics.metricflow` makes business terms of it, and the ontology's metrics
    show the metrics (:func:`semantic_metrics`)."""
    models: list[dict[str, Any]] = []
    for model in (manifest.get('semantic_models') or {}).values():
        if not isinstance(model, dict) or not model.get('name'):
            continue
        nodes = [str(n) for n in (model.get('depends_on') or {}).get('nodes') or []]
        defaults = model.get('defaults')
        models.append(
            {
                'name': str(model['name']),
                'model': nodes[0] if nodes else None,
                'path': rel_path(model),
                'primary_entity': _text(model.get('primary_entity')),
                'agg_time_dimension': _text(defaults.get('agg_time_dimension'))
                if isinstance(defaults, dict)
                else None,
                'entities': _elements(model.get('entities'), ('type',)),
                'dimensions': [
                    {**item, 'granularity': _granularity(raw)}
                    for raw, item in zip(
                        [d for d in model.get('dimensions') or [] if isinstance(d, dict) and d.get('name')],
                        _elements(model.get('dimensions'), ('type',)),
                        strict=True,
                    )
                ],
                'measures': [
                    {
                        **item,
                        'agg': _text(raw.get('agg')),
                        'label': _text(raw.get('label')),
                        'description': _description(raw.get('description')),
                        'agg_time_dimension': _text(raw.get('agg_time_dimension')),
                        'non_additive': _named(raw.get('non_additive_dimension')),
                    }
                    for raw, item in zip(
                        [m for m in model.get('measures') or [] if isinstance(m, dict) and m.get('name')],
                        _elements(model.get('measures'), ()),
                        strict=True,
                    )
                ],
            }
        )
    metrics: list[dict[str, Any]] = []
    for metric in (manifest.get('metrics') or {}).values():
        if not isinstance(metric, dict) or not metric.get('name'):
            continue
        given = metric.get('type_params')
        params: dict[str, Any] = given if isinstance(given, dict) else {}
        aggregation = params.get('metric_aggregation_params')
        cumulative = params.get('cumulative_type_params')
        entry = {
            'name': str(metric['name']),
            'label': _text(metric.get('label')),
            'description': _description(metric.get('description')),
            'type': str(metric.get('type') or 'metric'),
            'path': rel_path(metric),
            # The dbt package that declares it: an installed package's metrics are in the manifest too.
            'package': _text(metric.get('package_name')),
            'filters': _where_filters(metric.get('filter')),
            'measure': _input(params.get('measure')),
            'expr': _text(params.get('expr')),
            'numerator': _input(params.get('numerator')),
            'denominator': _input(params.get('denominator')),
            'inputs': [i for i in map(_input, params.get('metrics') or []) if i is not None],
            # A metric made directly over a semantic model, with no measure (dbt's newer spec).
            'aggregation': {
                'semantic_model': _text(aggregation.get('semantic_model')),
                'agg': _text(aggregation.get('agg')),
                'agg_time_dimension': _text(aggregation.get('agg_time_dimension')),
                'non_additive': _named(aggregation.get('non_additive_dimension')),
            }
            if isinstance(aggregation, dict)
            else None,
            'cumulative': _input(cumulative.get('metric')) if isinstance(cumulative, dict) else None,
            'windowed': bool(params.get('window') or params.get('grain_to_date'))
            or (
                isinstance(cumulative, dict)
                and bool(cumulative.get('window') or cumulative.get('grain_to_date'))
            ),
        }
        metrics.append(entry)
    return {
        'models': sorted(models, key=lambda m: m['name']),
        'metrics': sorted(metrics, key=lambda m: m['name']),
    }


def _elements(items: Any, keys: tuple[str, ...]) -> list[dict[str, Any]]:
    """The named entities, dimensions or measures of a semantic model, each with its expression
    (its name when it has none) and ``keys``."""
    found = []
    for item in items or []:
        if isinstance(item, dict) and item.get('name'):
            found.append(
                {
                    'name': str(item['name']),
                    'expr': str(item.get('expr') if item.get('expr') not in (None, '') else item['name']),
                    **{k: _text(item.get(k)) for k in keys},
                }
            )
    return found


def _granularity(dimension: dict[str, Any]) -> str | None:
    """The time granularity of a time dimension (``day``), as dbt declares it."""
    params = dimension.get('type_params')
    return _text(params.get('time_granularity')) if isinstance(params, dict) else None


def _named(value: Any) -> str | None:
    return str(value['name']) if isinstance(value, dict) and value.get('name') else None


def _text(value: Any) -> str | None:
    if isinstance(value, (str, int, float)) and not isinstance(value, bool) and str(value).strip():
        return str(value).strip()
    return None


def _input(value: Any) -> dict[str, Any] | None:
    """A metric's input (a measure, a numerator, a metric of a derived metric) with its alias,
    its filters and whether it is offset in time."""
    if isinstance(value, str) and value.strip():
        return {'name': value.strip(), 'alias': None, 'filters': [], 'offset': False}
    if not isinstance(value, dict) or not value.get('name'):
        return None
    return {
        'name': str(value['name']),
        'alias': _text(value.get('alias')),
        'filters': _where_filters(value.get('filter')),
        'offset': bool(value.get('offset_window') or value.get('offset_to_grain')),
    }


def semantic_metrics(
    manifest: dict[str, Any], rel_path: Callable[[dict[str, Any]], str | None]
) -> list[dict[str, Any]]:
    """The metrics of dbt's semantic layer (MetricFlow), each with the aggregation, expression,
    model and non-additive dimension of the measure a simple metric names, and every filter the
    metric and its measure input apply. A measure no metric names is not a metric, so it is not
    listed. Only read, never run: the ontology's metrics show them with what they read."""
    return _layer_metrics(semantic_layer(manifest, rel_path))


def _layer_metrics(layer: dict[str, Any]) -> list[dict[str, Any]]:
    measures: dict[str, dict[str, Any]] = {}
    for model in layer['models']:
        for measure in model['measures']:
            measures[measure['name']] = {
                'agg': measure['agg'],
                'expr': measure['expr'],
                'model': model['model'],
                'non_additive': measure['non_additive'],
            }
    found: list[dict[str, Any]] = []
    for metric in layer['metrics']:
        measure = metric['measure']
        base = measures.get(measure['name']) if measure is not None else None
        entry = {
            'name': metric['name'],
            'label': metric['label'],
            'description': metric['description'],
            'type': metric['type'],
            **(base or {'expr': metric['expr']}),
            'filters': metric['filters'] + (measure['filters'] if measure is not None else []),
            'path': metric['path'],
        }
        found.append({k: v for k, v in entry.items() if v not in (None, '', [])})
    return found


def _where_filters(value: Any) -> list[str]:
    """The SQL templates of a semantic-layer filter, as dbt writes them."""
    wheres = value.get('where_filters') if isinstance(value, dict) else None
    return [
        str(w['where_sql_template'])
        for w in wheres or []
        if isinstance(w, dict) and w.get('where_sql_template')
    ]


# dbt node selection, as used by `dbt run --select` in orchestration code


def select_nodes(graph: Graph, selectors: list[str], excludes: list[str]) -> list[Node]:
    """Resolve a subset of dbt's selection syntax to graph nodes.

    Supports names, fqn and path prefixes, ``tag:``, ``path:``, ``fqn:``, ``resource_type:``,
    ``package:``, ``config.materialized:``, wildcards, ``+`` graph operators and ``,``
    intersections. Unknown methods select nothing and are reported by the caller.
    """
    selectable = graph.indexed('dbt_selection', _Selectable, basis='relations')
    if not selectors:
        chosen = set(selectable.ids)
    else:
        chosen = set()
        for selector in selectors:
            chosen |= _select_one(selector, selectable, graph)
    for exclude in excludes:
        chosen -= _select_one(exclude, selectable, graph)
    return [n for n in selectable.nodes if n.id in chosen]


class _Selectable:
    """The dbt nodes a selector chooses from, in graph order, indexed by what a selector without
    wildcards names: a tag, a name or the start of an fqn, a part of a path, a resource type, a
    package or a materialisation. A selector is matched with :func:`_matches` against the nodes
    the index gives it, or every node when it has wildcards. A build gives a node a path in place
    where it had none (a SQL file that writes it), so a path selector is matched against the
    nodes that had none too; it changes no other attribute a selector reads in place, and a
    change through ``Graph.add_node`` makes the index again."""

    def __init__(self, graph: Graph) -> None:
        self.nodes = [
            n for n in graph.nodes.values() if 'dbt' in n.origins and n.kind in ('model', 'seed', 'snapshot')
        ]
        self.ids = {n.id for n in self.nodes}
        # fnmatch compares names as the file system does (os.path.normcase), so the keys do too.
        self.index: dict[tuple[str, Any], dict[str, Node]] = {}
        self.pathless: dict[str, Node] = {}
        for node in self.nodes:
            fqn = [None if part is None else os.path.normcase(part) for part in _parts(node.attrs.get('fqn'))]
            if not node.path:
                self.pathless[node.id] = node
            path = (node.path or '').replace(os.sep, '/')
            keys: set[tuple[str, Any]] = {
                ('name', os.path.normcase(str(node.attrs.get('dbt_name') or node.name))),
                ('resource_type', node.kind),
                *(('tag', os.path.normcase(tag)) for tag in _texts(node.attrs.get('tags'))),
                *(('part', os.path.normcase(part)) for part in path.split('/')),
            }
            # A manifest's value that is not text matches no selector's, so it has no key.
            for method, attribute in (('package', 'package'), ('config.materialized', 'materialized')):
                if isinstance(node.attrs.get(attribute), str):
                    keys.add((method, node.attrs[attribute]))
            for start in (0, 1):
                for end in range(start + 1, len(fqn) + 1):
                    if None in fqn[start:end]:
                        break
                    keys.add(('fqn', tuple(fqn[start:end])))
            for key in keys:
                self.index.setdefault(key, {})[node.id] = node
        self.parts = sorted(str(key[1]) for key in self.index if key[0] == 'part')

    def matching(self, method: str, value: str) -> set[str]:
        """The ids of the nodes that ``method:value`` matches."""
        return {n.id for n in self._candidates(method, value) if _matches(method, value, n)}

    def _candidates(self, method: str, value: str) -> Iterable[Node]:
        """Every node ``method:value`` can match, and perhaps others."""
        if method in ('resource_type', 'package', 'config.materialized'):
            return self.index.get((method, value), {}).values()
        if any(character in value for character in '*?['):
            return self.nodes
        if method == 'default':
            method = 'path' if '/' in value or value.endswith(('.sql', '.py', '.csv')) else 'fqn'
        if method == 'tag':
            return self.index.get(('tag', os.path.normcase(value)), {}).values()
        if method == 'fqn':
            parts = tuple(os.path.normcase(part) for part in value.split('.'))
            return {
                **self.index.get(('name', os.path.normcase(value)), {}),
                **self.index.get(('fqn', parts), {}),
            }.values()
        if method == 'path':
            # A path matches where a part of it, and what follows, starts with the value: that
            # part is the value's first, or starts with it when the value is one part.
            first, *rest = os.path.normcase(value.rstrip('/')).split(os.path.normcase('/'))
            if rest:
                return {**self.index.get(('part', first), {}), **self.pathless}.values()
            return {
                **{
                    node.id: node
                    for part in self.parts
                    if part.startswith(first)
                    for node in self.index[('part', part)].values()
                },
                **self.pathless,
            }.values()
        return []


def _select_one(selector: str, selectable: _Selectable, graph: Graph) -> set[str]:
    parts = selector.split(',')
    result: set[str] | None = None
    for part in parts:
        found = _select_atom(part, selectable, graph)
        result = found if result is None else result & found
    return result or set()


_GRAPH_OP = re.compile(r'^(@)?(\d*\+)?(.*?)(\+\d*)?$')


def _select_atom(atom: str, selectable: _Selectable, graph: Graph) -> set[str]:
    match = _GRAPH_OP.match(atom.strip())
    if not match:
        return set()
    at, up, body, down = match.groups()
    method, _, value = body.rpartition(':')
    method = method or 'default'
    seeds = selectable.matching(method, value)
    result = set(seeds)
    if up or at:
        depth = int(up[:-1]) if up and up[:-1] else None
        result |= _relatives(graph, seeds, depth, upstream=True)
    if down or at:
        depth = int(down[1:]) if down and down[1:] else None
        downstream = _relatives(graph, seeds, depth, upstream=False)
        result |= downstream
        if at:
            result |= _relatives(graph, downstream, None, upstream=True)
    return result & selectable.ids


def downstream_of(graph: Graph, start: set[str]) -> set[str]:
    """Every node downstream of ``start`` through feeds edges (dbt's ``+`` operator)."""
    return _relatives(graph, start, None, upstream=False)


def _relatives(graph: Graph, start: set[str], depth: int | None, *, upstream: bool) -> set[str]:
    found: set[str] = set()
    frontier = set(start)
    level = 0
    while frontier and (depth is None or level < depth):
        level += 1
        following: set[str] = set()
        for node_id in frontier:
            edges = graph.in_edges(node_id, 'feeds') if upstream else graph.out_edges(node_id, 'feeds')
            for edge in edges:
                other = edge.source if upstream else edge.target
                if other not in found and other not in start:
                    following.add(other)
        found |= following
        frontier = following
    return found


def _texts(value: Any) -> list[str]:
    """The names a node's attribute holds (its tags), leaving out what is not text: a manifest
    can hold ``null`` or a number there."""
    return [part for part in _parts(value) if part is not None]


def _parts(value: Any) -> list[str | None]:
    """The parts of a node's attribute in order (its fqn), each None that is not text, which
    a selector's part never matches."""
    if not value:
        return []
    try:
        return [part if isinstance(part, str) else None for part in value]
    except TypeError:
        return []


def _matches(method: str, value: str, node: Node) -> bool:
    fqn = _parts(node.attrs.get('fqn'))
    name = str(node.attrs.get('dbt_name') or node.name)
    if method == 'default':
        if '/' in value or value.endswith(('.sql', '.py', '.csv')):
            method = 'path'
        else:
            return _fqn_match(value, fqn, name)
    if method == 'fqn':
        return _fqn_match(value, fqn, name)
    if method == 'tag':
        return any(fnmatch(tag, value) for tag in _texts(node.attrs.get('tags')))
    if method == 'path':
        path = (node.path or '').replace(os.sep, '/')
        value = value.rstrip('/')
        return any(
            fnmatch(path[i:], value) or path[i:].startswith(value + '/') or fnmatch(path[i:], value + '*')
            for i in [0, *[k + 1 for k, ch in enumerate(path) if ch == '/']]
        )
    if method == 'resource_type':
        return node.kind == value
    if method == 'package':
        return node.attrs.get('package') == value
    if method == 'config.materialized':
        return node.attrs.get('materialized') == value
    return False


def _fqn_match(value: str, fqn: list[str | None], name: str) -> bool:
    if fnmatch(name, value):
        return True
    parts = value.split('.')
    for start in (0, 1):
        window = fqn[start : start + len(parts)]
        if len(window) == len(parts) and all(
            f is not None and fnmatch(f, p) for f, p in zip(window, parts, strict=True)
        ):
            return True
    return False

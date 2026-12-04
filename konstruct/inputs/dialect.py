"""The SQL dialect a build reads SQL in, where it came from, the adapter type a dbt project's
profile names, and the dialect each model's SQL was read in.

A build reads its SQL in the dialect ``--dialect`` or ``konstruct.toml`` names, else the adapter of
a dbt manifest, else that of a warehouse it connects to, else the type of a dbt profile's target,
else the dbt adapter the repository's own files name (:func:`infer`: its Python requirements and
CI workflows, and its example profiles where they choose), else sqlglot's default, which reads
standard SQL. A wrong dialect reads strings as columns, or columns as strings, so the SQL itself is
never taken to name one. Each dbt project's SQL is read in its own, which a model records where it
is not the build's (:func:`dialect_of`, which only some analyses read). The models dbt has not
compiled are rendered for the adapter the profile names, else for that of the dialect given, else
for the one the repository names (:func:`adapter_for`)."""

from __future__ import annotations

import functools
import os
import re
import stat
import unicodedata
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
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
    of several dialects the repository's files name where none is chosen (:class:`Inference`)."""

    dialect: str | None
    source: str
    evidence: tuple[str, ...] = field(default_factory=tuple)


def described(meta: Mapping[str, Any], shown: Callable[[str], str] | None = None) -> str:
    """The dialect a graph was built in and why (:func:`describe`), from its ``meta``. The
    evidence, the names of the repository's files, is its text: each is ``shown`` as the output
    shows untrusted text (REPORT.md escapes Markdown), else with each control or formatting
    character as a space, so none moves the cursor or colours a terminal."""
    evidence = meta.get('dialect_evidence')
    return describe(
        meta.get('dialect'),
        meta.get('dialect_source'),
        [(shown or _plain)(e) for e in evidence if isinstance(e, str)] if isinstance(evidence, list) else (),
    )


def _plain(text: str) -> str:
    return ''.join(' ' if unicodedata.category(c) in ('Cc', 'Cf', 'Zl', 'Zp') else c for c in text)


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


_NO_ADAPTER = frozenset(
    {'dax', 'drill', 'druid', 'dune', 'postgresql', 'prql', 'solr', 'spark2', 'tableau', 'tsql'}
)
"""The names Konstruct or sqlglot reads a dialect by that are no dbt adapter's: other tools'
languages (``dbt-prql`` is a plugin of dbt's, not an adapter), and other names of an adapter's
dialect."""


@functools.cache
def adapters() -> frozenset[str]:
    """The dbt adapters a repository's files are taken to name (:func:`infer`): every adapter type
    Konstruct reads the dialect of (:func:`konstruct.core.sql.dialect_for`), those it maps and those
    named as sqlglot's dialects are, but the :data:`_NO_ADAPTER`. A package named ``dbt-<name>`` is
    one only for these names, as dbt's own and its plugins' packages (``dbt-core``, ``dbt-utils``,
    ``dbt-osmosis``) are named the same way."""
    from sqlglot.dialects.dialect import Dialect

    from konstruct.core.sql import DIALECTS, dialect_for

    return frozenset(n for n in {*DIALECTS, *Dialect.classes} - _NO_ADAPTER if n and dialect_for(n))


_EARLIER = {'spark2': 'spark'}
"""sqlglot's dialects of an earlier version of an adapter's SQL."""


def adapter_of(dialect: str | None) -> str | None:
    """The dbt adapter type a model is rendered for when it is read in the sqlglot ``dialect``:
    the adapter of that name, else the first adapter Konstruct reads in that dialect
    (``sqlserver`` for ``tsql``), else the adapter whose SQL it is an earlier version of
    (``spark`` for ``spark2``)."""
    from konstruct.core.sql import DIALECTS

    if not dialect:
        return None
    name = dialect.lower()
    if name in adapters():
        return name
    return next((a for a, d in DIALECTS.items() if d == name and a in adapters()), _EARLIER.get(name, name))


_INSTALLS_WITH = {
    'databricks': ('spark',),
    'materialize': ('postgres',),
    'redshift': ('postgres',),
    'risingwave': ('postgres',),
    'sqlserver': ('fabric',),
    'synapse': ('fabric', 'sqlserver'),
}
"""The adapters each adapter's package depends on, which a lock file (``pip freeze``,
``pip-compile``) lists with it: they name no adapter of their own beside it."""

REQUIREMENTS = (
    'requirements*.txt',
    'requirements*.in',
    'pyproject.toml',
    'setup.cfg',
    'Pipfile',
    'environment.yml',
    'environment.yaml',
)
"""The files of a repository that name the packages it is installed with (:func:`infer`)."""
PROFILES = ('*profiles*.yml', '*profiles*.yaml')
"""The profiles files :func:`infer` reads the targets' types of."""
EVIDENCE = (*REQUIREMENTS, *PROFILES)
"""The files of a repository :func:`infer` reads, wherever they are in it, with the CI workflows
in ``.github/workflows``."""

EVIDENCE_FILES = 200
"""The most files :func:`infer` reads, the nearest the repository's top first."""
EVIDENCE_SIZE = 1 << 20
"""The largest file :func:`infer` reads, in bytes."""
_ABOVE = 4
"""How many folders above the project :func:`infer` looks for the top of its git repository."""

ROLES = ('main', 'dev', 'profiles')
"""What a file that names an adapter is to the repository (:class:`Inference`), in the order they
choose its adapter: ``main``, a requirement the project is installed with; ``dev``, one it is
developed, tested or checked with; ``profiles``, the type of a profiles file's target."""

_DEVELOPMENT = re.compile(r'requirements[-_.]?(?:dev|test|ci|local)', re.IGNORECASE)
"""The names of the requirements files a project is developed and tested with
(``requirements-dev.txt``, ``requirements_test.in``, ``requirements-ci-lock.txt``)."""


@dataclass(frozen=True)
class Inference:
    """What a repository's own files say of the dbt adapter its projects run on (:func:`infer`).

    Each file that names an adapter has one of the :data:`ROLES`. The main requirements, those the
    project is installed with (``requirements.txt``, ``requirements.in``, ``[project]``
    ``dependencies`` of ``pyproject.toml``, Poetry's main dependencies, ``install_requires`` of
    ``setup.cfg``, a ``Pipfile``'s ``[packages]``, ``environment.yml``), name its adapter: where
    they name adapters of one dialect, that dialect is chosen. Where they name none, the
    development requirements (``requirements-{dev,test,ci,local}*``, optional dependencies,
    dependency groups and the development groups of Poetry and uv, ``extras_require``,
    ``[dev-packages]``, the packages a workflow installs) choose, where they name one dialect; and
    where no requirement names an adapter, the targets of the profiles files
    (``sample_profiles.yml``, ``ci/profiles.yml``, usually a CI test's) choose, where they name one.
    The first of these that names any adapter decides: where its adapters are of several dialects,
    none is chosen, and a profile never breaks the tie. An adapter another named adapter's package
    depends on (``spark`` beside ``databricks``) names none of its own."""

    named: tuple[tuple[str, str, str], ...] = ()
    """Each adapter a file names: the adapter, the file from the repository's top and its role (one
    of :data:`ROLES`), in the order the files were read, nearest the top first."""
    read: tuple[Path, ...] = ()
    """The files read, for the build to watch."""

    def records(self) -> list[dict[str, Any]]:
        """:attr:`named` as graph.json holds it (``meta.dialect_inferred``, :func:`inferred_of`):
        each as ``{"adapter", "file", "role"}``."""
        return [{'adapter': name, 'file': file, 'role': role} for name, file, role in self.named]

    def chosen(self) -> frozenset[str]:
        """The adapters the dialect is chosen among: those of the first role that names any (see
        the class)."""
        for role in ROLES:
            found = {name for name, _, named_as in self.named if named_as == role}
            found -= {other for name in found for other in _INSTALLS_WITH.get(name, ())}
            if found:
                return frozenset(found)
        return frozenset()

    @property
    def adapter(self) -> str | None:
        """The adapter the models of a project without a profile are rendered for: where the
        adapters chosen among share one dialect, the one, or the first by name of those of that
        dialect; None where they name none, or several dialects."""
        found = self.chosen()
        return min(found) if len(_dialects(found)) == 1 else None

    def choice(self) -> Choice | None:
        """The dialect of :attr:`adapter`, from ``repository`` with the files that name an adapter
        of it; where the files name adapters of several dialects and none is chosen, sqlglot's
        default with their names; None where they name none."""
        from konstruct.core.sql import dialect_for

        found = self.chosen()
        adapter = self.adapter
        if adapter is not None:
            files = dict.fromkeys(file for name, file, _ in self.named if name in found)
            return Choice(dialect_for(adapter), 'repository', tuple(files))
        if found:
            return Choice(None, 'default', tuple(sorted(found)))
        return None


def _dialects(names: Iterable[str]) -> set[str | None]:
    from konstruct.core.sql import dialect_for

    return {dialect_for(name) for name in names}


def infer(root: Path) -> Inference:
    """The dbt adapters the repository at ``root`` names in its own files, read as data and never
    run (:class:`Inference` chooses among them): a ``dbt-<adapter>`` requirement of its Python
    project, as its tools read one (a line of ``requirements*.txt`` or ``requirements*.in``; the
    dependencies, optional dependencies and dependency groups of ``pyproject.toml``, with Poetry's
    and uv's; ``install_requires`` and ``extras_require`` of ``setup.cfg``; ``[packages]`` and
    ``[dev-packages]`` of a ``Pipfile``; the ``dependencies`` of a conda ``environment.yml`` and
    their ``pip`` list), a package a CI workflow's ``run`` step installs (``.github/workflows``),
    without comments, and the ``type`` of each target of a profiles file anywhere in it
    (``profiles.yml``, ``sample_profiles.yml``, ``ci/profiles.yml``). Only the :func:`adapters`
    are taken, and a dbt project's own ``profiles.yml``, beside its ``dbt_project.yml``, is not
    read: it names that project's adapter alone; nor are the files of a ``docs`` folder, which name
    what its documentation is built with.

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
        # The requirements of a documentation folder are those its pages are built with.
        and not _DOCUMENTATION.intersection(p.relative_to(root).parts[:-1])
    ]
    workflows = set()
    for folder in folders:
        listed = folder / '.github' / 'workflows'
        if _folder(folder / '.github') and _folder(listed):
            workflows.add(listed)
            found += _listed_files(listed, ('*.yml', '*.yaml'))
        if folder != root:
            beside = (folder / 'dbt_project.yml').exists()
            found += [p for p in _listed_files(folder, EVIDENCE) if not (beside and p.name == 'profiles.yml')]
    found = sorted(set(found), key=lambda p: (len(p.relative_to(top).parts), p.relative_to(top).as_posix()))
    named: list[tuple[str, str, str]] = []
    read: list[Path] = []
    for path in found[:EVIDENCE_FILES]:
        text = _text(path, top)
        if text is None:
            continue
        read.append(path)
        shown = path.relative_to(top).as_posix()
        if any(fnmatchcase(path.name, pattern) for pattern in PROFILES):
            named += [(adapter, shown, 'profiles') for adapter in sorted(_profile_adapters(text))]
            continue
        main: list[str]
        if path.parent in workflows:
            main, dev = [], _workflow(text)
        elif path.name in _REQUIREMENTS:
            main, dev = _REQUIREMENTS[path.name](text)
        else:
            specs = _requirements(text)
            main, dev = ([], specs) if _DEVELOPMENT.match(path.name) else (specs, [])
        for role, specs in (('main', main), ('dev', dev)):
            adapters = {name for spec in specs if (name := _requirement(spec)) is not None}
            named += [(adapter, shown, role) for adapter in sorted(adapters)]
    return Inference(tuple(named), tuple(read))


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


_DOCUMENTATION = frozenset({'doc', 'docs'})

# The name a requirement starts with (PEP 508), after a conda channel (conda-forge::).
_NAME = re.compile(r'(?:[\w.-]+::)?([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)')
# A comment: from a # at the start of a line or after a space, as pip and the shell read one.
_COMMENT = re.compile(r'(?:^|\s)#.*')
_INSTALLER = re.compile(r'pip[\d.]*|pipx|uv|poetry|pipenv|conda|mamba|micromamba')


def _requirement(spec: str) -> str | None:
    """The adapter a requirement (``dbt-bigquery[ci]>=1.8``, ``conda-forge::dbt-postgres``) or a
    package name names: one of :func:`adapters`, ``athena`` for ``dbt-athena-community``."""
    found = _NAME.match(spec.strip())
    if found is None:
        return None
    name = re.sub(r'[-_.]+', '-', found.group(1)).lower()
    if not name.startswith('dbt-'):
        return None
    name = name.removeprefix('dbt-').removesuffix('-community')
    return name if name in adapters() else None


def _requirements(text: str) -> list[str]:
    """The requirements of a requirements file, without its comments and options (``-r``, ``-e``)."""
    lines = (_COMMENT.sub('', line).strip() for line in text.splitlines())
    return [line for line in lines if line and not line.startswith('-')]


def _toml(text: str) -> dict[str, Any]:
    """The TOML ``text``, or nothing where it is not TOML Python reads: an integer of more digits
    than ``int`` converts (``ValueError``), arrays or tables nested deeper than the stack
    (``RecursionError``)."""
    import tomllib

    try:
        return tomllib.loads(text)
    except (tomllib.TOMLDecodeError, ValueError, RecursionError):
        return {}


def _table(found: Any, key: str) -> dict[str, Any]:
    value = found.get(key) if isinstance(found, dict) else None
    return value if isinstance(value, dict) else {}


def _strings(found: Any) -> list[str]:
    return [s for s in found if isinstance(s, str)] if isinstance(found, list) else []


def _pyproject(text: str) -> tuple[list[str], list[str]]:
    """The main and development dependencies of ``pyproject.toml``: ``[project]``
    ``dependencies`` and Poetry's ``dependencies``; ``optional-dependencies``,
    ``[dependency-groups]``, uv's ``dev-dependencies`` and Poetry's ``dev-dependencies`` and
    groups."""
    found = _toml(text)
    project = _table(found, 'project')
    tool = _table(found, 'tool')
    poetry = _table(tool, 'poetry')
    groups = [
        *_table(project, 'optional-dependencies').values(),
        *_table(found, 'dependency-groups').values(),
    ]
    main = [*_strings(project.get('dependencies')), *_table(poetry, 'dependencies')]
    dev = [
        *(spec for group in groups for spec in _strings(group)),
        *_strings(_table(tool, 'uv').get('dev-dependencies')),
        *_table(poetry, 'dev-dependencies'),
        *(name for group in _table(poetry, 'group').values() for name in _table(group, 'dependencies')),
    ]
    return main, dev


def _pipfile(text: str) -> tuple[list[str], list[str]]:
    """The packages of a ``Pipfile``: ``[packages]``, and ``[dev-packages]``."""
    found = _toml(text)
    return [*_table(found, 'packages')], [*_table(found, 'dev-packages')]


def _setup_cfg(text: str) -> tuple[list[str], list[str]]:
    """The requirements of ``setup.cfg``: ``install_requires``, and ``extras_require``."""
    import configparser

    parser = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        parser.read_string(text)
    except configparser.Error:
        return [], []
    extras = parser.items('options.extras_require') if parser.has_section('options.extras_require') else []
    return (
        _requirements(parser.get('options', 'install_requires', fallback='')),
        [spec for _, value in extras for spec in _requirements(value)],
    )


def _environment(text: str) -> tuple[list[str], list[str]]:
    """The packages of a conda ``environment.yml``: its ``dependencies`` and their ``pip`` list,
    all main."""
    found = _yaml(text)
    listed = found.get('dependencies') if isinstance(found, dict) else None
    specs: list[str] = []
    for item in listed if isinstance(listed, list) else ():
        specs += (
            [item] if isinstance(item, str) else _strings(item.get('pip') if isinstance(item, dict) else None)
        )
    return specs, []


def _workflow(text: str) -> list[str]:
    """The packages a CI workflow's steps install (``pip install``, ``uv pip install``, ``uv add``,
    ``poetry add``), from each ``run`` script without its comments."""
    import shlex

    specs: list[str] = []
    for script in _runs(_yaml(text)):
        for line in script.replace('\\\n', ' ').splitlines():
            for command in re.split(r'&&|\|\||[;|]', _COMMENT.sub('', line)):
                try:
                    words = shlex.split(command)
                except ValueError:
                    words = command.split()
                verb = next(
                    (
                        i
                        for i, word in enumerate(words)
                        if word in ('install', 'add') and _installs(words[:i])
                    ),
                    None,
                )
                if verb is not None:
                    specs += [word for word in words[verb + 1 :] if not word.startswith('-')]
    return specs


def _installs(words: Sequence[str]) -> bool:
    return any(_INSTALLER.fullmatch(word.rpartition('/')[2]) for word in words)


def _runs(found: Any) -> Iterator[str]:
    """Each ``run`` script of a workflow, wherever it is."""
    if isinstance(found, dict):
        for key, value in found.items():
            if key == 'run' and isinstance(value, str):
                yield value
            else:
                yield from _runs(value)
    elif isinstance(found, list):
        for value in found:
            yield from _runs(value)


_REQUIREMENTS: dict[str, Callable[[str], tuple[list[str], list[str]]]] = {
    'pyproject.toml': _pyproject,
    'Pipfile': _pipfile,
    'setup.cfg': _setup_cfg,
    'environment.yml': _environment,
    'environment.yaml': _environment,
}
"""How each file :data:`REQUIREMENTS` names is read, for its main and its development
requirements, a ``requirements*`` file aside."""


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
            if kind in adapters():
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


def option_dialect(meta: Mapping[str, Any]) -> str | None:
    """The dialect a graph's build was given with ``--dialect``, which a build of the project's
    files at another commit (the worlds ``konstruct timeline`` compares, the base the gate builds)
    is given as the build was; a commit's konstruct.toml names its own."""
    dialect = meta.get('dialect')
    return dialect if isinstance(dialect, str) and meta.get('dialect_source') == 'option' else None


def inferred_of(meta: Mapping[str, Any]) -> Inference:
    """What the repository's files named of its adapter when a graph was built
    (``meta.dialect_inferred``, :meth:`Inference.records`), for a reading of the project at
    another commit, or of each side of a change, which renders and reads each project without a
    profile as the build did, though the files it reads may not hold those above the project;
    nothing where the build read none of them, or the graph is from before builds recorded it."""
    found = meta.get('dialect_inferred')
    return Inference(
        tuple(
            (r['adapter'], r['file'], r['role'])
            for r in (found if isinstance(found, list) else ())
            if isinstance(r, dict)
            and r.get('adapter') in adapters()
            and isinstance(r.get('file'), str)
            and r.get('role') in ROLES
        )
    )


class Rendering:
    """The adapter a reading of a project's files, at a commit or in the working tree, renders the
    models dbt has not compiled for, as the build of the graph whose ``meta`` it is did
    (:func:`adapter_for`): with the dialect the build was given, and for a project without a
    profile the adapter the build took from the repository's files (:func:`inferred_of`), on both
    sides of a change alike."""

    def __init__(self, meta: Mapping[str, Any]) -> None:
        self.given = given_dialect(meta)
        self.found = inferred_of(meta)

    def inferred(self) -> Inference:
        return self.found

    def adapter(self, project: DbtProject, target: str | None) -> str | None:
        return adapter_for(project, target, self.given, self.inferred)

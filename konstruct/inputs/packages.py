"""A dbt project's packages, fetched by Konstruct for a project built without them.

dbt installs the packages a project names (in ``packages.yml`` or ``dependencies.yml``, at the
versions ``package-lock.yml`` pins) into ``dbt_packages/`` with ``dbt deps``. Where that has not
run, as in a fresh clone, a model that calls a package's macro cannot be rendered. Konstruct runs
no dbt: it resolves each package to a git repository and a commit (a package of the dbt Hub by the
Hub's index of where each version is, a git package as written), fetches the package's macros and
its own package files alone, by a shallow, blobless, sparse git fetch over HTTPS, and gives the
macros to the sandboxed renderer under the package's name, as dbt would. Each fetch is kept in the
user's cache by repository and commit, so the next build reads it from there. Nothing in a package
is run outside the sandbox, and a package that cannot be fetched is named in a warning.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import shutil
import tempfile
import time
import urllib.error
import urllib.request
from collections import deque
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlsplit

HUB = 'https://hub.getdbt.com/api/v1'
"""The dbt Hub's index: ``HUB/<namespace>/<name>.json`` lists a package's versions and where
each is on GitHub."""

MAX_SIZE = 100
"""The most one package's fetch may take on disk, in megabytes."""

MAX_TOTAL = 500
"""The most the packages one build fetches may take on disk together, in megabytes, for all its
dbt projects. What the cache already holds costs nothing."""

CACHE_SIZE = 2000
"""The most the cache of packages keeps, in megabytes: past it, the entries used least recently
are removed before and after a build's fetches, except those used within the last hour."""

KEEP_DAYS = 30
"""A package no build has used for this many days is removed from the cache."""

HOSTS = ('github.com', 'gitlab.com', 'bitbucket.org')
"""The hosts a git package is fetched from; a trusted project's ``[dbt] package_hosts`` adds
others."""

TIMEOUT = 300
"""The most time fetching a build's packages may take, for all its dbt projects, in seconds."""

KNOWN: dict[str, tuple[str, str]] = {
    'dbt-labs/dbt_utils': ('dbt-labs', 'dbt-utils'),
    'dbt-labs/codegen': ('dbt-labs', 'dbt-codegen'),
    'dbt-labs/audit_helper': ('dbt-labs', 'dbt-audit-helper'),
    'dbt-labs/spark_utils': ('dbt-labs', 'spark-utils'),
    'fivetran/fivetran_utils': ('fivetran', 'dbt_fivetran_utils'),
    'calogica/dbt_expectations': ('calogica', 'dbt-expectations'),
    'calogica/dbt_date': ('calogica', 'dbt-date'),
    'metaplane/dbt_expectations': ('metaplane', 'dbt-expectations'),
    'godatadriven/dbt_date': ('godatadriven', 'dbt-date'),
}
"""Where the most used packages of the dbt Hub are on GitHub, for when the Hub cannot be reached:
their versions are then the repository's tags."""

_FILES = ('dbt_project.yml', 'packages.yml', 'dependencies.yml')
"""A package's own files, read for its name, its macros' folders and the packages it needs."""
_MAX_INDEX = 20_000_000
"""The most of one package's entry in the Hub's index that is read, in bytes."""
_HUB_NAME = re.compile(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+')
_HUB_SOURCE = re.compile(r'https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/tree/([^/]+)/?')
_HOST = re.compile(r'(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,}')
_FOLDER = re.compile(r'\w[\w.-]*')
"""A part of the path of a folder of macros: letters, digits, ``_``, ``.`` and ``-``, not first."""
_COMMIT = re.compile(r'[0-9a-f]{40}')
_REF = re.compile(r'[A-Za-z0-9_.][A-Za-z0-9_./+-]{0,254}')
# A number of a version has at most 18 digits, so that no version takes long to read.
_VERSION = re.compile(r'v?(\d{1,18})(?:\.(\d{1,18}))?(?:\.(\d{1,18}))?(?:[-+.]?([0-9A-Za-z][0-9A-Za-z.-]*))?')
_CONSTRAINT = re.compile(r'\s*(>=|<=|==|=|>|<)?\s*(\S+)\s*')
_IN_USE = 3600
"""An entry of the cache used within this many seconds is not removed to bring the cache within
its size, as a review may still be reading it."""
_URL = re.compile(r"'[^']*://[^']*'|[A-Za-z][A-Za-z0-9+.-]{0,31}://\S*")
"""A URL in a message: in quotes, as git quotes one, whatever spaces it holds, else to the next
space. The scheme is bounded so that text without one is read in linear time."""
_SHOWN = 300
"""The most characters of a value from a packages file or from git that a message quotes."""


@dataclass(frozen=True)
class Package:
    """A package whose macros the renderer reads."""

    name: str
    """The package's name, as its dbt_project.yml gives it: the namespace of its macros."""
    root: Path
    """The directory its files are read in, and confined to."""
    macros: tuple[Path, ...]
    """The folders of its macros."""
    source: str
    """Where it came from, as messages name it: ``dbt-labs/dbt_utils 1.1.1``, a git URL and its
    revision, or a local path."""

    def spec(self) -> tuple[str, Path, list[Path]]:
        """The package as the renderer takes it."""
        return (self.name, self.root, list(self.macros))


@dataclass
class Fetched:
    """A project's packages, and why any it names could not be fetched."""

    packages: list[Package] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class _Want:
    """A package as a packages file names it."""

    kind: str
    """``hub``, ``git`` or ``local``."""
    target: str
    """The Hub's name for it, its git URL or its directory."""
    versions: tuple[str, ...] = ()
    revision: str | None = None
    subdirectory: str | None = None

    @property
    def key(self) -> tuple[str, ...]:
        """What the package is chosen by: a package of the Hub by its name, whatever its version."""
        return (
            (self.kind, self.target, self.subdirectory or '')
            if self.kind == 'git'
            else (self.kind, self.target)
        )

    @property
    def label(self) -> str:
        return _plain(self.target if self.kind != 'git' else _shown(self.target))


class _Problem(Exception):
    """A package that cannot be fetched, and why."""


@dataclass
class Budget:
    """What the fetches of one build may still take, shared by each of its dbt projects: room on
    disk, in bytes, and time, to a deadline on :func:`time.monotonic`'s clock."""

    deadline: float
    left: int = field(default_factory=lambda: MAX_TOTAL * 1_000_000)

    @classmethod
    def start(cls, timeout: float = TIMEOUT) -> Budget:
        """A build's budget: :data:`MAX_TOTAL` and ``timeout`` seconds from now."""
        return cls(time.monotonic() + timeout)


def files_of(directory: Path) -> list[str]:
    """The package files in ``directory`` that name packages, in the order they are read."""
    return [name for name in ('package-lock.yml', *_FILES[1:]) if _regular(directory / name)]


def needed(project_root: Path) -> bool:
    """Whether the project names packages that are not installed: it has a packages file and no
    ``dbt_packages`` directory."""
    return bool(files_of(project_root)) and not (project_root / 'dbt_packages').exists()


@contextmanager
def fetch(
    project_root: Path,
    *,
    boundary: Path,
    timeout: float = TIMEOUT,
    hosts: Iterable[str] = (),
    budget: Budget | None = None,
) -> Iterator[Fetched]:
    """The packages the project at ``project_root`` names, fetched into the user's cache (or, in
    CI or where the cache is not the user's own, into a temporary directory removed when the
    context ends, or when :func:`held` ends where one holds it), with those it needs in turn,
    unless ``package-lock.yml`` lists them all.

    Args:
        project_root: The dbt project's directory.
        boundary: The directory a local package must be inside, the build's own.
        timeout: The most time fetching may take, in seconds, without a ``budget``.
        hosts: The hosts a git package may be fetched from besides :data:`HOSTS`, as a trusted
            configuration gives them.
        budget: The build's :class:`Budget`, which each of its projects' fetches takes from;
            by default one of this fetch's own, of ``timeout`` seconds.
    """
    wants, problems, locked = _wanted(project_root, lock=True)
    if not wants:
        yield Fetched(problems=problems)
        return
    with _store() as (store, cached):
        resolver = _Resolver(
            store,
            budget or Budget.start(timeout),
            boundary.resolve(),
            project_root.resolve(),
            tuple(hosts),
        )
        found = resolver.resolve(wants, locked)
        found.problems[:0] = problems
        if cached:
            # What this build fetched counts too, so it cannot leave the cache far past its size.
            _evict(store)
        holder = _HELD[-1] if _HELD else None
        if holder is not None:
            holder.fetched[project_root.resolve()] = found
        yield found


@dataclass
class Held:
    """What the projects' packages fetched while :func:`held` holds them are, by the project's
    resolved directory."""

    fetched: dict[Path, Fetched] = field(default_factory=dict)
    scratch: list[Path] = field(default_factory=list)


_HELD: list[Held] = []


@contextmanager
def held() -> Iterator[Held]:
    """Keep what :func:`fetch` fetches in the block until the block ends, rather than until each
    fetch's own context does, and record it: for a review, which builds the project and then
    renders its changed models with the same packages."""
    holder = Held()
    _HELD.append(holder)
    try:
        yield holder
    finally:
        _HELD.remove(holder)
        for scratch in holder.scratch:
            shutil.rmtree(scratch, ignore_errors=True)


@contextmanager
def _store() -> Iterator[tuple[Path, bool]]:
    """Where packages are fetched to, and whether it is the user's cache."""
    from konstruct.engine.snapshot import private_directory, user_cache

    cache = user_cache('packages')
    if cache is not None and private_directory(cache):
        _evict(cache)
        yield cache, True
        return
    scratch = Path(tempfile.mkdtemp(prefix='konstruct-packages-'))
    if _HELD:
        _HELD[-1].scratch.append(scratch)
        yield scratch, False
        return
    try:
        yield scratch, False
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def _size(directory: Path) -> int:
    from konstruct.interfaces import github

    return github._size(directory)


def _evict(store: Path) -> None:
    """Remove from the cache what no build has used for :data:`KEEP_DAYS` days (and what a fetch
    stopped part way left behind a day ago), then the entries used least recently until the
    cache is within :data:`CACHE_SIZE`, but none used within the last hour, which a build or a
    review may still be reading. A build marks each entry it reads as used."""
    now = time.time()
    entries: list[tuple[float, int, Path]] = []
    try:
        children = list(store.iterdir())
    except OSError:
        return
    for child in children:
        try:
            used = child.lstat().st_mtime
        except OSError:
            continue
        left = child.name.startswith(('.fetch-', '.tags-'))
        if not left and not re.fullmatch(r'[0-9a-f]{32}', child.name):
            continue
        if now - used > (86400 if left else KEEP_DAYS * 86400):
            _remove(child)
        elif not left:
            entries.append((used, _size(child), child))
    total = sum(size for _, size, _ in entries)
    for used, size, entry in sorted(entries):
        if total <= CACHE_SIZE * 1_000_000 or now - used < _IN_USE:
            break
        _remove(entry)
        total -= size


def _remove(path: Path) -> None:
    if path.is_symlink() or not path.is_dir():
        path.unlink(missing_ok=True)
    else:
        shutil.rmtree(path, ignore_errors=True)


def _regular(path: Path) -> bool:
    return path.is_file() and not path.is_symlink()


def _wanted(directory: Path, *, lock: bool) -> tuple[list[_Want], list[str], bool]:
    """The packages ``directory``'s first packages file names, what of it cannot be read, and
    whether that file is a lock file, which names every package at its exact version."""
    import yaml

    from konstruct.core import yamlio

    for name in files_of(directory):
        if name == 'package-lock.yml' and not lock:
            continue
        try:
            data = yamlio.read(directory / name)
        except (OSError, yaml.YAMLError) as error:
            return [], [f'{name} could not be read: {_unreadable(error)}'], False
        entries = data.get('packages') if isinstance(data, dict) else None
        if not isinstance(entries, list):
            continue
        wants: list[_Want] = []
        problems: list[str] = []
        for entry in entries:
            try:
                found = _want(entry, directory)
            except ValueError:
                # A path the system cannot take: this entry alone, as one of the others.
                found = 'a package could not be read from it'
            if isinstance(found, str):
                problems.append(found)
            elif found is not None:
                wants.append(found)
        return wants, problems, name == 'package-lock.yml'
    return [], [], False


def _want(entry: Any, directory: Path) -> _Want | str | None:
    """The package ``entry`` names, a message saying why it is not fetched, or None for one that
    is not a package (a mapping of nothing Konstruct knows)."""
    if not isinstance(entry, dict):
        return None
    named = next((str(entry[k]) for k in ('package', 'git', 'local') if k in entry), 'a package')
    for key in ('package', 'git', 'local', 'revision', 'subdirectory'):
        # A NUL would stop git or the build with an error, and a newline or an escape would
        # reach the terminal and REPORT.md: no name, URL, revision or folder has one.
        if key in entry and not str(entry[key]).isprintable():
            return f'{_plain(_shown(named))}: its {key} holds a control character'
    if _templated(entry):
        return f'{_plain(_shown(named))} is written as a template, which only dbt renders'
    if 'package' in entry:
        name = str(entry['package'])
        if not _HUB_NAME.fullmatch(name):
            return f'{_plain(name)} is not the name of a package of the dbt Hub'
        given = entry.get('version')
        versions = given if isinstance(given, list) else [] if given is None else [given]
        return _Want('hub', name, tuple(str(v) for v in versions))
    if 'git' in entry:
        revision = entry.get('revision')
        subdirectory = entry.get('subdirectory')
        return _Want(
            'git',
            str(entry['git']),
            revision=None if revision is None else str(revision),
            subdirectory=None if subdirectory is None else str(subdirectory),
        )
    if 'local' in entry:
        return _Want('local', str((directory / str(entry['local'])).resolve()))
    for kind in ('tarball', 'private'):
        if kind in entry:
            return f'{_plain(_shown(str(entry[kind])))} is a {kind} package, which is not fetched'
    return None


def _unreadable(error: Exception) -> str:
    """Why a file could not be read, on one line: what YAML found wrong and where, rather than
    PyYAML's lines, or the system's reason, rather than its message with the path."""
    mark = getattr(error, 'problem_mark', None)
    if isinstance(error, OSError):
        reason = str(error.strerror or error)
    else:
        reason = str(getattr(error, 'problem', None) or 'it is not valid YAML')
        if mark is not None:
            reason += f' (line {mark.line + 1}, column {mark.column + 1})'
    return _plain(reason)


def _templated(value: Any) -> bool:
    if isinstance(value, str):
        return '{{' in value or '{%' in value
    if isinstance(value, dict):
        return any(_templated(v) for v in value.values())
    if isinstance(value, list):
        return any(_templated(v) for v in value)
    return False


def _shown(url: str) -> str:
    """``url`` without a user name, a password, a query or a fragment, any of which can hold a
    credential that a message never shows, with or without a scheme (``user:token@host/a/b``)."""
    try:
        urlsplit(url)
    except ValueError:
        return 'a URL that cannot be read'
    scheme, separator, rest = url.partition('://')
    if not separator:
        scheme, rest = '', url
    authority, slash, path = rest.partition('/')
    host = re.split(r'[?#]', authority.rpartition('@')[2], maxsplit=1)[0]
    path = re.split(r'[?#]', path, maxsplit=1)[0] if slash else ''
    return f'{scheme}{separator}{host}{slash}{path}'


def _shown_url(match: re.Match[str]) -> str:
    """The URL ``match`` found, as :func:`_shown` shows it, with the punctuation that closes it
    in the message (a quote, a colon) kept."""
    url = match[0]
    if url.startswith("'"):
        return f"'{_shown(url[1:-1])}'"
    kept = url.rstrip('\'"`),.:;]>')
    return _shown(kept) + url[len(kept) :]


def _plain(text: str) -> str:
    """``text`` on one line, as a message quotes it: each URL in it as :func:`_shown` shows one,
    each control or formatting character (a newline, an escape) as a space, so that it cannot
    start a line of REPORT.md or move the cursor, and at most :data:`_SHOWN` characters of it.
    git quotes the URL it was given when it fails, so its messages are read for URLs too."""
    text = _URL.sub(_shown_url, text)
    text = ''.join(c if c.isprintable() else ' ' for c in text)
    return text if len(text) <= _SHOWN else text[:_SHOWN] + '...'


def _version(text: str) -> tuple[tuple[int, int, int], bool, str] | None:
    """A version as it sorts: its numbers, whether it is a release, and its pre-release part."""
    found = _VERSION.fullmatch(text.strip())
    if not found:
        return None
    numbers = (int(found[1]), int(found[2] or 0), int(found[3] or 0))
    return numbers, not found[4], found[4] or ''


def _matches(version: str, constraint: str) -> bool:
    found = _CONSTRAINT.fullmatch(constraint)
    have, want = _version(version), found and _version(found[2])
    if have is None or not found or want is None:
        return False
    operator = found[1] or '='
    return {
        '>=': have >= want,
        '<=': have <= want,
        '>': have > want,
        '<': have < want,
        '=': have == want,
        '==': have == want,
    }[operator]


def choose(versions: list[str], constraints: list[str]) -> str | None:
    """The newest of ``versions`` that every constraint (``>=1.0.0``, ``<2.0.0``, ``1.1.1``)
    allows, as dbt resolves a range: a pre-release only where a constraint names it exactly."""
    named = {c.strip().lstrip('=') for c in constraints}
    allowed = []
    for version in versions:
        parsed = _version(version)
        if parsed is None or (not parsed[1] and version not in named):
            continue
        if all(_matches(version, c) for c in constraints):
            allowed.append((parsed, version))
    return max(allowed)[1] if allowed else None


class _Resolver:
    """Resolves and fetches a project's packages into ``store``, within the build's budget."""

    def __init__(
        self, store: Path, budget: Budget, boundary: Path, project: Path, hosts: tuple[str, ...] = ()
    ) -> None:
        self.store = store
        self.budget = budget
        self.boundary = boundary
        self.project = project
        self.hosts = hosts
        self.indexes: dict[str, dict[str, tuple[str, str, str]]] = {}
        self.constraints: dict[str, list[str]] = {}
        self.chosen: dict[tuple[str, ...], tuple[str, Package]] = {}

    def resolve(self, wants: list[_Want], locked: bool) -> Fetched:
        found = Fetched()
        direct: set[tuple[str, ...]] = set()
        queue = deque(wants)
        while queue:
            want = queue.popleft()
            if time.monotonic() >= self.budget.deadline:
                # Each package left is named, and none is asked for.
                if want.key not in self.chosen:
                    found.problems.append(f'{want.label}: fetching the packages took too long')
                continue
            try:
                taken = self.take(want)
                if taken is None:
                    continue
                key, directory, package = taken
                if want in wants:
                    direct.add(key)
                if not locked:
                    # A fetched package's own local packages are its tests' projects, not its macros.
                    more, problems, _ = _wanted(directory, lock=False)
                    queue.extend(w for w in more if w.kind != 'local' or want.kind == 'local')
                    found.problems.extend(f'{package.name}: {p}' for p in problems)
            except _Problem as error:
                found.problems.append(f'{want.label}: {_plain(str(error))}')
            except (OSError, ValueError) as error:
                # git missing, a full disk, a cache that cannot be written, a path the system
                # cannot take: this package alone.
                missing = isinstance(error, FileNotFoundError) and error.filename == 'git'
                reason = (
                    'git could not be run'
                    if missing
                    else 'it could not be fetched: ' + _plain(str(getattr(error, 'strerror', None) or error))
                )
                found.problems.append(f'{want.label}: {reason}')
        found.packages, clashes = _distinct(self.chosen, direct)
        found.problems.extend(clashes)
        found.problems = list(dict.fromkeys(found.problems))
        return found

    def take(self, want: _Want) -> tuple[tuple[str, ...], Path, Package] | None:
        """The package ``want`` names, fetched and chosen, under its key and in its directory, or
        None where it is chosen already."""
        if want.kind == 'hub':
            key = want.key
            constraints = self.constraints.setdefault(want.target, [])
            constraints.extend(want.versions)
            index = self.versions(want.target)
            version = choose(list(index), constraints)
            if version is None:
                raise _Problem(
                    'no version of it matches ' + ', '.join(constraints)
                    if constraints
                    else 'it has no released version'
                )
            if key in self.chosen and self.chosen[key][0] == version:
                return None
            owner, repo, tag = index[version]
            directory = self.fetch(_github(owner, repo), tag, None, want.label, tag=True)
            source = f'{want.target} {version}'
        elif want.kind == 'git':
            key = want.key
            if key in self.chosen:
                return None
            version = want.revision or ''
            directory = self.fetch(
                _located(want.target, self.hosts), want.revision, want.subdirectory, want.label
            )
            source = _shown(want.target) + (f' {want.revision}' if want.revision else '')
        else:
            key = want.key
            directory = Path(want.target)
            if key in self.chosen or directory == self.project:
                return None
            if not directory.is_relative_to(self.boundary):
                raise _Problem('it is outside the repository')
            version, source = '', want.target
        package = _package(directory, _plain(source))
        self.chosen[key] = (version, package)
        return key, directory, package

    def versions(self, name: str) -> dict[str, tuple[str, str, str]]:
        """The versions of the Hub's package ``name``, each with the GitHub repository and tag it
        is at: from the Hub's index, or where the Hub cannot be reached, from the tags of the
        repository :data:`KNOWN` names."""
        if name not in self.indexes:
            index = self._hub(name)
            if index is None:
                if name not in KNOWN:
                    raise _Problem('the dbt Hub could not be reached to find where it is')
                owner, repo = KNOWN[name]
                tags = self.tags(_github(owner, repo), name)
                index = {tag.removeprefix('v'): (owner, repo, tag) for tag in tags if _version(tag)}
            self.indexes[name] = index
        return self.indexes[name]

    def _hub(self, name: str, redirected: bool = False) -> dict[str, tuple[str, str, str]] | None:
        remaining = self.budget.deadline - time.monotonic()
        if remaining <= 0:
            raise _Problem('fetching the packages took too long')
        try:
            with urllib.request.urlopen(f'{HUB}/{name}.json', timeout=min(30.0, remaining)) as response:
                data = json.loads(response.read(_MAX_INDEX + 1)[:_MAX_INDEX])
        except urllib.error.HTTPError as error:
            if error.code == 404:
                raise _Problem('the dbt Hub has no such package') from None
            return None
        except (OSError, ValueError, http.client.HTTPException):
            return None
        if not isinstance(data, dict):
            return None
        index: dict[str, tuple[str, str, str]] = {}
        versions = data.get('versions')
        for version, entry in (versions if isinstance(versions, dict) else {}).items():
            source = entry.get('_source') if isinstance(entry, dict) else None
            url = source.get('url') if isinstance(source, dict) else None
            where = _HUB_SOURCE.fullmatch(url) if isinstance(url, str) else None
            if where and _REF.fullmatch(where[3]):
                index[str(version)] = (where[1], where[2], where[3])
        moved = f'{data.get("redirectnamespace")}/{data.get("redirectname") or name.split("/")[1]}'
        if not index and data.get('redirectnamespace') and not redirected and _HUB_NAME.fullmatch(moved):
            return self._hub(moved, redirected=True)
        return index

    def git(self, directory: Path, label: str) -> Any:
        """git, bounded by the deadline and by :data:`MAX_SIZE` or what is left of
        :data:`MAX_TOTAL`, with only the protocols packages are fetched over and none of the
        user's credentials."""
        from konstruct.interfaces import github

        limit = min(MAX_SIZE * 1_000_000, max(self.budget.left, 0))
        git = github.Git(directory, limit, self.budget.deadline, f'the dbt package {label}', ('', ''))
        allowed = {'https', urlsplit(github.SITE).scheme}
        git.env = {**git.env, 'GIT_ALLOW_PROTOCOL': ':'.join(sorted(allowed))}
        return git

    def _bounded(self) -> None:
        """Refuse to fetch more once this build's fetches have taken :data:`MAX_TOTAL`."""
        if self.budget.left <= 0:
            raise _Problem(f'the packages fetched for one build reached their limit of {MAX_TOTAL} MB')

    def tags(self, url: str, label: str) -> list[str]:
        self._bounded()
        with tempfile.TemporaryDirectory(dir=self.store, prefix='.tags-') as scratch:
            try:
                listed = self._run(self.git(Path(scratch), label), 'ls-remote', '--tags', '--refs', url)
            finally:
                self.budget.left -= _size(Path(scratch))
        return [line.partition('refs/tags/')[2] for line in listed.splitlines() if 'refs/tags/' in line]

    def _run(self, git: Any, *args: str, where: Path | None = None) -> str:
        from konstruct.interfaces import github

        try:
            done = git('-c', 'credential.helper=', *args, where=where)
        except github.FetchError as error:
            raise _Problem(str(error)) from None
        if done.returncode != 0:
            raise _Problem(_said(done.stderr))
        return str(done.stdout)

    def fetch(
        self, url: str, revision: str | None, subdirectory: str | None, label: str, *, tag: bool = False
    ) -> Path:
        """The package at ``revision`` (by default the default branch; ``tag`` when it is known to
        be a tag) of the repository at ``url``, in ``subdirectory`` of it: its package files and
        the folders of its macros, in the store, fetched unless they are there already. A commit
        or a tag is found in the store by its name, as a release is not moved once published; a
        branch by the commit it is at now; what is fetched is kept by the commit it is, which the
        branch may have moved to since it was asked."""
        sub = _subdirectory(subdirectory)
        if revision is not None and not _REF.fullmatch(revision):
            raise _Problem(f'{revision} is not a branch, tag or commit')
        scratch = Path(tempfile.mkdtemp(dir=self.store, prefix='.fetch-'))
        try:
            git = self.git(scratch, label)

            def stored(name: str) -> Path:
                return self.store / hashlib.sha256(f'{url}\0{name}\0{sub}'.encode()).hexdigest()[:32]

            tagged = f'refs/tags/{revision}'
            if revision is not None and _COMMIT.fullmatch(revision):
                key = ref = revision
            elif revision is not None and (tag or stored(tagged).is_dir()):
                key = ref = tagged
            else:
                commit, ref = self._commit(git, url, revision)
                key = ref if ref.startswith('refs/tags/') else commit
            entry = stored(key)
            if entry.is_dir():
                return self._cached(entry)
            self._bounded()
            repository = scratch / 'git'
            self._run(git, 'init', '--quiet', str(repository))
            # A link in the package is written as the text of its target, so that nothing is read
            # through one.
            for setting in (
                ('config', 'core.symlinks', 'false'),
                ('remote', 'add', 'origin', url),
                ('config', 'remote.origin.promisor', 'true'),
                ('config', 'remote.origin.partialclonefilter', 'blob:none'),
            ):
                self._run(git, *setting, where=repository)
            fetched = ('fetch', '--quiet', '--depth', '1', '--filter=blob:none', '--no-tags', 'origin', ref)
            self._run(git, *fetched, where=repository)
            if not key.startswith('refs/tags/'):
                key = self._run(git, 'rev-parse', '--verify', 'FETCH_HEAD^{commit}', where=repository).strip()
                entry = stored(key)
                if entry.is_dir():
                    return self._cached(entry)
            prefix = f'/{sub}/' if sub != '.' else '/'
            self._sparse(git, repository, [prefix + name for name in _FILES])
            checkout = ('-c', 'advice.detachedHead=false', 'checkout')
            self._run(git, *checkout, '--quiet', '--detach', 'FETCH_HEAD', where=repository)
            top = repository / sub
            folders = _macro_folders(top)
            self._sparse(
                git, repository, [prefix + name for name in _FILES] + [f'{prefix}{f}/' for f in folders]
            )
            made = scratch / 'package'
            made.mkdir()
            for name in _FILES:
                if _regular(top / name):
                    shutil.copyfile(top / name, made / name)
            for folder in folders:
                if (top / folder).is_dir() and not (top / folder).is_symlink():
                    shutil.copytree(top / folder, made / folder, symlinks=True, dirs_exist_ok=True)
            try:
                made.rename(entry)
            except OSError:
                if not entry.is_dir():
                    raise _Problem('it could not be kept in the cache') from None
            return self._cached(entry)
        finally:
            self.budget.left -= _size(scratch)
            shutil.rmtree(scratch, ignore_errors=True)

    def _cached(self, entry: Path) -> Path:
        from konstruct.engine.snapshot import private

        if not private(entry):
            raise _Problem(f"{entry} is not the user's own, so it is not read")
        # Used now, so the cache keeps it (_evict).
        os.utime(entry)
        return entry

    def _commit(self, git: Any, url: str, revision: str | None) -> tuple[str, str]:
        """The commit ``revision`` names in the repository at ``url``, and the ref to fetch it by:
        a tag, else a branch, of that name, or with none the default branch."""
        refs = [f'refs/tags/{revision}', f'refs/heads/{revision}'] if revision else ['HEAD']
        listed = self._run(git, 'ls-remote', url, *refs)
        found: dict[str, str] = {}
        for line in listed.splitlines():
            commit, _, name = line.partition('\t')
            if name:
                found[name] = commit
        for ref in refs:
            if ref in found:
                return found.get(f'{ref}^{{}}', found[ref]), ref
        raise _Problem(f'it has no branch or tag {revision}' if revision else 'it has no default branch')

    def _sparse(self, git: Any, repository: Path, patterns: list[str]) -> None:
        self._run(git, 'sparse-checkout', 'set', '--no-cone', '--', *patterns, where=repository)


def _github(owner: str, repo: str) -> str:
    from konstruct.interfaces import github

    return f'{github.SITE}/{owner}/{repo}.git'


def _located(url: str, hosts: tuple[str, ...]) -> str:
    """The URL git fetches a git package from: an HTTPS URL of one of :data:`HOSTS` or ``hosts``,
    without a user name, a password, a query or a fragment, and one on GitHub from where Konstruct
    reads GitHub."""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ''
    except ValueError:
        raise _Problem('it is not a URL') from None
    if parts.scheme != 'https' or not _HOST.fullmatch(host):
        raise _Problem('only a package at an https:// URL of a named host is fetched')
    # A user name, a query or a fragment can hold a token, which git would send and quote when
    # it fails; no package's URL needs one.
    if '@' in parts.netloc or '?' in url or '#' in url:
        raise _Problem('a URL with a user name, a password, a query or a fragment is not fetched')
    if host not in (*HOSTS, 'www.github.com', *hosts):
        raise _Problem(
            f'{host} is not a host dbt packages are fetched from; '
            'a trusted project can add it to package_hosts under [dbt]'
        )
    if host in ('github.com', 'www.github.com'):
        path = parts.path.rstrip('/')
        segments = PurePosixPath(path).parts[1:]
        if len(segments) != 2:
            raise _Problem('it does not name a repository on GitHub')
        owner, repo = segments
        return _github(owner, repo.removesuffix('.git'))
    return url


def _subdirectory(given: str | None) -> str:
    if not given:
        return '.'
    path = PurePosixPath(given.strip('/'))
    if path.is_absolute() or '..' in path.parts or not str(path):
        raise _Problem(f'{given} is not a folder of the repository')
    return path.as_posix()


def _macro_folders(top: Path) -> list[str]:
    """The folders of the package's macros, as its dbt_project.yml names them (``macros`` by
    default), each inside the package."""
    import yaml

    from konstruct.core import yamlio

    if not _regular(top / 'dbt_project.yml'):
        raise _Problem('it has no dbt_project.yml')
    try:
        config = yamlio.read(top / 'dbt_project.yml')
    except (OSError, yaml.YAMLError) as error:
        raise _Problem(f'its dbt_project.yml could not be read: {_unreadable(error)}') from None
    given = config.get('macro-paths') if isinstance(config, dict) else None
    folders = given if isinstance(given, list) and given else ['macros']
    found = []
    for folder in folders:
        path = PurePosixPath(str(folder).strip('/'))
        # No folder that climbs out, nor a hidden one: `.git` would be the repository itself.
        # Each is a pattern of the sparse checkout too, where a newline or a wildcard would
        # fetch the whole repository, and `GIT~1` is `.git` on Windows: each part is a plain name.
        if (
            isinstance(folder, str)
            and str(path) not in ('', '.')
            and all(_FOLDER.fullmatch(p) for p in path.parts)
        ):
            found.append(path.as_posix())
    return list(dict.fromkeys(found))


def _distinct(
    chosen: dict[tuple[str, ...], tuple[str, Package]], direct: set[tuple[str, ...]]
) -> tuple[list[Package], list[str]]:
    """The packages, one of each name, and why any other is not used: of two of one name, which
    would each replace the other, the one the project names itself is kept, else neither."""
    by_name: dict[str, list[tuple[bool, Package]]] = {}
    for key, (_, package) in chosen.items():
        group = by_name.setdefault(package.name, [])
        same = next((at for at, (_, other) in enumerate(group) if other.root == package.root), None)
        if same is None:
            group.append((key in direct, package))
        elif key in direct:
            # One package named twice (`acme/x` and `acme/x.git` at the commit main is at) is one.
            group[same] = (True, group[same][1])
    kept: list[Package] = []
    problems: list[str] = []
    for name in sorted(by_name):
        group = by_name[name]
        if len(group) == 1:
            kept.append(group[0][1])
            continue
        named = [package for is_direct, package in group if is_direct]
        winner = named[0] if len(named) == 1 else None
        if winner is not None:
            kept.append(winner)
        for _, package in group:
            if package is winner:
                continue
            others = ', '.join(p.source for _, p in group if p is not package)
            problems.append(
                f'{package.source}: it is named {name}, as {others} is, '
                + ('which the project names itself, so it is not used' if winner else 'so neither is used')
            )
    return kept, problems


def _said(stderr: str) -> str:
    """What git said went wrong: its first ``fatal:`` or ``error:`` line, rather than the advice
    that can follow it, else its last line, on one line (:func:`_plain`)."""
    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    for line in lines:
        for prefix in ('fatal:', 'error:'):
            if line.startswith(prefix):
                return _plain(line.removeprefix(prefix).strip())
    return _plain(lines[-1]) if lines else 'git failed'


def _package(directory: Path, source: str) -> Package:
    import yaml

    from konstruct.core import yamlio

    try:
        config = (
            yamlio.read(directory / 'dbt_project.yml') if _regular(directory / 'dbt_project.yml') else None
        )
    except (OSError, yaml.YAMLError):
        config = None
    name = config.get('name') if isinstance(config, dict) else None
    if not isinstance(name, str) or not name.isidentifier():
        raise _Problem('its dbt_project.yml does not give it a name')
    folders = _macro_folders(directory)
    return Package(name, directory, tuple(directory / f for f in folders), source)


__all__ = [
    'CACHE_SIZE',
    'HOSTS',
    'HUB',
    'KEEP_DAYS',
    'KNOWN',
    'MAX_SIZE',
    'MAX_TOTAL',
    'TIMEOUT',
    'Budget',
    'Fetched',
    'Held',
    'Package',
    'choose',
    'fetch',
    'files_of',
    'held',
    'needed',
]

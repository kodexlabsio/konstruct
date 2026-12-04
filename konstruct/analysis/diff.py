"""`konstruct diff`: what a change does to the data stack, column by column, before it is merged.

For every dbt model, SQL file and Airflow DAG file that differs between a base commit and the
working tree (or a head commit), and every dbt model whose rendered SQL a changed macro or project
setting alters, Konstruct analyses both versions, each rendered with its own commit's macros and
read against the columns its own models upstream make, and compares each output column's
canonical expression (CTEs, subqueries and aliases inlined down to physical columns, so formatting,
renamed CTEs and reordered columns do not count as changes) and the join, filter and grouping
conditions. It then reports:

* columns added, removed or changed, with the expression before and after;
* changed conditions, which change the rows a model returns;
* breaking changes: a removed column that a downstream model still reads in the new version;
* the impact of each change, from the graph: columns, relations, tests, exposures and tasks;
* DAG changes: tasks and dependencies added or removed, and dbt selections that now run
  different models.
"""

from __future__ import annotations

import contextlib
import copy
import functools
import json
import re
import subprocess
import tempfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from konstruct.analysis.query import Walk, impact
from konstruct.analysis.verify import defining_sql_file
from konstruct.core.graph import RELATION_KINDS, Graph, Node
from konstruct.engine.snapshot import LFS_POINTER, filtered
from konstruct.inputs import airflow, dbt
from konstruct.inputs.dialect import Rendering
from konstruct.semantics.definitions import FILE_NAMES as DEFINITION_FILES

# The SQL parser and Jinja are imported where versions are compared, not here: the hook and the
# laws read the base commit through this module's git functions alone.
if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from konstruct.core.sql import StatementLineage
    from konstruct.engine.config import Config
    from konstruct.inputs.jinja import Renderer
    from konstruct.inputs.packages import Package
    from konstruct.interfaces.layout import Style


class DiffError(Exception):
    pass


# git


def run_git(root: Path, *args: str, check: bool = True) -> str:
    """The output of ``git`` run in ``root``; with ``check``, a failure raises :class:`DiffError`."""
    result = subprocess.run(['git', '-C', str(root), *args], capture_output=True, text=True, check=False)
    if check and result.returncode != 0:
        raise DiffError(f'git {" ".join(args)} failed: {result.stderr.strip() or result.stdout.strip()}')
    return result.stdout


def _fields(root: Path, *args: str) -> list[str | None]:
    """The NUL-ended fields ``git`` run in ``root`` prints (``-z``), read as bytes: a field that is
    not UTF-8, the name of a file Konstruct cannot name, is None, so the caller leaves it out as
    a commit's files are (``snapshot.write_tree``). A failure raises :class:`DiffError`."""
    result = subprocess.run(['git', '-C', str(root), *args], capture_output=True, check=False)
    if result.returncode != 0:
        said = (result.stderr or result.stdout).decode(errors='replace').strip()
        raise DiffError(f'git {" ".join(args)} failed: {said}')
    fields: list[str | None] = []
    for raw in result.stdout.split(b'\0'):
        try:
            fields.append(raw.decode('utf-8'))
        except UnicodeDecodeError:
            fields.append(None)
    return fields


DATE = re.compile(r'^\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}(?::\d{2})?)?$')


def check_ref(ref: str) -> str:
    """``ref``, refused when git would read it as an option rather than a revision.

    A base or head comes from the command line, the Python API and the MCP server's ``diff`` and
    ``gate`` tools, where an agent chooses it. Passed on to git, ``--output=<file>`` would make
    ``git diff`` and ``git show`` write that file. No branch, tag or revision starts with a dash,
    so refusing one loses nothing."""
    if not ref or ref.startswith('-') or '\0' in ref:
        raise DiffError(f'{ref!r} is not a commit, branch, tag or date')
    return ref


def commit_of(root: Path, ref: str) -> str | None:
    """The commit ``ref`` names, as a full hash, or None when it names none. ``--end-of-options``
    keeps git from reading the ref as an option, whatever ``check_ref`` let through."""
    check_ref(ref)
    found = run_git(
        root, 'rev-parse', '--verify', '--quiet', '--end-of-options', f'{ref}^{{commit}}', check=False
    ).strip()
    return found or None


def _resolve(root: Path, ref: str) -> tuple[str, bool]:
    commit = commit_of(root, ref)
    if commit is not None:
        return commit, False
    if not DATE.match(ref):
        raise DiffError(f'{ref!r} is not a commit, branch, tag or date')
    try:
        moment = datetime.fromisoformat(ref)
    except ValueError:
        raise DiffError(f'{ref} is not a valid date') from None
    before = moment.strftime('%Y-%m-%d %H:%M:%S')
    commit = run_git(
        root, 'rev-list', '-1', '--first-parent', f'--before={before}', 'HEAD', check=False
    ).strip()
    if not commit:
        raise DiffError(f'no commit on this branch before {ref}')
    return commit, True


def resolve_ref(root: Path, ref: str) -> str:
    """The commit ``ref`` names, as a full hash, or for a date (``2026-10-01``,
    ``2026-10-01 14:30``) the last commit on the current branch's history made before it, so a
    change can be reviewed since a point in time. A date alone means midnight at its start, in the
    machine's local time zone; a branch or tag named like a date is taken as that ref. A ref is
    resolved before git is given it anywhere else, so every later git call sees a hash."""
    return _resolve(root, ref)[0]


def default_base(root: Path) -> str:
    """The merge base with origin/main (or main, or master); otherwise HEAD."""
    head = run_git(root, 'rev-parse', 'HEAD', check=False).strip()
    for candidate in ('origin/main', 'origin/master', 'main', 'master'):
        if run_git(root, 'rev-parse', '--verify', '--quiet', candidate, check=False).strip():
            base = run_git(root, 'merge-base', 'HEAD', candidate, check=False).strip()
            # The first main branch found decides: on main itself, compare with HEAD.
            return base if base and base != head else 'HEAD'
    return 'HEAD'


def changed_files(root: Path, base: str, head: str | None) -> dict[str, str]:
    """Paths (relative to the repository) mapped to A, M, D or R, between base and head or the
    working tree including untracked files. Each path is as written, never quoted the way git
    quotes one with a byte outside ASCII or a tab in it; a path that is not UTF-8 is left out."""
    # -z: fields end with NUL and no path is quoted, whatever core.quotePath says.
    args = ['diff', '--name-status', '-z', '--no-renames', check_ref(base)] + (
        [check_ref(head)] if head else []
    )
    fields = _fields(root, *args)
    changes: dict[str, str] = {}
    for status, path in zip(fields[::2], fields[1::2], strict=False):
        if status and path:
            changes[path] = status[:1]
    if head is None:
        for path in _fields(root, 'ls-files', '-z', '--others', '--exclude-standard'):
            if path:
                changes.setdefault(path, 'A')
    return changes


class FileTooLarge(Exception):
    """A file larger than the most bytes its reader takes, found before it is read."""

    def __init__(self, size: int) -> None:
        super().__init__(f'{size:,} bytes')
        self.size = size


def file_at(repository: Path, ref: str | None, path: str, limit: int | None = None) -> str | None:
    """A file's text at ``ref``, or in the working tree when ``ref`` is None; None if absent.

    Raises:
        FileTooLarge: The file holds more than ``limit`` bytes; its size is read before any of it.
    """
    if ref is None:
        target = repository / path
        if not target.is_file():
            return None
        if limit is not None and (size := target.stat().st_size) > limit:
            raise FileTooLarge(size)
        # A binary file (a database beside the project, say) is not text to compare.
        return target.read_text(encoding='utf-8', errors='replace')
    if limit is not None:
        sized = subprocess.run(
            ['git', '-C', str(repository), 'cat-file', '-s', f'{check_ref(ref)}:{path}'],
            capture_output=True,
            text=True,
            check=False,
        )
        if sized.returncode != 0:
            return None
        if int(sized.stdout.strip() or 0) > limit:
            raise FileTooLarge(int(sized.stdout.strip()))
    result = subprocess.run(
        ['git', '-C', str(repository), 'show', f'{check_ref(ref)}:{path}'],
        capture_output=True,
        text=True,
        errors='replace',
        check=False,
    )
    return result.stdout if result.returncode == 0 else None


DATA_FILE_LIMIT = 256 * 1024 * 1024
"""The most bytes of a data file taken from a commit to read its columns."""

_DATA_EXTENSIONS = {'parquet': ('.parquet',), 'csv': ('.csv', '.tsv')}


class DataFilesAt:
    """The Parquet and CSV files git holds at one side of a comparison (a commit, or the working
    tree as its index lists it), by their paths from the project's root, and the columns of the
    first file a path matches there, as a build reads them.

    A file is read as the build reads it: only a regular file git tracks, never a link or a
    submodule's, and for a commit only from its blob after its mode and size are known, so a blob
    over :data:`DATA_FILE_LIMIT` or a Git LFS pointer is not taken for the data."""

    def __init__(self, repository: Path, root: Path, ref: str | None) -> None:
        from konstruct._core import TrackedFiles

        self.repository, self.root, self.ref = repository, root, ref
        self.files: dict[str, tuple[str, int]] = {}
        self._filtered: set[str] | None = None
        if ref is None:
            listing = subprocess.run(
                ['git', '--literal-pathspecs', '-C', str(root), 'ls-files', '-z', '--stage', '--'],
                capture_output=True,
                check=False,
            )
        else:
            scope = root.resolve().relative_to(repository.resolve()).as_posix()
            listing = subprocess.run(
                [
                    *('git', '--literal-pathspecs', '-C', str(repository), 'ls-tree', '-r', '-z', '-l'),
                    *(
                        '--full-tree',
                        f'{check_ref(ref)}^{{commit}}',
                        *([] if scope == '.' else ['--', scope]),
                    ),
                ],
                capture_output=True,
                check=False,
            )
        if listing.returncode != 0:
            raise DiffError(f'git cannot list the files at {ref or "the working tree"}')
        prefix = '' if ref is None or scope == '.' else scope + '/'
        for record in listing.stdout.split(b'\0'):
            info, _, raw = record.partition(b'\t')
            fields = info.split()
            try:
                name = raw.decode('utf-8')
            except UnicodeDecodeError:
                continue
            if ref is None:
                regular = bool(fields) and fields[0] in (b'100644', b'100755')
                found = ('', 0)
            else:
                regular = len(fields) == 4 and fields[1] == b'blob' and fields[0] in (b'100644', b'100755')
                found = (fields[2].decode(), int(fields[3])) if regular else ('', 0)
            if regular and name.startswith(prefix):
                self.files[name[len(prefix) :]] = found
        self.tracked = TrackedFiles(sorted(self.files))

    def columns(self, paths: list[str], fmt: str) -> tuple[bool, list[tuple[str, str]] | None]:
        """Whether a file is there for ``paths`` (the first that matches one, in order) and its
        columns: None where it is there but cannot be read as ``fmt`` or taken for the data."""
        from konstruct._core import TrackedFiles, data_file_columns

        for path in paths:
            name = self.tracked.first(path, fmt)
            if name is None:
                continue
            if self.ref is None:
                head = _head_of(self.root / name)
                if head is None or head.startswith(LFS_POINTER):
                    return True, None
                found = data_file_columns(str(self.root), path, fmt, self.tracked)
                return True, None if found is None else found[1]
            blob, size = self.files[name]
            if size > DATA_FILE_LIMIT or self.filtered(name):
                return True, None
            with tempfile.TemporaryDirectory(prefix='konstruct-data-') as scratch:
                held = 'data.' + name.rsplit('.', 1)[-1]
                with (Path(scratch) / held).open('xb') as target:
                    taken = subprocess.run(
                        ['git', '-C', str(self.repository), 'cat-file', 'blob', blob],
                        stdout=target,
                        check=False,
                    )
                if taken.returncode != 0 or (_head_of(Path(scratch) / held) or b'').startswith(LFS_POINTER):
                    return True, None
                found = data_file_columns(scratch, held, fmt, TrackedFiles([held]))
            return True, None if found is None else found[1]
        return False, None

    def filtered(self, name: str) -> bool:
        """Whether a ``filter`` attribute gives ``name`` other content in a working tree than its
        blob (Git LFS), which is then not the data. Asked of every data file at once."""
        if self._filtered is None:
            scope = self.root.resolve().relative_to(self.repository.resolve()).as_posix()
            prefix = '' if scope == '.' else scope + '/'
            data = [prefix + n for n in self.files if n.lower().endswith(('.csv', '.tsv', '.parquet'))]
            found = filtered(self.repository, str(self.ref), data)
            self._filtered = {n[len(prefix) :] for n in found}
        return name in self._filtered


def _head_of(path: Path) -> bytes | None:
    """The first bytes of a file, None where it cannot be read."""
    try:
        with path.open('rb') as handle:
            return handle.read(len(LFS_POINTER))
    except OSError:
        return None


# Results


@dataclass
class ColumnChange:
    column: str
    """The column name."""
    change: str
    """``added``, ``removed`` or ``changed``."""
    before: str | None = None
    """The canonical expression at the base (CTEs and aliases inlined)."""
    after: str | None = None
    """The canonical expression at the head."""
    impact: dict[str, Any] | None = None
    """What is downstream of the column, as ``Walk.to_dict()``."""
    breaks: list[str] = field(default_factory=list)
    """Relations that still read a removed column, which makes the change breaking."""


@dataclass
class RelationChange:
    path: str
    """The changed file."""
    label: str
    """The relation it builds."""
    kind: str
    """``model``, ``table`` and so on."""
    status: str
    """``added``, ``removed`` or ``modified``."""
    node_id: str | None = None
    """The graph node, when there is one."""
    columns: list[ColumnChange] = field(default_factory=list)
    """Column changes."""
    conditions_added: list[str] = field(default_factory=list)
    """Join, filter and grouping conditions only at the head."""
    conditions_removed: list[str] = field(default_factory=list)
    """Conditions only at the base."""
    rows_impact: dict[str, Any] | None = None
    """What is downstream of a relation whose rows changed."""
    note: str | None = None
    """Why the relation could not be compared, when it could not."""
    unread: dict[str, str] = field(default_factory=dict)
    """The sides (``base``, ``head``) whose version of the file could not be read, each with why.
    Its columns are then unknown, never removed or added."""
    read: bool = False
    """Whether something downstream reads the relation (it feeds another relation or an exposure),
    so a column it removes can break something."""
    before: StatementLineage | None = field(default=None, repr=False, compare=False)
    """The statement that writes the relation at the base, as its file there reads, when it could
    be read: how its joins and rows were made before, which the review compares the head's with.
    Not part of :meth:`Diff.to_dict`."""

    @property
    def changed(self) -> bool:
        return bool(
            self.columns
            or self.conditions_added
            or self.conditions_removed
            or self.status in ('added', 'removed')
        )


@dataclass
class DagChange:
    path: str
    """The changed DAG file."""
    dag: str
    """The DAG id."""
    status: str
    """``added``, ``removed`` or ``modified``."""
    tasks_added: list[str] = field(default_factory=list)
    """Task ids only at the head."""
    tasks_removed: list[str] = field(default_factory=list)
    """Task ids only at the base."""
    dependencies_added: list[str] = field(default_factory=list)
    """Dependencies only at the head, as ``a >> b``."""
    dependencies_removed: list[str] = field(default_factory=list)
    """Dependencies only at the base."""
    runs_changed: list[str] = field(default_factory=list)
    """Tasks whose dbt selection changed."""
    sql_changed: list[str] = field(default_factory=list)
    """Tasks whose SQL changed."""


@dataclass
class DefinitionsChange:
    """What changed in a definitions.yml: terms added or removed, and per term which fields."""

    path: str
    """The changed definitions file."""
    added: list[str] = field(default_factory=list)
    """Terms only at the head."""
    removed: list[str] = field(default_factory=list)
    """Terms only at the base."""
    changed: list[str] = field(default_factory=list)
    """One line per changed field, such as ``Order amount: status agreed -> approved``."""
    approved_changed: list[str] = field(default_factory=list)
    """Approved terms whose meaning changed (definition, columns or filters) but stayed approved."""
    marked: list[str] = field(default_factory=list)
    """The columns, as the file names them, that the change marks sensitive: those of a term that
    gains a ``sensitivity`` or a new one, and those added to a sensitive term."""
    unmarked: list[str] = field(default_factory=list)
    """One line per sensitivity mark the change takes away: a sensitive term removed, its
    ``sensitivity`` removed or changed, or a column taken out of it."""

    @property
    def changed_any(self) -> bool:
        return bool(self.added or self.removed or self.changed)

    def lines(self) -> list[str]:
        return [
            *(f'term added: {t}' for t in self.added),
            *(f'term removed: {t}' for t in self.removed),
            *self.changed,
            *(
                f'{t}: approved, but its meaning changed; check it was re-approved'
                for t in self.approved_changed
            ),
        ]


_TERM_FIELDS = (
    'kind',
    'definition',
    'status',
    'owner',
    'approved',
    'grain',
    'columns',
    'filters',
    'unit',
    'currency',
    'synonyms',
    'related',
    'exceptions',
    'broader',
    'sensitivity',
)
_MEANING = ('definition', 'columns', 'filters', 'grain')


def compare_definitions(path: str, before: str | None, after: str | None) -> DefinitionsChange:
    from konstruct.semantics.definitions import parse

    old = {t.name: t for t in parse(before or '', path).terms}
    new = {t.name: t for t in parse(after or '', path).terms}
    result = DefinitionsChange(path=path)
    result.added = sorted(set(new) - set(old))
    result.removed = sorted(set(old) - set(new))

    def shown(value: Any) -> str:
        if isinstance(value, list):
            return ', '.join(value) or 'none'
        return str(value) if value not in (None, '') else 'none'

    for name in sorted(set(old) & set(new)):
        a, b = old[name], new[name]
        for key in _TERM_FIELDS:
            va, vb = getattr(a, key), getattr(b, key)
            if va == vb:
                continue
            if key == 'definition':
                result.changed.append(f'{name}: definition changed: {shown(va)!r} -> {shown(vb)!r}')
            elif isinstance(va, list):
                plus = [v for v in vb if v not in va]
                minus = [v for v in va if v not in vb]
                parts = [*(f'+{v}' for v in plus), *(f'-{v}' for v in minus)]
                result.changed.append(f'{name}: {key} {" ".join(parts)}')
            else:
                result.changed.append(f'{name}: {key} {shown(va)} -> {shown(vb)}')
        meaning = any(getattr(a, k) != getattr(b, k) for k in _MEANING)
        if meaning and a.status == 'approved' and b.status == 'approved' and a.approved == b.approved:
            result.approved_changed.append(name)
    for name in sorted(set(old) | set(new)):
        before_term, after_term = old.get(name), new.get(name)
        if after_term is not None and after_term.sensitivity:
            same = before_term is not None and before_term.sensitivity == after_term.sensitivity
            kept = before_term.columns if same and before_term is not None else []
            result.marked += [c for c in after_term.columns if c not in kept]
        if before_term is None or not before_term.sensitivity:
            continue
        was = before_term.sensitivity
        if after_term is None:
            result.unmarked.append(f'{name}: sensitive term ({was}) removed')
        elif after_term.sensitivity != was:
            result.unmarked.append(f'{name}: sensitivity {was} -> {after_term.sensitivity or "none"}')
        else:
            result.unmarked += [
                f'{name}: {c} is no longer marked {was}'
                for c in before_term.columns
                if c not in after_term.columns
            ]
    return result


@dataclass
class YamlChange:
    """What changed in one dbt YAML file: tests, descriptions, sources and exposures."""

    path: str
    """The changed dbt YAML file."""
    tests_added: list[str] = field(default_factory=list)
    """Tests only at the head."""
    tests_removed: list[str] = field(default_factory=list)
    """Tests only at the base."""
    descriptions: list[str] = field(default_factory=list)
    """Descriptions that changed."""
    sources_added: list[str] = field(default_factory=list)
    """Source tables only at the head."""
    sources_removed: list[str] = field(default_factory=list)
    """Source tables only at the base."""
    exposures: list[str] = field(default_factory=list)
    """Exposures added, removed or changed."""
    note: str | None = None
    """Why the file could not be compared, when one of its versions cannot be read."""

    @property
    def changed(self) -> bool:
        return any(
            (
                self.tests_added,
                self.tests_removed,
                self.descriptions,
                self.sources_added,
                self.sources_removed,
                self.exposures,
            )
        )

    def lines(self) -> list[str]:
        return [
            *([self.note] if self.note else []),
            *(f'test removed: {t}' for t in self.tests_removed),
            *(f'test added: {t}' for t in self.tests_added),
            *(f'source table removed: {s}' for s in self.sources_removed),
            *(f'source table added: {s}' for s in self.sources_added),
            *self.exposures,
            *self.descriptions,
        ]


def _yaml_facts(text: str | None) -> dict[str, Any]:
    """Tests, descriptions, source tables and exposures declared in a dbt YAML file, none for a
    file that is not there. Raises :class:`yaml.YAMLError` for one that cannot be read."""
    from konstruct.core import yamlio

    facts: dict[str, Any] = {'tests': set(), 'descriptions': {}, 'sources': set(), 'exposures': {}}
    data = yamlio.load(text or '') or {}
    if not isinstance(data, dict):
        return facts
    # A test turned off is gone, as dbt neither runs nor lists it.
    for test in filter(dbt.TestDeclaration.enabled, dbt.yaml_tests(data)):
        where = f'{test.owner}.{test.column}' if test.column else test.owner
        # A source's tests are named apart from a model's: source.table is not model.column.
        facts['tests'].add(f'{"source " if test.resource == "source" else ""}{where}: {test.label}')
    for kind in ('models', 'seeds', 'snapshots'):
        for model in data.get(kind) or []:
            if not isinstance(model, dict) or not model.get('name'):
                continue
            name = str(model['name'])
            facts['descriptions'][name] = str(model.get('description') or '').strip()
            for column in model.get('columns') or []:
                if isinstance(column, dict) and column.get('name'):
                    label = f'{name}.{column["name"]}'
                    facts['descriptions'][label] = str(column.get('description') or '').strip()
    for source in data.get('sources') or []:
        if isinstance(source, dict):
            for table in source.get('tables') or []:
                if isinstance(table, dict) and table.get('name'):
                    facts['sources'].add(f'{source.get("name")}.{table["name"]}')
    for exposure in data.get('exposures') or []:
        if isinstance(exposure, dict) and exposure.get('name'):
            facts['exposures'][str(exposure['name'])] = sorted(map(str, exposure.get('depends_on') or []))
    return facts


def compare_yaml(path: str, before: str | None, after: str | None) -> YamlChange:
    """What changed in a dbt YAML file. When a version cannot be read nothing is compared, so
    that its tests are not counted as removed or added, and the change says why."""
    import yaml

    change = YamlChange(path)
    facts = []
    for side, text in (('before', before), ('after', after)):
        try:
            facts.append(_yaml_facts(text))
        except yaml.YAMLError as error:
            mark = getattr(error, 'problem_mark', None)
            where = f' (line {mark.line + 1})' if mark is not None else ''
            problem = getattr(error, 'problem', None) or ' '.join(str(error).split())
            change.note = f'could not compare the {side} version, which is not valid YAML: {problem}{where}'
            return change
    old, new = facts
    change.tests_added = sorted(new['tests'] - old['tests'])
    change.tests_removed = sorted(old['tests'] - new['tests'])
    change.sources_added = sorted(new['sources'] - old['sources'])
    change.sources_removed = sorted(old['sources'] - new['sources'])
    for name in sorted(set(old['descriptions']) | set(new['descriptions'])):
        was, now = old['descriptions'].get(name), new['descriptions'].get(name)
        if was and now and was != now:
            change.descriptions.append(f'description changed: {name}')
        elif now and not was:
            change.descriptions.append(f'description added: {name}')
        elif was and not now:
            change.descriptions.append(f'description removed: {name}')
    for name in sorted(set(old['exposures']) | set(new['exposures'])):
        if name not in old['exposures']:
            change.exposures.append(f'exposure added: {name}')
        elif name not in new['exposures']:
            change.exposures.append(f'exposure removed: {name}')
        elif old['exposures'][name] != new['exposures'][name]:
            change.exposures.append(
                f'exposure {name} now depends on {", ".join(new["exposures"][name])} '
                f'(was {", ".join(old["exposures"][name])})'
            )
    return change


@dataclass
class Selection:
    """The dbt nodes a change actually needs rebuilt and tested, column by column, against what
    `state:modified+` would build."""

    models: list[str] = field(default_factory=list)
    """dbt models whose data the change can affect."""
    tests: list[str] = field(default_factory=list)
    """dbt tests on those models."""
    modified_plus: list[str] = field(default_factory=list)
    """What ``state:modified+`` would select, for comparison."""

    @property
    def selector(self) -> str:
        return ' '.join([*self.models, *self.tests])

    def command(self) -> str:
        return f'dbt build --select {self.selector}' if self.selector else 'nothing to build'

    def summary(self) -> str:
        total = len(self.modified_plus)
        plural = 's' if total != 1 else ''
        if not total:
            return 'No dbt model changed.'
        if not self.models:
            return (
                'Nothing to build: no column or condition changed in a way dbt would see '
                f'(state:modified+ would build {total} model{plural}).'
            )
        tests = len(self.tests)
        return f'Build {len(self.models)} of the {total} model{plural} state:modified+ would, and {tests} test{"s" if tests != 1 else ""}.'

    def to_dict(self) -> dict[str, Any]:
        return {
            'models': self.models,
            'tests': self.tests,
            'selector': self.selector,
            'command': self.command(),
            'state_modified_plus': self.modified_plus,
            'summary': self.summary(),
        }


@dataclass
class Diff:
    base: str
    """The commit compared with."""
    head: str
    """The commit compared, or ``working tree``."""
    files: dict[str, str]
    """Every changed file."""
    base_commit: str | None = None
    """The commit a date given as ``base`` stands for."""
    head_commit: str | None = None
    """The commit a date given as ``head`` stands for."""
    selection: Selection = field(default_factory=Selection)
    """The column-aware dbt selection for the change."""
    relations: list[RelationChange] = field(default_factory=list)
    """Changes to dbt models and SQL."""
    dags: list[DagChange] = field(default_factory=list)
    """Changes to DAGs."""
    other: list[str] = field(default_factory=list)
    """Changed files that were not analysed."""
    yaml: list[YamlChange] = field(default_factory=list)
    """Changes to dbt YAML."""
    definitions: list[DefinitionsChange] = field(default_factory=list)
    """Changes to definitions.yml."""
    paths: list[str] = field(default_factory=list)
    """Every changed file inside the project, relative to it, generated ones included."""

    @property
    def shown_base(self) -> str:
        """``base``, with the commit a date stands for (``2026-10-01 (abc1234)``)."""
        return f'{self.base} ({self.base_commit[:7]})' if self.base_commit else self.base

    @property
    def shown_head(self) -> str:
        """``head``, with the commit a date stands for."""
        return f'{self.head} ({self.head_commit[:7]})' if self.head_commit else self.head

    @property
    def source_files(self) -> list[str]:
        """Changed files, leaving out generated ones (target/, logs/, konstruct-out/, packages)."""
        return [f for f in self.files if not set(Path(f).parts) & dbt.SKIP_DIRS]

    @property
    def breaking(self) -> list[tuple[str, ColumnChange]]:
        return [(r.label, c) for r in self.relations for c in r.columns if c.breaks]

    @property
    def unread_at_head(self) -> list[RelationChange]:
        """The models the change made unreadable, or adds unreadable, that something downstream
        reads: read at the base (or new) and not at the head, so whether they remove a column it
        reads is not known, and a check of breaking changes fails on them. One nothing reads can
        break nothing, and one unread at both sides is not the change's doing (`unread_at_both`)."""
        return [r for r in self.relations if r.unread.keys() == {'head'} and r.read]

    @property
    def unread_at_both(self) -> list[RelationChange]:
        """The changed models that something downstream reads and that could be read at neither
        side: whether they break it was not known before the change either, so a check of
        breaking changes says so and does not fail on them."""
        return [r for r in self.relations if r.unread.keys() == {'base', 'head'} and r.read]

    def counts(self) -> dict[str, int]:
        columns = [c for r in self.relations for c in r.columns]
        exposures: set[str] = set()
        for change in columns:
            for exposure in (change.impact or {}).get('exposures', []):
                exposures.add(exposure['label'])
        for relation in self.relations:
            for exposure in (relation.rows_impact or {}).get('exposures', []):
                exposures.add(exposure['label'])
        return {
            'files': len(self.source_files),
            'relations': sum(1 for r in self.relations if r.changed),
            'added': sum(1 for c in columns if c.change == 'added'),
            'removed': sum(1 for c in columns if c.change == 'removed'),
            'changed': sum(1 for c in columns if c.change == 'changed'),
            'conditions': sum(1 for r in self.relations if r.conditions_added or r.conditions_removed),
            'breaking': len(self.breaking),
            'dags': len(self.dags),
            'tests_removed': sum(len(y.tests_removed) for y in self.yaml),
            'tests_added': sum(len(y.tests_added) for y in self.yaml),
            'exposures': len(exposures),
            'terms': sum(
                len(d.added) + len(d.removed) + len({line.split(':')[0] for line in d.changed})
                for d in self.definitions
            ),
        }

    def summary(self) -> str:
        c = self.counts()
        unread = sum(1 for r in self.relations if r.unread)
        if not c['relations'] and not unread and not c['dags'] and not self.yaml and not self.definitions:
            return 'No change to models, SQL or DAGs.'
        parts = []
        if c['breaking']:
            parts.append(f'{c["breaking"]} breaking change{"s" if c["breaking"] != 1 else ""}')
        for key, noun in (('changed', 'changed'), ('removed', 'removed'), ('added', 'added')):
            if c[key]:
                parts.append(f'{c[key]} column{"s" if c[key] != 1 else ""} {noun}')
        if c['conditions']:
            parts.append(
                f'row logic changed in {c["conditions"]} relation{"s" if c["conditions"] != 1 else ""}'
            )
        if c['dags']:
            parts.append(f'{c["dags"]} DAG{"s" if c["dags"] != 1 else ""} changed')
        if c['tests_removed']:
            parts.append(f'{c["tests_removed"]} dbt test{"s" if c["tests_removed"] != 1 else ""} removed')
        if c['tests_added']:
            parts.append(f'{c["tests_added"]} dbt test{"s" if c["tests_added"] != 1 else ""} added')
        if c['exposures']:
            parts.append(f'{c["exposures"]} exposure{"s" if c["exposures"] != 1 else ""} affected')
        if c['terms']:
            parts.append(f'{c["terms"]} business term{"s" if c["terms"] != 1 else ""} changed')
        if unread:
            parts.append(f'{unread} model{"s" if unread != 1 else ""} could not be read')
        uncompared = sum(1 for y in self.yaml if y.note)
        if uncompared:
            parts.append(f'{uncompared} YAML file{"s" if uncompared != 1 else ""} could not be compared')
        if not parts:
            # Only descriptions changed, which the details list.
            return 'No change to models, SQL or DAGs.'
        text = ', '.join(parts)
        return text[:1].upper() + text[1:] + '.'

    def to_dict(self) -> dict[str, Any]:
        def relation(r: RelationChange) -> dict[str, Any]:
            return {
                'path': r.path,
                'relation': r.label,
                'kind': r.kind,
                'status': r.status,
                'note': r.note,
                'columns': [c.__dict__ for c in r.columns],
                'conditions_added': r.conditions_added,
                'conditions_removed': r.conditions_removed,
                'rows_impact': r.rows_impact,
                'unread': r.unread,
                'read': r.read,
            }

        return {
            'base': self.base,
            'head': self.head,
            **({'base_commit': self.base_commit} if self.base_commit else {}),
            **({'head_commit': self.head_commit} if self.head_commit else {}),
            'summary': self.summary(),
            'counts': self.counts(),
            'breaking': [
                {'relation': label, 'column': change.column, 'breaks': change.breaks}
                for label, change in self.breaking
            ],
            'files': self.files,
            'relations': [relation(r) for r in self.relations if r.changed or r.note],
            'dags': [d.__dict__ for d in self.dags],
            'other': self.other,
            'yaml': [y.__dict__ for y in self.yaml if y.changed or y.note],
            'definitions': [d.__dict__ for d in self.definitions],
            'dbt': self.selection.to_dict(),
        }

    # Rendering

    def _impact_line(self, data: dict[str, Any] | None) -> str | None:
        if not data or not data.get('total'):
            return None
        text = str(data['summary']).rstrip('.')
        exposures = [e['label'] for e in data.get('exposures', [])]
        if exposures:
            text += f' (exposures: {", ".join(exposures)})'
        return text

    def text(self, style: Style | None = None) -> str:
        """The result as the CLI prints it: plain text, as ``str()`` gives, or drawn for a
        terminal with ``style``."""
        from konstruct.interfaces.render import diff_lines, show

        return show(diff_lines, self, style)

    def __str__(self) -> str:
        return self.text()

    def markdown(self) -> str:
        c = self.counts()
        lines = [f'### Konstruct: {self.summary()}', '']
        if self.breaking:
            lines += ['**Breaking changes**', '']
            for label, change in self.breaking:
                lines.append(
                    f'- `{label}.{change.column}` is removed but still read by '
                    + ', '.join(f'`{b}`' for b in change.breaks)
                )
            lines.append('')
        rows = []
        for relation in self.relations:
            for change in relation.columns:
                detail = ''
                if change.change == 'changed':
                    detail = f'{code_cell(change.before)} → {code_cell(change.after)}'
                impact_line = text_cell(self._impact_line(change.impact) or '')
                rows.append(
                    f'| {code_cell(f"{relation.label}.{change.column}")} | {change.change} | {detail} | {impact_line} |'
                )
            for condition in relation.conditions_added:
                rows.append(
                    f'| {code_cell(relation.label)} rows | condition added | {code_cell(condition)} | {text_cell(self._impact_line(relation.rows_impact) or "")} |'
                )
            for condition in relation.conditions_removed:
                rows.append(
                    f'| {code_cell(relation.label)} rows | condition removed | {code_cell(condition)} | {text_cell(self._impact_line(relation.rows_impact) or "")} |'
                )
        if rows:
            lines += [
                '| Column | Change | Detail | Downstream |',
                '|--------|--------|--------|------------|',
                *rows,
                '',
            ]
        for dag in self.dags:
            items = [
                *(f'task added: `{t}`' for t in dag.tasks_added),
                *(f'task removed: `{t}`' for t in dag.tasks_removed),
                *(f'dependency added: `{d}`' for d in dag.dependencies_added),
                *(f'dependency removed: `{d}`' for d in dag.dependencies_removed),
                *dag.runs_changed,
                *dag.sql_changed,
            ]
            if items:
                lines += [f'**DAG `{dag.dag}`** ({dag.path})', '', *(f'- {i}' for i in items), '']
        for yaml_change in self.yaml:
            lines += [f'**{yaml_change.path}**', '', *(f'- {line}' for line in yaml_change.lines()), '']
        for definitions_change in self.definitions:
            lines += [
                f'**Business definitions** ({definitions_change.path})',
                '',
                *(f'- {line}' for line in definitions_change.lines()),
                '',
            ]
        if self.selection.modified_plus:
            lines += [f'**dbt:** {self.selection.summary()}', '', f'```\n{self.selection.command()}\n```', '']
        lines.append(
            f'<sub>{c["files"]} file{"s" if c["files"] != 1 else ""} compared between `{self.shown_base}` and `{self.shown_head}` by Konstruct. '
            'Expressions are compared with CTEs and aliases inlined, so formatting and renames do not count.</sub>'
        )
        return '\n'.join(lines) + '\n'


def code_cell(value: Any) -> str:
    """``value`` as a code span in a markdown table cell: on one line, whatever backticks it holds,
    with each ``|`` escaped, as a table reads one even inside a code span."""
    shown = ' '.join(str(value).split())
    run = max((len(m) for m in re.findall(r'`+', shown)), default=0)
    pad = ' ' if shown.startswith('`') or shown.endswith('`') or run else ''
    return f'{"`" * (run + 1)}{pad}{shown}{pad}{"`" * (run + 1)}'.replace('|', '\\|')


def text_cell(value: Any) -> str:
    """``value`` as text in a markdown table cell: on one line, with no HTML or mention it holds
    read as such, and no ``|`` ending the cell."""
    one_line = ' '.join(str(value).split())
    escaped = one_line.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;').replace('@', '&#64;')
    return escaped.replace('|', '\\|')


# Analysis


def _configured(root: Path) -> Config | None:
    """The project's konstruct.toml, as the build read it, for ``[dbt] target`` and ``[dbt]
    vars``; None when it cannot be read, which the build has said."""
    from konstruct.engine.config import ConfigError, read_config

    try:
        return read_config(root)
    except ConfigError:
        return None


def _trusted(found: Config | None) -> bool:
    """Whether the project whose konstruct.toml is ``found`` is trusted, as its build judged it,
    so that a diff or a review reads the files outside it that the build read."""
    from konstruct.engine.trust import is_trusted

    return found is not None and is_trusted(found)


class Context:
    """What comparing versions of a project's files needs: the graph's schema and dialect (and
    each dbt model's own, :func:`~konstruct.inputs.dialect.dialect_of`), and each dbt model's
    manifest entry and Jinja renderer, for the adapter the build rendered it for. ``packages``
    are the dbt packages Konstruct fetched for a project, by its resolved directory, which both
    sides of a model are rendered with; a project not among them reads those in its
    ``dbt_packages/``. Both sides read the project's ``[dbt] vars`` with the vars the graph's
    build was given over them (:func:`konstruct.inputs.dbt.built_vars`), and the macro files
    outside the folder built (a macro path above it, a link out of it) once the project is
    trusted, as the build reads them."""

    def __init__(
        self,
        graph: Graph,
        root: Path,
        packages: Mapping[Path, Sequence[Package]] | None = None,
        user_settings: bool = True,
    ) -> None:
        self.graph = graph
        self.root = root
        self.dialect = graph.meta.get('dialect')
        self.schema = self._schema()
        self.guessed = self.graph.guessed_relations()
        self.manifests: dict[str, dict[str, Any]] = {}
        self.items: dict[str, dict[str, Any]] = {}
        self.renderers: dict[str, Renderer] = {}
        self.projects: dict[str, dbt.DbtProject] = {}
        self.packages = packages or {}
        found = _configured(root)
        self.target = found.dbt_target if found is not None else None
        self.vars = {**(found.dbt_vars if found is not None else {}), **dbt.built_vars(graph)}
        self.rendering = Rendering(graph.meta)
        """The adapter each project without a compiled manifest is rendered for, as the build did."""
        self.dbt: list[tuple[dbt.DbtProject, dict[str, Any] | None]] = []
        """Each dbt project, with dbt's manifest of it, or None where its models are read from its
        files."""
        self.ref: str | None = None
        """The commit whose dbt models this context reads (:meth:`at`); None for the working tree,
        which the graph was built from."""
        self.trees: list[tuple[Path, Path]] = [(root.resolve(), root)]
        """Where the files of the side this context reads are: the folder under the project that
        each is, and the folder its files are read from."""
        # The files outside the folder built (a macro path above it, a link out of it) are read
        # as the build read them: once the project is trusted.
        self.trusted = _trusted(found)
        for project in dbt.find_projects(root):
            project.user_settings = user_settings
            if self.trusted:
                project.read_above()
            try:
                manifest = json.loads(project.manifest_path.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                if project.manifest_path.exists():
                    continue
                # No manifest: the models are read from their files, as the build reads them.
                self.dbt.append((project, None))
                manifest = self._files_manifest(project)
            else:
                self.dbt.append((project, manifest))
            self._read(project, manifest, self.packages.get(project.root.resolve()))

    def _files_manifest(self, project: dbt.DbtProject) -> dict[str, Any]:
        from konstruct.inputs.dbt_commit import files_manifest

        return files_manifest(
            project,
            dbt.kept_files(project, self.trusted),
            target=dbt.target_name(project, self.target),
            packages=self.packages.get(project.root.resolve()),
            vars=self.vars,
            adapter=self.rendering.adapter(project, self.target),
        )

    def _read(
        self, project: dbt.DbtProject, manifest: dict[str, Any], packages: Sequence[Package] | None
    ) -> None:
        """Read the models of ``project`` from ``manifest``, rendered with its macros and
        ``packages`` (else those installed in it)."""
        from konstruct.inputs.jinja import Renderer

        renderer = Renderer(
            project.root,
            manifest,
            macro_paths=project.macro_paths,
            keep=dbt.macro_keep(project, dbt.kept_files(project, self.trusted)),
            target_name=dbt.target_name(project, self.target),
            packages=packages,
            vars=self.vars,
        )
        for node_id, item in manifest.get('nodes', {}).items():
            self.manifests[node_id] = manifest
            self.items[node_id] = item
            self.renderers[node_id] = renderer
            self.projects[node_id] = project

    def at(self, ref: str, stack: contextlib.ExitStack[Any]) -> Context:
        """This context with the dbt models as the commit ``ref`` holds them: each project's files
        at the commit, written to a temporary tree that ``stack`` removes, its manifest made from
        them as the world at a commit is (:func:`~konstruct.inputs.dbt_commit.manifest_at`), and
        its models rendered with the commit's own macros and settings, and the packages installed
        or fetched now, which git does not hold. The schema is the graph's until :func:`diff` gives
        it what the commit's version of a model it compares makes."""
        from konstruct.inputs.dbt_commit import installed_packages, manifest_at, project_at, write_macro_paths

        other = copy.copy(self)
        other.schema = dict(self.schema)
        other.manifests, other.items, other.renderers, other.projects = {}, {}, {}, {}
        other.dbt, other.trees, other.ref = [], [], ref
        top = Path(run_git(self.root, 'rev-parse', '--show-toplevel').strip()).resolve()
        for project, compiled in self.dbt:
            if not project.root.resolve().is_relative_to(top):
                continue  # a project outside the repository has no version at a commit
            there = stack.enter_context(project_at(project, top, ref, _rendered_from))
            if there is None:
                continue
            write_macro_paths(project, there, top, ref, self.trusted)
            other.dbt.append((there, compiled))
            other.trees.append((project.root.resolve(), there.root))
            fetched = self.packages.get(project.root.resolve())
            if compiled is None:
                manifest = self._files_manifest(there)
            else:
                manifest = manifest_at(
                    compiled,
                    None,
                    there,
                    dbt.kept_files(there, self.trusted),
                    packages=installed_packages(project),
                    target=dbt.target_name(there, self.target),
                    fetched=fetched,
                    vars=self.vars,
                ).manifest
            other._read(there, manifest, fetched if fetched is not None else _installed(project, there))
        return other

    def text(self, node: Node) -> str | None:
        """The text of the file ``node`` is read from at this context's side, None where it has
        none."""
        if not node.path:
            return None
        path = (self.root / node.path).resolve()
        for folder, files in sorted(self.trees, key=lambda t: len(t[0].parts), reverse=True):
            if path.is_relative_to(folder):
                found = files / path.relative_to(folder)
                try:
                    return found.read_text(encoding='utf-8') if found.is_file() else None
                except (OSError, UnicodeDecodeError):
                    return None
        return None

    def made(self, relation: str | None, statement: StatementLineage | None) -> None:
        """Take ``relation`` to have the columns ``statement`` gives it at this context's side,
        as the relations downstream of it read it there; the types the graph knows are kept. The
        working tree's columns are the graph's, which this leaves as they are."""
        if self.ref is None or not relation or statement is None or not statement.columns:
            return
        known = {name.lower(): kind for name, kind in self.schema.get(relation, {}).items()}
        columns = {name: known.get(name.lower(), 'UNKNOWN') for name in statement.columns}
        if {name.lower() for name in columns} != set(known):
            self.schema = {**self.schema, relation: columns}
            self.guessed = [r for r in self.guessed if r != relation]

    def _schema(self) -> dict[str, dict[str, str]]:
        schema: dict[str, dict[str, str]] = {}
        for node in self.graph.relations():
            if node.relation:
                columns = {
                    c.name: c.data_type or 'UNKNOWN'
                    for c in self.graph.columns_of(node.id)
                    if not c.attrs.get('nested') and not c.attrs.get('documented_only')
                }
                if columns:
                    schema[node.relation] = columns
        return schema

    def with_columns(self, relation: str, columns: dict[str, str]) -> Context:
        """This context with ``relation`` as having exactly ``columns``, which is how a change to
        a relation's columns is read through the SQL that reads it."""
        other = copy.copy(self)
        other.schema = {**self.schema, relation: dict(columns)}
        other.guessed = [r for r in self.guessed if r != relation]
        return other

    def restricted_to(self, relations: set[str | None]) -> Context:
        """This context with the schema of only these relations."""
        other = copy.copy(self)
        other.schema = {k: v for k, v in self.schema.items() if k in relations}
        other.guessed = [r for r in self.guessed if r in relations]
        return other

    def model_sql(self, node: Node, text: str) -> tuple[str, str | None, str | None]:
        from konstruct.inputs.jinja import render_model

        item = self.items.get(node.id, {})
        manifest = self.manifests.get(node.id, {'nodes': {}, 'sources': {}})
        sql = render_model(text, self.renderers.get(node.id), lambda raw: dbt.render_refs(raw, manifest))
        return sql, item.get('database'), item.get('schema')

    def lineage(
        self,
        sql: str,
        catalog: str | None,
        schema: str | None,
        target: str | None,
        node: Node | None = None,
    ) -> list[StatementLineage]:
        """The lineage of ``sql``, read in the dialect of ``node``, the dbt model it is a version of,
        where one is given, else the graph's."""
        from konstruct.core.sql import analyse
        from konstruct.inputs.dialect import dialect_of

        return analyse(
            sql,
            dialect=self.dialect if node is None else dialect_of(self.graph, node),
            schema=self.schema,
            guessed=self.guessed,
            default_catalog=catalog or self.graph.meta.get('default_catalog'),
            default_db=schema or self.graph.meta.get('default_schema'),
            target=target,
        )


class _Sides:
    """The contexts the two sides of a diff read their dbt models in, each made when it is first
    needed: the base's from its commit's files (:meth:`Context.at`), and the head's from the
    working tree, which the graph was built from, where the head is the working tree or the commit
    checked out in it unchanged, else from its commit's files."""

    def __init__(
        self, context: Context, base: str, head: str | None, stack: contextlib.ExitStack[Any]
    ) -> None:
        self.context = context
        self.commits = (base, head)
        self.stack = stack

    @functools.cached_property
    def base(self) -> Context:
        return self.context.at(self.commits[0], self.stack)

    @functools.cached_property
    def head(self) -> Context:
        head = self.commits[1]
        if head is None or _checked_out(self.context.root, head):
            return self.context
        return self.context.at(head, self.stack)


def _checked_out(root: Path, commit: str) -> bool:
    """Whether the working tree of the project at ``root`` is ``commit``, with no change to a file
    git tracks."""
    return (
        run_git(root, 'rev-parse', 'HEAD', check=False).strip() == commit
        and not run_git(root, 'status', '--porcelain', '--untracked-files=no', '--', '.').strip()
    )


def _rendered_from(project: dbt.DbtProject, settings: frozenset[str]) -> Callable[[str], bool]:
    """Whether a file of ``project`` (a path from its root) is one its models are read and
    rendered from: its settings, the SQL and YAML of its models, snapshots, seeds and macros, the
    CSV of its seeds, whose headers name their columns, and the settings and macros of the packages
    a commit holds installed. Its tests, analyses and other data are not."""
    root = project.root.resolve()
    folders = [
        base.resolve().relative_to(root).as_posix()
        for kind in ('model', 'snapshot', 'seed', 'macro')
        for base in project.paths.get(kind, [])
        if base.resolve().is_relative_to(root)
    ]

    def needed(name: str) -> bool:
        if name in settings:
            return True
        if name.startswith('dbt_packages/'):
            parts = name.split('/')
            return (len(parts) == 3 and parts[2] == 'dbt_project.yml') or (
                len(parts) > 3 and parts[2] == 'macros' and name.endswith('.sql')
            )
        return name.endswith(('.sql', '.yml', '.yaml', '.csv')) and any(
            folder == '.' or name.startswith(folder + '/') for folder in folders
        )

    return needed


def _installed(project: dbt.DbtProject, there: dbt.DbtProject) -> list[Package] | None:
    """The packages installed in ``project``'s ``dbt_packages/`` now, as the renderer reads them
    there, for its version at a commit, where git does not hold them; None where the commit holds
    its own, or none are installed. A package that is a link, or leads outside the project, is not
    read, as the renderer reads none."""
    from konstruct.inputs.packages import Package

    folder = project.root / 'dbt_packages'
    if (there.root / 'dbt_packages').exists() or folder.is_symlink() or not folder.is_dir():
        return None
    root = project.root.resolve()
    return [
        Package(package.name, package, (package / 'macros',), f'dbt_packages/{package.name}')
        for package in sorted(folder.iterdir())
        if package.is_dir() and not package.is_symlink() and package.resolve().is_relative_to(root)
    ]


def _rendered_anew(
    sides: _Sides, files: Mapping[str, str], compared: set[str]
) -> list[tuple[Node, str, str]]:
    """The dbt models whose files the change leaves alone (none of ``compared``) and whose SQL it
    renders otherwise, through a macro, the project's settings or its packages, each with its file's
    text at the base and at the head. Only a project where the change alters one of those is rendered at both sides."""
    from konstruct.inputs.dbt_commit import settings_files

    context = sides.context
    top = Path(run_git(context.root, 'rev-parse', '--show-toplevel').strip()).resolve()
    graph = context.graph
    found = []
    for project, _ in context.dbt:
        root = project.root.resolve()
        macros = [m.resolve() for m in project.macro_paths or [project.root / 'macros']]
        settings = settings_files(project)
        reached = False
        for path in files:
            where = top / path
            if not where.is_relative_to(root):
                continue
            inside = where.relative_to(root).as_posix()
            if (
                inside in settings
                or inside.startswith('dbt_packages/')
                or (inside.endswith('.sql') and any(where.is_relative_to(m) for m in macros))
            ):
                reached = True
                break
        if not reached:
            continue
        for node in graph.relations():
            if (
                node.kind not in ('model', 'snapshot')
                or 'dbt' not in node.origins
                or not node.path
                or node.path in compared
                or not (context.root / node.path).resolve().is_relative_to(root)
                or node.id not in sides.base.items
                or node.id not in sides.head.items
            ):
                continue
            before, after = sides.base.text(node), sides.head.text(node)
            if before is None or after is None:
                continue
            if node.kind == 'snapshot':
                name = str(sides.head.items[node.id].get('name') or node.id.rsplit('.', 1)[-1])
                was, now = _snapshot_block(before, name), _snapshot_block(after, name)
                if was is None or now is None:
                    continue
            else:
                was, now = before, after
            old, new = sides.base.model_sql(node, was)[0], sides.head.model_sql(node, now)[0]
            if old != new and _tokens(old, context.dialect) != _tokens(new, context.dialect):
                found.append((node, before, after))
    return found


def _tokens(sql: str, dialect: Any) -> list[tuple[Any, str]] | str:
    """The tokens of ``sql`` in ``dialect``, which two renders that differ only in whitespace and
    comments share; the text itself where it does not tokenise."""
    from sqlglot.dialects.dialect import Dialect
    from sqlglot.errors import SqlglotError

    try:
        tokens = Dialect.get_or_raise(dialect if isinstance(dialect, str) else None).tokenize(sql)
    except (SqlglotError, ValueError):
        return sql
    return [(token.token_type, token.text) for token in tokens]


def _depths(graph: Graph) -> dict[str, int]:
    """How far each relation is from the relations nothing feeds, by the graph's ``feeds`` edges:
    each comes after every one upstream of it. A cycle is cut where it is met."""
    depth: dict[str, int] = {}
    for start in graph.relations():
        if start.id in depth:
            continue
        stack = [(start.id, False)]
        visiting: set[str] = set()
        while stack:
            node_id, ready = stack.pop()
            if ready:
                visiting.discard(node_id)
                depth[node_id] = 1 + max(
                    (depth.get(e.source, 0) for e in graph.in_edges(node_id, 'feeds')), default=-1
                )
                continue
            if node_id in depth or node_id in visiting:
                continue
            visiting.add(node_id)
            stack.append((node_id, True))
            stack += [(e.source, False) for e in graph.in_edges(node_id, 'feeds') if e.source not in depth]
    return depth


def diff(
    graph: Graph,
    root: Path,
    *,
    base: str | None = None,
    head: str | None = None,
    packages: Mapping[Path, Sequence[Package]] | None = None,
    user_settings: bool = True,
) -> Diff:
    """Compare ``base`` (default: the merge base with main) with ``head`` (default: the working
    tree), rendering dbt models with ``packages`` where a project has them, and without the
    user's own dbt settings where ``user_settings`` is false (:class:`Context`)."""
    repository = Path(run_git(root, 'rev-parse', '--show-toplevel').strip())
    given_base, given_head = base, head
    base, base_dated = _resolve(root, base) if base else (default_base(root), False)
    head, head_dated = _resolve(root, head) if head else (None, False)
    files = changed_files(root, base, head)
    result = Diff(
        base=given_base or base,
        head=given_head or 'working tree',
        files=files,
        base_commit=base if base_dated else None,
        head_commit=head if head_dated else None,
    )
    context = Context(graph, root, packages, user_settings)
    prefix = root.resolve().relative_to(repository.resolve())
    by_path: dict[str, list[Node]] = {}
    for node in graph.nodes.values():
        if node.path:
            by_path.setdefault(node.path, []).append(node)
        sql_path = node.attrs.get('sql_path')
        if sql_path:
            by_path.setdefault(str(sql_path), []).append(node)
    covered = _compare_data_files(context, result, repository, prefix, base, head, files)
    # The packages installed in a project are not compared, wherever dbt installs them.
    installs = [i.resolve() for p in dbt.find_projects(root) for i in p.installs]
    top = repository.resolve()
    # The models and SQL files are compared once every file is seen, upstream first, so that each
    # side reads what is downstream against the columns its own version of what is upstream makes.
    compared: list[tuple[str, Node | None, str | None, str | None]] = []
    for path in sorted(files):
        relative = Path(path)
        if set(relative.parts) & dbt.SKIP_DIRS or any((top / relative).is_relative_to(i) for i in installs):
            continue
        try:
            in_project = str(relative.relative_to(prefix)) if str(prefix) != '.' else path
        except ValueError:
            continue
        before = file_at(repository, base, path)
        after = file_at(repository, head, path)
        nodes = by_path.get(in_project, [])
        models = [n for n in nodes if n.kind in ('model', 'snapshot') and 'dbt' in n.origins]
        if in_project in covered:
            continue
        if models:
            compared += [(in_project, model, before, after) for model in models]
        elif in_project.endswith('.sql') and (nodes or before or after):
            compared.append((in_project, None, before, after))
        elif Path(in_project).name in DEFINITION_FILES and (before or after):
            definitions_change = compare_definitions(in_project, before, after)
            if definitions_change.changed_any or definitions_change.approved_changed:
                result.definitions.append(definitions_change)
        elif in_project.endswith(('.yml', '.yaml')) and (before or after):
            yaml_change = compare_yaml(in_project, before, after)
            if yaml_change.changed or yaml_change.note:
                result.yaml.append(yaml_change)
        elif in_project.endswith('.py') and (
            'DAG' in (before or '') + (after or '') or '@dag' in (before or '') + (after or '')
        ):
            result.dags.extend(_compare_dag_file(context, repository / path, in_project, before, after))
        else:
            result.other.append(in_project)
    with contextlib.ExitStack() as stack:
        sides = _Sides(context, base, head, stack)
        rendered = _rendered_anew(sides, files, {path for path, *_ in compared})
        compared += [(model.path or '', model, was, now) for model, was, now in rendered]
        depth = _depths(graph)

        def upstream_first(item: tuple[int, tuple[str, Node | None, str | None, str | None]]) -> int:
            where, unit = item[1][0], item[1][1]
            found = [depth.get(n.id, 0) for n in ([unit] if unit is not None else by_path.get(where, []))]
            return min(found, default=0)

        made: list[tuple[str, int, int, RelationChange]] = []
        for at, (where, unit, was, now) in sorted(enumerate(compared), key=upstream_first):
            if unit is not None:
                made.append((where, at, 0, compare_model(sides.head, unit, where, was, now, sides.base)))
            else:
                changes = compare_sql_file(sides.head, where, was, now, sides.base)
                made += [(where, at, i, change) for i, change in enumerate(changes)]
    # A model reached only through a macro is listed where it changed, or could not be read.
    reached = {model.id for model, *_ in rendered}
    result.relations += [
        change
        for _, _, _, change in sorted(made, key=lambda m: m[:3])
        if change.node_id not in reached or change.changed or change.unread
    ]
    touched = [n for p in files for n in by_path.get(project_path(p, prefix), [])]
    touched += [graph.nodes[r.node_id] for r in result.relations if r.node_id in reached]
    result.selection = select_for(graph, result, touched)
    result.paths = sorted({project_path(p, prefix) for p in files} - {''})
    return result


def rendered_now(graph: Graph, root: Path, node_ids: Iterable[str]) -> dict[str, str | None]:
    """The SQL of each of these dbt models as its files read now, rendered without dbt as
    :func:`diff` renders it, where the model's file or a macro it calls is no longer what the
    manifest compiled: an edit dbt has not compiled yet, as when the gate runs without dbt. None
    for a model whose file is gone."""
    context = Context(graph, root)
    macros: dict[Path, str | None] = {}

    def text_of(path: Path) -> str | None:
        if path not in macros:
            try:
                macros[path] = path.read_text(encoding='utf-8')
            except (OSError, UnicodeDecodeError):
                macros[path] = None
        return macros[path]

    found: dict[str, str | None] = {}
    for node_id in node_ids:
        node, item = graph.nodes.get(node_id), context.items.get(node_id)
        if node is None or item is None or not node.path or 'raw_code' not in item:
            continue
        project, manifest = context.projects[node_id], context.manifests[node_id]
        file = root / node.path
        if not file.is_file():
            # dbt names a model by its file, uniquely in a project: moved, it is found by name.
            moved = [
                f
                for f in project.root.rglob(file.name)
                if not set(f.relative_to(project.root).parts) & dbt.SKIP_DIRS
            ]
            if len(moved) != 1:
                found[node_id] = None
                continue
            file = moved[0]
        text = text_of(file)
        if text is None:
            continue
        stale = text != item['raw_code'] or any(
            (written := text_of(path)) is not None and str(macro.get('macro_sql') or '') not in written
            for macro, path in dbt.macros_of(project.root, manifest, item)
        )
        if stale:
            found[node_id] = context.model_sql(node, text)[0]
    return found


def removed_tests(graph: Graph, change: Diff) -> set[str]:
    """The graph's tests that the change's dbt YAML no longer declares: a graph built from a
    manifest dbt has not regenerated still holds them. A test is matched by what it tests (a
    model, or a source's table, and the column) and its name without its package
    (``dbt_utils.unique_combination_of_columns`` is ``unique_combination_of_columns``)."""
    removed: set[str] = set()
    for yaml_change in change.yaml:
        for entry in yaml_change.tests_removed:
            owner, _, test = entry.partition(': ')
            source = owner.startswith('source ')
            parts = owner.removeprefix('source ').split('.')
            relation, column = (parts[:2], parts[2:]) if source else (parts[:1], parts[1:])
            kind = test.split(' (', 1)[0].rsplit('.', 1)[-1]
            for node in graph.nodes.values():
                if node.kind != 'test' or str(node.attrs.get('test') or '') != kind:
                    continue
                if str(node.attrs.get('column') or '').lower() != '.'.join(column).lower():
                    continue
                if any(
                    _tests_relation(graph, e.target, relation, source)
                    for e in graph.out_edges(node.id, 'tests')
                ):
                    removed.add(node.id)
    return removed


def _tests_relation(graph: Graph, target_id: str, relation: list[str], source: bool) -> bool:
    """Whether a test's edge reaches ``relation``: a model's name, or a source's name and table."""
    target = graph.nodes.get(target_id)
    parent = graph.parent_of(target) if target is not None and target.kind == 'column' else target
    if parent is None or parent.name.lower() != relation[-1].lower():
        return False
    if not source:
        return parent.kind != 'source'
    return (
        parent.kind == 'source' and str(parent.attrs.get('source_name') or '').lower() == relation[0].lower()
    )


def project_path(path: str, prefix: Path) -> str:
    """``path``, relative to a repository, relative to the project at ``prefix`` in it, or empty
    when it is outside the project."""
    if str(prefix) == '.':
        return path
    try:
        return str(Path(path).relative_to(prefix))
    except ValueError:
        return ''


def select_for(graph: Graph, result: Diff, touched_nodes: list[Node]) -> Selection:
    """Column-aware dbt selection: the changed models, the models whose columns, joins or filters
    are downstream of a changed column (or of changed row logic), and the tests on any of them."""

    def is_dbt(node: Node | None) -> bool:
        return node is not None and 'dbt' in node.origins and node.kind in ('model', 'snapshot', 'seed')

    def name(node: Node) -> str:
        return str(node.attrs.get('dbt_name') or node.name)

    modified = {n.id for n in touched_nodes if is_dbt(n)}
    downstream = dbt.downstream_of(graph, modified)
    everything = [graph.nodes[i] for i in modified | downstream if i in graph.nodes]
    selection = Selection(modified_plus=sorted(name(n) for n in everything if is_dbt(n)))
    models: set[str] = set()
    tests: set[str] = set()

    def take(steps: list[Any]) -> None:
        for step in steps:
            node = step.node
            if node.kind == 'test':
                tests.add(node.id)
            elif node.kind == 'column':
                parent = graph.parent_of(node)
                if parent is not None and is_dbt(parent):
                    models.add(parent.id)
                tests.update(e.source for e in graph.in_edges(node.id, 'tests'))
            elif is_dbt(node):
                models.add(node.id)

    for relation in result.relations:
        node = graph.nodes.get(relation.node_id or '')
        if node is None or not is_dbt(node) or relation.status == 'removed':
            continue
        # A model that could not be read may have changed anything, so it and what reads it build.
        rows_changed = bool(relation.conditions_added or relation.conditions_removed or relation.unread)
        if rows_changed:
            models.add(node.id)
            take(graph.impact(node))
        for change in relation.columns:
            models.add(node.id)
            column = graph.column(node.id, change.column)
            if column is not None and change.change != 'added':
                take(graph.impact(column))
        if relation.columns or rows_changed:
            tests.update(e.source for e in graph.in_edges(node.id, 'tests'))
    selection.models = sorted(name(graph.nodes[i]) for i in models)
    selection.tests = sorted(graph.nodes[i].name for i in tests if i in graph.nodes)
    return selection


def _status(before: str | None, after: str | None) -> str:
    if before is None:
        return 'added'
    if after is None:
        return 'removed'
    return 'modified'


def compare_model(
    context: Context,
    node: Node,
    path: str,
    before: str | None,
    after: str | None,
    base: Context | None = None,
) -> RelationChange:
    """How the dbt model ``node`` changed between two versions of its file, column by column, the
    version ``before`` read in ``base`` (the base's macros and upstream columns) where it is given,
    else in ``context`` as the head is. A snapshot is its own block of the file, which may hold
    others."""
    from konstruct.core.sql import LINEAGE_FAILED

    if node.kind == 'snapshot':
        name = str(context.items.get(node.id, {}).get('name') or node.id.rsplit('.', 1)[-1])
        before, after = _snapshot_block(before, name), _snapshot_block(after, name)
    change = RelationChange(
        path=path,
        label=context.graph.label(node),
        kind=node.kind,
        status=_status(before, after),
        node_id=node.id,
        read=bool(context.graph.out_edges(node.id, 'feeds')),
    )
    statements = {}
    for side, text, reading in (('before', before, base or context), ('after', after, context)):
        if text is None:
            continue
        sql, catalog, schema = reading.model_sql(node, text)
        selects = [
            s
            for s in reading.lineage(sql, catalog, schema, node.relation, node)
            if s.kind in ('select', 'unparsed')
        ]
        # A query that parses is compared, whatever it warns of (a star it cannot expand): only
        # SQL that does not parse, holds no query, or whose columns could not be traced at all,
        # leaves the model's columns unknown.
        failed = [
            e
            for s in selects[-1:]
            if s.kind == 'select' and not s.expressions
            for e in s.errors
            if e.startswith(LINEAGE_FAILED)
        ]
        if selects and selects[-1].kind == 'select' and not failed:
            statements[side] = selects[-1]
            continue
        reason = (
            failed[0]
            if failed
            else selects[-1].errors[0]
            if selects and selects[-1].errors
            else 'it holds no query'
        )
        change.note = f'could not compare the {side} version: {reason}'
        change.unread['base' if side == 'before' else 'head'] = reason
    change.before = statements.get('before')
    if base is not None:
        base.made(node.relation, change.before)
        context.made(node.relation, statements.get('after'))
    if change.unread:
        # A version that cannot be read has unknown columns, not none: nothing is removed or added.
        return change
    _compare_statements(
        context, change, node, statements.get('before'), statements.get('after'), before, after
    )
    return change


def _snapshot_block(text: str | None, name: str) -> str | None:
    """The SQL of the ``{% snapshot name %}`` block of a snapshot file's ``text``, its body as dbt
    renders it; None where the file has blocks but not that one, and the whole text where it has
    none."""
    from konstruct.inputs.dbt_commit import _snapshots

    if text is None:
        return None
    blocks = _snapshots(text)
    if not blocks:
        return text
    return next((body for found, body in blocks if found == name), None)


def compare_sql_file(
    context: Context, path: str, before: str | None, after: str | None, base: Context | None = None
) -> list[RelationChange]:
    """How each relation a SQL file builds changed between two versions of the file, ``before``
    read in ``base`` (the base's upstream columns) where it is given, else in ``context``. A version
    that does not parse, or a statement whose column lineage failed, is a relation that could not
    be read at that side: its columns are unknown, never removed or unchanged."""
    from konstruct.core.sql import LINEAGE_FAILED, strip_templating

    sides: dict[str, dict[str, StatementLineage]] = {'before': {}, 'after': {}}
    # Why each relation, or the whole file (under None), could not be read at a side.
    unread: dict[str, dict[str | None, str]] = {'before': {}, 'after': {}}
    for side, text, reading in (('before', before, base or context), ('after', after, context)):
        if text is None:
            continue
        for statement in reading.lineage(strip_templating(text), None, None, None):
            failed = [e for e in statement.errors if e.startswith(LINEAGE_FAILED)]
            if statement.kind == 'unparsed':
                unread[side][None] = statement.errors[0] if statement.errors else 'it does not parse'
            elif statement.target and failed:
                unread[side][statement.target] = failed[0]
            elif statement.target and statement.columns:
                sides[side][statement.target] = statement
    named = {t for side in unread.values() for t in side if t is not None}
    changes = []
    for target in sorted(set(sides['before']) | set(sides['after']) | named):
        node = context.graph.node_for_relation(target)
        label = context.graph.label(node) if node else target.rsplit('.', 1)[-1]
        old, new = sides['before'].get(target), sides['after'].get(target)
        change = RelationChange(
            path=path,
            label=label,
            kind=node.kind if node else 'table',
            status='added' if old is None else 'removed' if new is None else 'modified',
            node_id=node.id if node else None,
            read=bool(node is not None and context.graph.out_edges(node.id, 'feeds')),
        )
        for side, name in (('before', 'base'), ('after', 'head')):
            reason = unread[side].get(target) or unread[side].get(None)
            if reason is not None:
                change.unread[name] = reason
                change.note = f'could not compare the {side} version: {reason}'
        if change.unread:
            change.status = 'modified'
            changes.append(change)
            continue
        if base is not None:
            base.made(target, old)
            context.made(target, new)
        _compare_statements(context, change, node, old, new, before if old else None, after if new else None)
        changes.append(change)
    return changes


def _compare_data_files(
    context: Context,
    result: Diff,
    repository: Path,
    prefix: Path,
    base: str,
    head: str | None,
    files: dict[str, str],
) -> set[str]:
    """Add to ``result`` how the columns of each ``file`` relation of the graph changed, for the
    relations that a changed file is one of the files of, and return those changed files (as
    paths from the project's root), which the result accounts for.

    A relation of files has the columns of the first file its path matches, so a file that is
    deleted, or one added that sorts before the others, changes them as an edit of the first does:
    each side's columns are those of the first file that side holds, read as a build reads it."""
    from konstruct._core import TrackedFiles
    from konstruct.core.sql import is_local_path

    changed = {
        relative
        for path in files
        if not set(Path(path).parts) & dbt.SKIP_DIRS and (relative := project_path(path, prefix))
    }
    nodes = sorted(
        (
            n
            for n in context.graph.nodes.values()
            if n.kind == 'file' and n.attrs.get('format') in _DATA_EXTENSIONS
        ),
        key=lambda n: n.id,
    )
    if not changed or not nodes:
        return set()
    moved = TrackedFiles(sorted(changed))
    sides: dict[str | None, DataFilesAt] = {}

    def side(ref: str | None) -> DataFilesAt:
        if ref not in sides:
            sides[ref] = DataFilesAt(repository, context.root, ref)
        return sides[ref]

    covered: set[str] = set()
    for node in nodes:
        fmt = str(node.attrs['format'])
        paths = [p for p in node.attrs.get('paths') or [] if is_local_path(p)]
        touched = {
            name
            for path in paths
            for name in moved.matching(path)
            if name.lower().endswith(_DATA_EXTENSIONS[fmt])
        }
        if not touched:
            continue
        covered |= touched
        was_there, was = side(base).columns(paths, fmt)
        is_there, now = side(head).columns(paths, fmt)
        if was_there or is_there:
            result.relations.append(
                compare_data_file(
                    context, node, ', '.join(sorted(touched)), (was_there, was), (is_there, now)
                )
            )
    return covered


def compare_data_file(
    context: Context,
    node: Node,
    path: str,
    before: tuple[bool, list[tuple[str, str]] | None],
    after: tuple[bool, list[tuple[str, str]] | None],
) -> RelationChange:
    """How the columns of a ``file`` relation changed, from each side's own first file (whether
    there is one, and its columns, None where it cannot be read): a column gone, one added, one
    whose type changed. A column that is gone breaks the relations that read it, directly or
    through a relation that passes every column on (``select *``)."""
    change = RelationChange(
        path=path,
        label=context.graph.label(node),
        kind=node.kind,
        status='added' if not before[0] else 'removed' if not after[0] else 'modified',
        node_id=node.id,
    )
    if (before[0] and before[1] is None) or (after[0] and after[1] is None):
        change.note = 'the columns of the file could not be read at one side'
        if after[0] and after[1] is not None:
            # What the base held is not known, but a model that reads a column the head's file
            # lacks is broken whatever it was.
            for column, readers in _readers_of_absent(context, node, dict(after[1])).items():
                entry = ColumnChange(column, 'removed')
                entry.breaks = sorted(readers)
                change.columns.append(entry)
        return change
    was, now = dict(before[1] or []), dict(after[1] or [])
    lost = [c for c in was if c not in now]
    broken = _broken_readers(context, node, now, lost)
    for column in [*now, *lost]:
        if column not in was:
            change.columns.append(ColumnChange(column, 'added', after=now[column] or None))
        elif column not in now:
            entry = ColumnChange(column, 'removed', before=was[column] or None)
            entry.breaks = sorted(broken[column])
            entry.impact = _walk(context.graph, node, column)
            change.columns.append(entry)
        elif was[column] != now[column]:
            entry = ColumnChange(column, 'changed', before=was[column] or None, after=now[column] or None)
            entry.impact = _walk(context.graph, node, column)
            change.columns.append(entry)
    return change


def _readers_of_absent(context: Context, node: Node, columns: dict[str, str]) -> dict[str, set[str]]:
    """The relations whose current SQL reads a column of ``node`` that is not among ``columns``
    (its columns now), by that column."""
    now = context.with_columns(node.relation or '', columns)
    have = {c.lower() for c in columns}
    found: dict[str, set[str]] = {}
    for consumer in _consumers(context.graph, node):
        for relation, column in _uses(_statements(now, consumer)):
            if relation == node.relation and column.lower() not in have:
                found.setdefault(column, set()).add(context.graph.label(consumer))
    return found


def _broken_readers(
    context: Context, node: Node, columns: dict[str, str], lost: list[str]
) -> dict[str, set[str]]:
    """For each of the ``lost`` columns of ``node`` (whose columns now are ``columns``), the
    relations whose current SQL reads it and no longer finds it: those that read it, and those that
    read it from a relation that used to pass it on (``select *``) and now does not, which no
    longer has it. Each relation's SQL is read twice, once with the relations upstream of it as
    they are now and once as they were, so what it passes on is what differs, however many columns
    are lost. A relation reached again with other lost columns (two paths meet in a join) is
    followed again for those."""
    broken: dict[str, set[str]] = {column: set() for column in lost}
    handled: dict[str, dict[str, set[str]]] = {}
    work = [(node, columns, {column: {column} for column in lost})]
    while work:
        at, head_columns, carries = work.pop()
        done = handled.setdefault(at.id, {})
        fresh = {c: new for c, origins in carries.items() if (new := origins - done.get(c, set()))}
        if not fresh or not at.relation:
            continue
        for column, origins in fresh.items():
            done.setdefault(column, set()).update(origins)
        now = context.with_columns(at.relation, head_columns)
        was = context.with_columns(at.relation, {**head_columns, **dict.fromkeys(fresh, 'UNKNOWN')})
        consumers = {c.id: c for column in fresh for c in _consumers(context.graph, at, column)}
        for consumer in consumers.values():
            after = _statements(now, consumer)
            uses = _uses(after)
            for column, origins in fresh.items():
                if (at.relation, column) in uses:
                    for origin in origins:
                        broken[origin].add(context.graph.label(consumer))
            outputs = {name.lower(): name for st in after for name in st.columns}
            passed: dict[str, set[str]] = {}
            for st in _statements(was, consumer):
                for name, sources in st.columns.items():
                    if name.lower() in outputs:
                        continue
                    for source in sources:
                        column = source.column.split('.')[0]
                        if source.relation == at.relation and column in fresh:
                            passed.setdefault(name, set()).update(fresh[column])
            if passed:
                work.append((consumer, dict.fromkeys(outputs.values(), 'UNKNOWN'), passed))
    return broken


def _compare_statements(
    context: Context,
    change: RelationChange,
    node: Node | None,
    old: StatementLineage | None,
    new: StatementLineage | None,
    before: str | None,
    after: str | None,
) -> None:
    graph = context.graph
    old_columns = old.expressions if old else {}
    new_columns = new.expressions if new else {}
    for column in sorted(
        set(old_columns) | set(new_columns),
        key=lambda c: (list(new_columns).index(c) if c in new_columns else 10**6, c),
    ):
        if column not in old_columns:
            change.columns.append(ColumnChange(column, 'added', after=new_columns[column]))
        elif column not in new_columns:
            entry = ColumnChange(column, 'removed', before=old_columns[column])
            if node is not None:
                entry.breaks = _still_read(context, node, column)
                entry.impact = _walk(graph, node, column)
            change.columns.append(entry)
        elif old_columns[column] != new_columns[column]:
            entry = ColumnChange(column, 'changed', before=old_columns[column], after=new_columns[column])
            if node is not None:
                entry.impact = _walk(graph, node, column)
            change.columns.append(entry)
    if old is not None and new is not None:
        # Compared in one form however each is written: ``a = b`` is ``b = a``.
        from konstruct.core.sql import canonical_condition
        from konstruct.inputs.dialect import dialect_of

        dialect = dialect_of(graph, node)
        was = {canonical_condition(c, dialect): c for c in old.conditions}
        now = {canonical_condition(c, dialect): c for c in new.conditions}
        change.conditions_added = sorted(now[k] for k in set(now) - set(was))
        change.conditions_removed = sorted(was[k] for k in set(was) - set(now))
        if (change.conditions_added or change.conditions_removed) and node is not None:
            change.rows_impact = impact(graph, node.id).to_dict()
    if change.status == 'removed' and node is not None:
        change.rows_impact = impact(graph, node.id).to_dict()


def _walk(graph: Graph, node: Node, column: str) -> dict[str, Any] | None:
    target = graph.column(node.id, column)
    if target is None:
        return None
    walk: Walk = impact(graph, target.id)
    return walk.to_dict()


def _consumers(graph: Graph, node: Node, column: str | None = None) -> list[Node]:
    """The relations that read ``node``, or its ``column``, by the graph's edges."""
    consumers = {e.target for e in graph.out_edges(node.id, 'feeds')}
    target = graph.column(node.id, column) if column else None
    if target is not None:
        consumers |= {e.source.split('#')[0] for e in graph.in_edges(target.id, 'derived_from')}
        consumers |= {e.target for e in graph.out_edges(target.id, 'feeds')}
    found = (graph.nodes.get(i) for i in sorted(consumers))
    return [n for n in found if n is not None and n.kind in RELATION_KINDS]


def _statements(context: Context, consumer: Node) -> list[StatementLineage]:
    """What the current SQL of ``consumer`` builds, as the context's schema reads it; none where
    its file is gone."""
    from konstruct.core.sql import strip_templating

    graph = context.graph
    current = (
        (context.root / consumer.path) if consumer.path else defining_sql_file(graph, consumer, context.root)
    )
    if current is None or not current.is_file():
        return []
    # Only the relations it reads are the schema it needs, and a schema of the whole project
    # costs every analysis its size.
    reads = {n.relation for e in graph.in_edges(consumer.id, 'feeds') if (n := graph.nodes.get(e.source))}
    context = context.restricted_to(reads | {consumer.relation})
    text = current.read_text(encoding='utf-8')
    if 'dbt' in consumer.origins:
        sql, catalog, schema = context.model_sql(consumer, text)
        return context.lineage(sql, catalog, schema, consumer.relation, consumer)
    return [
        s for s in context.lineage(strip_templating(text), None, None, None) if s.target == consumer.relation
    ]


def _uses(statements: list[StatementLineage]) -> set[tuple[str, str]]:
    """The relations and columns (the part before a nested field) that the statements read: those
    their outputs come from, those that decide their rows, and any other their SQL names, as a
    column a CTE selects and nothing after it reads."""
    uses: set[tuple[str, str]] = set()
    for statement in statements:
        uses |= {
            (s.relation, s.column.split('.')[0]) for sources in statement.columns.values() for s in sources
        }
        for relation, name in [*statement.references, *statement.columns_read]:
            uses.add((relation, name.split('.')[0]))
    return uses


def _still_read(context: Context, node: Node, column: str) -> list[str]:
    """Downstream models and SQL-built tables whose current SQL still reads ``node.column``."""
    graph = context.graph
    return [
        graph.label(consumer)
        for consumer in _consumers(graph, node, column)
        if (node.relation, column) in _uses(_statements(context, consumer))
    ]


def _compare_dag_file(
    context: Context, path: Path, rel: str, before: str | None, after: str | None
) -> list[DagChange]:
    def parse(text: str | None) -> dict[str, airflow.DagInfo]:
        if text is None:
            return {}
        try:
            return {d.dag_id: d for d in airflow.parse_source(path, text)}
        except SyntaxError:
            return {}

    old, new = parse(before), parse(after)
    changes = []
    for dag_id in sorted(set(old) | set(new)):
        a, b = old.get(dag_id), new.get(dag_id)
        change = DagChange(
            path=rel, dag=dag_id, status='added' if a is None else 'removed' if b is None else 'modified'
        )
        old_tasks = a.tasks if a else {}
        new_tasks = b.tasks if b else {}
        change.tasks_added = sorted(set(new_tasks) - set(old_tasks))
        change.tasks_removed = sorted(set(old_tasks) - set(new_tasks))
        old_deps = {f'{u} >> {d}' for u, d in (a.dependencies if a else [])}
        new_deps = {f'{u} >> {d}' for u, d in (b.dependencies if b else [])}
        change.dependencies_added = sorted(new_deps - old_deps)
        change.dependencies_removed = sorted(old_deps - new_deps)
        for task_id in sorted(set(old_tasks) & set(new_tasks)):
            ran = _runs(context.graph, old_tasks[task_id])
            runs = _runs(context.graph, new_tasks[task_id])
            if ran != runs:
                added, removed = sorted(runs - ran), sorted(ran - runs)
                detail = '; '.join(
                    part
                    for part in (
                        f'now also runs {", ".join(added)}' if added else '',
                        f'no longer runs {", ".join(removed)}' if removed else '',
                    )
                    if part
                )
                change.runs_changed.append(f'task `{task_id}`: {detail}')
            if (old_tasks[task_id].sql or '').strip() != (new_tasks[task_id].sql or '').strip():
                change.sql_changed.append(f'task `{task_id}`: SQL changed')
        if (
            any(
                (
                    change.tasks_added,
                    change.tasks_removed,
                    change.dependencies_added,
                    change.dependencies_removed,
                    change.runs_changed,
                    change.sql_changed,
                )
            )
            or change.status != 'modified'
        ):
            changes.append(change)
    return changes


def _runs(graph: Graph, task: airflow.TaskInfo) -> set[str]:
    selected: set[str] = set()
    for invocation in task.dbt:
        nodes = dbt.select_nodes(graph, invocation.selectors, invocation.excludes)
        kinds = {'seed': {'seed'}, 'snapshot': {'snapshot'}, 'run': {'model'}}.get(invocation.command)
        selected |= {graph.label(n) for n in nodes if kinds is None or n.kind in kinds}
    return selected

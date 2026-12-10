"""``konstruct redefine``: change what a business term means once, and have every tool follow.

A term is bound to columns, and the same quantity is also computed, under other names, in other
tools. Given the term and its new meaning (a new filter, ``where``, or a new formula,
``formula``) this module

* finds every implementation of the term's current definition: a column bound to the term and
  every column or LookML measure whose formula is the term's by the identity test
  (:mod:`konstruct.analysis.identity`), with the conditions its rows run under folded into it, so
  that ``COUNT(DISTINCT x) ... WHERE p`` and ``COUNT(DISTINCT CASE WHEN p THEN x END)`` are one;
* locates, in the file that holds each, the condition or the expression to change (the sites the
  Rust core reads, ``konstruct._core.redefine_sites``), as a span of bytes, and plans a text
  edit at that span; whatever else the file holds, Jinja included, is not touched;
* builds the project before and after the edits, in a temporary copy, and proves that each
  rewritten implementation now computes the new definition (the identity test again, against
  a definition made from the old one independently of the text edit) and that no column that does
  not depend on a rewritten one has changed;
* writes the certificate (the Rust core) and, on request, the unified diff or the edited files.

The columns searched are the aggregates of the graph; the LookML measures (``sql:``, ``${field}``
references to the view's own fields, and ``filters:``) and the Power BI measures (a bare aggregate
or a ``CALCULATE`` of one) are read as SQL. A Power BI measure is found and reported with the filter
that would replace its own, and is never edited: DAX differs from SQL in blanks, case and filter
context, and a proof made by reading our own DAX back as SQL could not see that. What cannot be rewritten exactly is
reported where it is, with its file and line, and is left alone: a condition built with Jinja, one
that appears in several places in a file or in another select than its aggregate, a ``WHERE`` that
also filters columns that are not the term. A measure that is found and cannot be read is listed
in the certificate's ``searched`` with the inputs, and what is not searched at all is named there.
No file outside the project, and none reached through a link, is read or written.
"""

from __future__ import annotations

import functools
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

import sqlglot
from sqlglot import TokenType, exp
from sqlglot.dialects.dialect import Dialect
from sqlglot.tokens import Tokenizer

from konstruct import _core
from konstruct.analysis.identity import Formulas, _Emitter, column_fingerprints
from konstruct.analysis.query import QueryError
from konstruct.core.graph import Graph, Node
from konstruct.core.sql import PARSE_ERRORS

_TABLE = '${TABLE}.'
_IGNORED = shutil.ignore_patterns(
    '.git',
    'konstruct-out',
    'node_modules',
    '.venv',
    'venv',
    'target',
    '__pycache__',
    'dbt_packages',
    '*.duckdb',
    '*.duckdb.wal',
)
_NOT_SEARCHED = (
    'notebooks and Spark code',
    'dbt macros',
    'a condition applied in a model before the one that holds the aggregate',
    'a formula that is not an aggregate, or keeps NULL rows',
    'SQL files that no task, model or dbt project reads',
    "a LookML explore's sql_always_where and always_filter",
    'any tool that keeps no formula in the graph',
)
_MAX_FILE = 8 << 20
"""The most bytes of a file that is read for a redefinition; a larger one is reported, not read."""
# The aggregates that skip NULL rows, so that a condition on the rows can be written into the
# aggregate as ``CASE WHEN condition THEN x END`` and mean the same. ``ARRAY_AGG`` keeps them.
_SKIPS_NULLS = (
    exp.Sum,
    exp.Count,
    exp.Min,
    exp.Max,
    exp.Avg,
    exp.Stddev,
    exp.StddevPop,
    exp.StddevSamp,
    exp.Variance,
    exp.VariancePop,
    exp.ApproxDistinct,
)
_HOW = {'binding': 'binding', 'meaning': 'meaning', 'both': 'binding and meaning'}


class _Unread(Exception):
    """A measure that cannot be turned into SQL exactly; its message says why."""


class RedefineError(QueryError):
    """A redefinition that cannot be planned: the term is unknown, or the change is not a change."""


def _normal(name: str) -> str:
    return re.sub(r'[^a-z0-9]', '', name.lower())


def _parse(text: str, dialect: Any) -> exp.Expr | None:
    try:
        return sqlglot.parse_one(text.replace(_TABLE, ''), read=dialect)
    except PARSE_ERRORS:
        return None


def _bare(tree: exp.Expr) -> exp.Expr:
    """The expression with each column reduced to its own name, in lower case: a column's table
    is how a file spells it (an alias, a qualified name), not what it computes."""

    def reduce(node: exp.Expr) -> exp.Expr:
        if isinstance(node, exp.Column):
            return exp.column(node.name.lower())
        return node

    return tree.copy().transform(reduce)


def _conjuncts(tree: exp.Expr) -> list[exp.Expr]:
    while isinstance(tree, exp.Paren) and isinstance(tree.this, exp.And):
        tree = tree.this
    if isinstance(tree, exp.And):
        return _conjuncts(tree.left) + _conjuncts(tree.right)
    return [tree]


def _guards_of(agg: exp.Expr) -> list[exp.Expr]:
    """The conditions a formula holds inside its own aggregates, as ``CASE WHEN`` guards."""
    found: list[exp.Expr] = []
    for case in agg.find_all(exp.Case):
        for branch in case.args.get('ifs') or []:
            found += _conjuncts(branch.this)
    return found


def _unfoldable(agg: exp.Expr) -> str | None:
    """Why the conditions of a formula's rows cannot be written into it, or None when they can."""
    aggregates = list(agg.find_all(exp.AggFunc))
    if not aggregates:
        return (
            'its formula is not an aggregate, and only an aggregate has rows whose conditions can be proved'
        )
    keeping = sorted({node.sql_name() for node in aggregates if not isinstance(node, _SKIPS_NULLS)})
    if keeping:
        return (
            f'its formula uses {", ".join(keeping)}, which keeps NULL rows, so a condition on the rows '
            'is not the same as a condition inside it'
        )
    return None


def _fold(agg: exp.Expr, guards: Sequence[exp.Expr]) -> exp.Expr:
    """``agg`` with the conditions of the rows it aggregates written into each aggregate."""
    if not guards:
        return agg
    # A condition is written into an aggregate only. Without one it would be dropped and the
    # formula would read the same under every condition, which no proof could tell apart.
    assert agg.find(exp.AggFunc) is not None, 'a formula without an aggregate cannot be folded'
    condition = functools.reduce(lambda a, b: exp.and_(a, b), [g.copy() for g in guards])
    tree = agg.copy()
    if isinstance(tree, exp.AggFunc):
        return _Emitter.filtered(tree, condition)
    for node in list(tree.find_all(exp.AggFunc)):
        if node.find_ancestor(exp.AggFunc) is None:
            node.replace(_Emitter.filtered(node, condition))
    return tree


@dataclass
class _Source:
    """Where the text of an implementation is: a file, how to scan it, and the lines it owns."""

    path: str
    scan: str
    lines: tuple[int, int] | None = None
    label: str = 'sql'


@dataclass
class _Candidate:
    id: str
    name: str
    relation: str
    shape: tuple[str, ...]
    agg: exp.Expr
    guards: list[exp.Expr]
    node: Node
    source: _Source | None
    scope: str | None = None
    """For a LookML measure, ``view.measure``."""
    fingerprint: str = ''
    predicates: list[str] = field(default_factory=list)

    @property
    def folded(self) -> exp.Expr:
        return _fold(self.agg, self.guards)


@dataclass
class Implementation:
    """One place that computes the term: what it is, where, and what became of it."""

    id: str
    name: str
    language: str
    path: str
    line: int | None
    how: str
    renamed: bool
    status: str
    """``rewritten``, ``found`` (found and not rewritten) or ``similar`` (not changed)."""
    reason: str | None = None
    edits: list[dict[str, Any]] = field(default_factory=list)
    proof: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            'id': self.id,
            'name': self.name,
            'language': self.language,
            'path': self.path,
            'line': self.line,
            'how': self.how,
            'renamed': self.renamed,
            'status': self.status,
            'reason': self.reason,
            'edits': [
                {k: v for k, v in e.items() if k in ('path', 'line', 'old', 'new')} for e in self.edits
            ],
            'proof': self.proof,
        }
        return data


@dataclass
class Redefinition:
    """What redefining a term would change, proved: the certificate, the diff and the new files."""

    certificate: dict[str, Any]
    diff: str
    files: dict[str, str]
    """The new text of each file the edits change, by path relative to the project."""
    root: Path
    originals: dict[str, str] = field(default_factory=dict)
    """The SHA-256 of each file's bytes when it was planned, by path."""

    @property
    def proved(self) -> bool:
        return bool(self.certificate['verdict'] == 'proved')

    def to_dict(self) -> dict[str, Any]:
        return {**self.certificate, 'diff': self.diff}

    def text(self, style: Any = None) -> str:
        return str(_core.redefine_render(json.dumps(self.certificate)))

    def __str__(self) -> str:
        return self.text()

    def apply(self) -> list[str]:
        """Writes the new files into the project, byte for byte, and returns their paths.

        Each file is written whole to a temporary file beside it and moved over it, with its mode.

        Raises:
            RedefineError: The certificate is not proved; the project is not a git repository, or
                has uncommitted changes to tracked files, so the edits could not be told apart
                from the user's own; a file is not tracked by git (untracked or ignored), is
                reached through a link, or is not as it was when the redefinition was planned.
        """
        if not self.proved:
            raise RedefineError('not applied: the certificate is not proved')
        _require_clean(self.root)
        paths = sorted(self.files)
        tracked = _tracked(self.root, paths)
        targets: dict[str, Path] = {}
        for path in paths:
            target, why = _reach(self.root, path)
            if target is None:
                raise RedefineError(f'not applied: {why}')
            if path not in tracked:
                raise RedefineError(
                    f'not applied: {path} is not tracked by git (it is untracked or ignored), so its change '
                    'could not be reviewed or undone'
                )
            try:
                now = hashlib.sha256(target.read_bytes()).hexdigest()
            except OSError as error:
                raise RedefineError(f'not applied: {path} cannot be read: {error}') from error
            if now != self.originals.get(path):
                raise RedefineError(
                    f'not applied: {path} has changed since the redefinition was planned; plan it again'
                )
            targets[path] = target
        for path, target in targets.items():
            _replace(target, self.files[path].encode('utf-8'))
        return paths


def _tracked(root: Path, paths: list[str]) -> set[str]:
    try:
        done = subprocess.run(
            ['git', '-C', str(root), 'ls-files', '-z', '--', *paths],
            capture_output=True,
            check=False,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise RedefineError(f'cannot run git to list the tracked files of {root}: {error}') from error
    if done.returncode != 0:
        return set()
    return {p.decode('utf-8', 'replace') for p in done.stdout.split(b'\0') if p}


def _replace(target: Path, data: bytes) -> None:
    """``data`` written to ``target`` whole, or not at all, keeping its mode."""
    mode = target.stat().st_mode
    handle, name = tempfile.mkstemp(dir=target.parent, prefix='.konstruct-redefine-')
    try:
        with os.fdopen(handle, 'wb') as out:
            out.write(data)
        Path(name).chmod(mode & 0o7777)
        Path(name).replace(target)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise


def _require_clean(root: Path) -> None:
    try:
        done = subprocess.run(
            ['git', '-C', str(root), 'status', '--porcelain', '--untracked-files=no'],
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise RedefineError(f'cannot run git to check {root} is clean: {error}') from error
    if done.returncode != 0:
        raise RedefineError(f'{root} is not a git repository, so --apply cannot tell its edits from yours')
    if done.stdout.strip():
        raise RedefineError(
            f'{root} has uncommitted changes; commit or stash them before --apply: '
            + done.stdout.strip()[:200]
        )


def _reach(root: Path, path: str) -> tuple[Path | None, str | None]:
    """The file a project path names, or why it is not to be read or written: it leaves the project
    (an absolute path, ``..``) or goes through a link, which would write outside it."""
    parts = PurePosixPath(path).parts
    if not parts or PurePosixPath(path).is_absolute() or '..' in parts:
        return None, f'{path} is outside the project'
    current = root
    for part in parts:
        current = current / part
        if current.is_symlink():
            return None, f'{path} is or is under a link, which is not followed'
    return current, None


def _read(root: Path, path: str) -> str | None:
    file, _why = _reach(root, path)
    if file is None:
        return None
    try:
        if file.stat().st_size > _MAX_FILE:
            return None
        return file.read_bytes().decode('utf-8')
    except (OSError, UnicodeDecodeError):
        return None


def _why_unread(root: Path, path: str) -> str:
    file, why = _reach(root, path)
    if file is None and why:
        return why
    try:
        if file is not None and file.stat().st_size > _MAX_FILE:
            return f'{path} is larger than {_MAX_FILE >> 20} MiB, which is not read'
    except OSError:
        pass
    return f'{path} cannot be read'


def _sites(scan: str, text: str) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = json.loads(_core.redefine_sites(scan, text))
    return found


class _Run:
    """One redefinition being planned."""

    def __init__(
        self,
        root: Path,
        graph: Graph,
        term: str,
        *,
        where: str | None,
        formula: str | None,
        dialect: str | None,
    ) -> None:
        if (where is None) == (formula is None):
            raise RedefineError('give the new meaning as --where (a filter) or --formula, one of the two')
        self.root = root
        self.graph = graph
        self.where = where
        self.formula = formula
        found = dialect or graph.meta.get('dialect')
        self.dialect = Dialect.get_or_raise(found if isinstance(found, str) else None)
        self.formulas = Formulas(dialect=found if isinstance(found, str) else None, conditions=False)
        self.texts: dict[str, str] = {}
        self.site_cache: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.not_read: list[dict[str, Any]] = []
        self.searched: dict[str, int] = {}
        self.views: dict[str, dict[str, dict[str, Any]]] = {}
        self.tables: dict[str, str | None] = {}
        self._lookml_facts: tuple[set[str], bool] | None = None
        self.term_node, self.reference_node, self.bound, self.names = self._term(term)

    # The term and its current definition.

    def _term(self, ref: str) -> tuple[Node | None, Node, set[str], list[str]]:
        wanted = _normal(ref)
        for node in self.graph.nodes.values():
            if node.kind != 'term':
                continue
            names = [node.name, *(node.attrs.get('synonyms') or [])]
            if wanted in {_normal(n) for n in names}:
                bound = [self.graph.nodes[e.target] for e in self.graph.out_edges(node.id, 'defines')]
                bound = [n for n in bound if n.kind == 'column' and n.attrs.get('expression')]
                if not bound:
                    raise RedefineError(
                        f'the term {node.name!r} is bound to no column with a formula; add `columns:` to its '
                        'definition, so that Konstruct knows where it is computed'
                    )
                return node, bound[0], {n.id for n in bound}, [str(n) for n in names]
        try:
            from konstruct.analysis import query

            column = query.resolve_one(self.graph, ref)
        except QueryError as error:
            raise RedefineError(
                f'{ref!r} is not a term in definitions.yml or a glossary, or a column'
            ) from error
        if column.kind != 'column' or not column.attrs.get('expression'):
            raise RedefineError(f'{ref!r} is not a term, and not a column with a formula')
        return None, column, {column.id}, [column.name]

    def over(self, graph: Graph, root: Path | None = None) -> _Run:
        """The same redefinition read over another graph (the build after the edits, with the files it was built from), sharing the
        identity test, so that fingerprints of both are comparable."""
        other = object.__new__(_Run)
        other.__dict__.update(self.__dict__)
        other.graph = graph
        other.root = root or self.root
        other.texts = {}
        other.site_cache = {}
        other.not_read = []
        other.searched = {}
        other.views = {}
        other.tables = {}
        return other

    # Candidates: every column or measure that has a formula.

    def _relation_of(self, column: Node) -> str:
        return str(column.attrs.get('row_reading') or '')

    def _column_candidate(self, column: Node) -> _Candidate | None:
        text = column.attrs.get('expression')
        parent = self.graph.parent_of(column)
        if not isinstance(text, str) or parent is None:
            return None
        agg = _parse(text, self.dialect)
        if agg is None or _unfoldable(agg):
            return None
        guards: list[exp.Expr] = []
        shape: list[str] = []
        for condition in parent.attrs.get('conditions') or []:
            condition = str(condition)
            if condition.startswith('WHERE: '):
                tree = _parse(condition[len('WHERE: ') :], self.dialect)
                if tree is None:
                    return None
                guards += [_bare(g) for g in _conjuncts(tree)]
            else:
                shape.append(condition)
        return _Candidate(
            column.id,
            column.name,
            self._relation_of(column),
            tuple(sorted(shape)),
            _bare(agg),
            guards,
            column,
            self._source_of(parent),
        )

    def _source_of(self, relation: Node) -> _Source | None:
        path = relation.path
        if path and path.endswith('.sql'):
            return _Source(path, 'sql', label='jinja sql' if self._jinja(path) else 'sql')
        for edge in self.graph.in_edges(relation.id, 'feeds'):
            task = self.graph.nodes[edge.source]
            if task.kind != 'task':
                continue
            sql_path = task.attrs.get('sql_path')
            if isinstance(sql_path, str):
                return _Source(sql_path, 'sql', label='airflow sql')
            if task.path and task.path.endswith('.py'):
                line = int(task.attrs.get('line') or 0)
                later = sorted(
                    int(t.attrs.get('line') or 0)
                    for t in self.graph.nodes.values()
                    if t.kind == 'task' and t.path == task.path and int(t.attrs.get('line') or 0) > line
                )
                return _Source(task.path, 'python', (line, later[0] if later else 1 << 30), 'airflow sql')
        return None

    def _jinja(self, path: str) -> bool:
        text = self._text(path)
        return text is not None and ('{{' in text or '{%' in text)

    def sites(self, scan: str, path: str, text: str) -> list[dict[str, Any]]:
        """The sites of a file, read once."""
        key = (scan, path)
        if key not in self.site_cache:
            self.site_cache[key] = _sites(scan, text)
        return self.site_cache[key]

    def _text(self, path: str) -> str | None:
        if path not in self.texts:
            text = _read(self.root, path)
            if text is None:
                return None
            self.texts[path] = text
        return self.texts[path]

    # The measures of the BI tools: LookML and Power BI.

    def _exposure_relation(self, exposure: Node) -> str:
        relations = [
            self.graph.nodes[e.source]
            for e in self.graph.in_edges(exposure.id, 'feeds')
            if self.graph.nodes[e.source].kind in ('source', 'model', 'table', 'seed', 'snapshot')
        ]
        return relations[0].relation if len(relations) == 1 and relations[0].relation else ''

    def _unread(self, exposure: Node, name: str, reason: str, line: int | None) -> None:
        """A measure that was read and could not be compared is always listed."""
        self.not_read.append(
            {'id': f'{exposure.id}#{name}', 'path': exposure.path or '', 'line': line, 'reason': reason}
        )

    def _lookml_view(self, exposure: Node) -> dict[str, dict[str, Any]]:
        """The dimensions and measures of the view, as the file writes them, by name."""
        if exposure.id not in self.views:
            fields: dict[str, dict[str, Any]] = {}
            text = self._text(exposure.path) if exposure.path else None
            if text is not None:
                from konstruct.inputs import looker

                for view in looker.parse(text, exposure.path or '').views:
                    if view.get('name') == exposure.name:
                        named = view.get('sql_table_name')
                        self.tables[exposure.id] = looker._table_name(str(named)) if named else None
                        for plural in ('dimensions', 'measures'):
                            for item in view.get(plural) or []:
                                if isinstance(item, dict) and item.get('name'):
                                    fields[str(item['name'])] = {**item, '_kind': plural[:-1]}
            self.views[exposure.id] = fields
        return self.views[exposure.id]

    def project_files(self, suffix: str) -> list[str]:
        """The files of the project that end in ``suffix``, by their path from its root, without
        the places a build does not read and without links."""
        skip = {'.git', 'konstruct-out', 'node_modules', '.venv', 'venv', 'target', '__pycache__'}
        found = []
        for here, dirs, names in os.walk(self.root):
            dirs[:] = sorted(d for d in dirs if d not in skip and not Path(here, d).is_symlink())
            for name in sorted(names):
                path = Path(here, name)
                if name.endswith(suffix) and not path.is_symlink():
                    found.append(path.relative_to(self.root).as_posix())
        return found

    def unparsed(self) -> list[dict[str, Any]]:
        """The inputs the build read nothing from: a task whose SQL feeds no table (it did not
        parse), a LookML file with no view, a TMDL file with no table."""
        graph = self.graph
        found = []
        for node in graph.nodes.values():
            sql_path = node.attrs.get('sql_path')
            if node.kind == 'task' and isinstance(sql_path, str) and not graph.out_edges(node.id, 'feeds'):
                found.append(
                    {
                        'id': node.id,
                        'path': sql_path,
                        'line': None,
                        'reason': 'the build found no table this task writes, so its SQL was not read '
                        '(it may not parse)',
                    }
                )
        exposed = {n.path for n in graph.nodes.values() if n.kind == 'exposure' and n.path}
        for suffix, pattern, what in (
            ('.lkml', r'(?m)^\s*view:\s*\+?\w+', 'view'),
            ('.tmdl', r'(?m)^table\s', 'table'),
        ):
            for rel in self.project_files(suffix):
                if rel in exposed or rel.endswith(('.model.lkml', '.explore.lkml', '.dashboard.lkml')):
                    continue
                text = self._text(rel)
                if text is not None and re.search(pattern, text):
                    found.append(
                        {
                            'id': rel,
                            'path': rel,
                            'line': None,
                            'reason': f'the build read no {what} from it, so its measures were not compared '
                            '(it may not parse)',
                        }
                    )
        return found

    def _lookml_project(self) -> tuple[set[str], bool]:
        """The views that a refinement (``view: +name``) changes anywhere in the project, and whether
        a model makes filter values case-insensitive (``case_sensitive: no``). Read once, from every
        LookML file the project holds that is not a link and not too large."""
        if self._lookml_facts is None:
            refined: set[str] = set()
            insensitive = False
            for rel in self.project_files('.lkml'):
                text = self._text(rel)
                if text is None:
                    continue
                refined |= {m.lower() for m in re.findall(r'(?m)^\s*view:\s*\+(\w+)', text)}
                if re.search(r'(?m)^\s*case_sensitive:\s*(?:no|false)\b', text, re.I):
                    insensitive = True
            self._lookml_facts = (refined, insensitive)
        return self._lookml_facts

    def _lookml_sql(self, exposure: Node, text: str, depth: int = 0) -> str:
        """``text`` with each ``${field}`` of the view written out as the SQL of that field."""
        fields = self._lookml_view(exposure)

        def one(match: re.Match[str]) -> str:
            qualifier, name = match.group(1), match.group(2)
            if name == 'TABLE' and qualifier is None:
                return match.group(0)
            if qualifier not in (None, exposure.name):
                raise _Unread(f'${{{qualifier}.{name}}} is a field of another view, which is not read')
            item = fields.get(name)
            if item is None or depth > 8:
                raise _Unread(f'${{{name}}} is not a field of the view that can be read here')
            sql = str(item.get('sql') or '').strip().rstrip(';').strip()
            if not sql:
                if item['_kind'] == 'dimension':
                    return name
                raise _Unread(f'${{{name}}} has no SQL')
            return f'({self._lookml_sql(exposure, sql, depth + 1)})'

        return re.sub(r'\$\{(?:(\w+)\.)?(\w+)\}', one, text)

    _RESERVED = re.compile(
        r'\b(?:day|days|week|weeks|month|months|quarter|quarters|year|years|hour|hours|minute|minutes|'
        r'second|seconds|ago|last|next|this|today|yesterday|tomorrow|before|after|from|to|for|now|'
        r'fiscal|complete|and|or|not|null|empty|notnull|notempty|yes|no|true|false)\b',
        re.I,
    )

    def _lookml_value(self, exposure: Node, field: str, value: str) -> dict[str, Any]:
        """The field a ``filters: [field: "value"]`` is on, when the filter means only that value
        compared for equality: a Looker filter is an expression (``-x`` is not x, ``%`` and ``_``
        are wildcards, ``90 days`` is a date range), and a model may make the comparison ignore
        case. Raises ``_Unread`` with the reason when it does not."""
        qualifier, _, bare = field.rpartition('.')
        if qualifier and qualifier != exposure.name:
            raise _Unread(f'the filter on {field} is on a field of another view')
        item = self._lookml_view(exposure).get(bare)
        if item is None:
            raise _Unread(f'the filter on {field} is on a field that is not read here')
        kind = item.get('type')
        if kind not in (None, 'string', 'number'):
            raise _Unread(f'the filter on {field} is on a {kind} field, whose filter values are expressions')
        if str(item.get('case_sensitive', 'yes')).lower() not in ('yes', 'true'):
            raise _Unread(
                f'the filter on {field} ignores case (case_sensitive: no), which an equality does not'
            )
        if self._lookml_project()[1]:
            raise _Unread(
                f'the filter on {field} may ignore case: a model of the project sets case_sensitive: no'
            )
        plain = re.fullmatch(r'[A-Za-z0-9]+(?:[ .][A-Za-z0-9]+)*', value) and not self._RESERVED.search(value)
        if not plain or (kind == 'number' and not re.fullmatch(r'\d+(\.\d+)?', value)):
            raise _Unread(f'the filter {field}: "{value}" is a Looker filter expression, not a value')
        return item

    def _lookml_guard(self, exposure: Node, field: str, value: str) -> str:
        """A measure's ``filters: [field: "value"]`` as the SQL condition it applies."""
        item = self._lookml_value(exposure, field, value)
        bare = field.rpartition('.')[2]
        column = self._lookml_sql(exposure, str(item.get('sql') or '') or bare)
        literal = value if item.get('type') == 'number' else f"'{value}'"
        return f'({column}) = {literal}'

    def _lookml_line(self, exposure: Node, name: str) -> int | None:
        text = self._text(exposure.path) if exposure.path else None
        found = re.search(rf'measure:\s*{re.escape(name)}\b', text or '')
        return text.count('\n', 0, found.start()) + 1 if text and found else None

    def _looker_candidates(self) -> list[_Candidate]:
        found = []
        for exposure in self.graph.nodes.values():
            measures = exposure.attrs.get('measures')
            if (
                exposure.kind != 'exposure'
                or not isinstance(measures, dict)
                or 'looker' not in exposure.origins
            ):
                continue
            filters = exposure.attrs.get('measure_filters') or {}
            self._lookml_view(exposure)
            # The table as the view writes it: the build may match a name without its schema to
            # the one table it knows that ends in it, which the connection need not.
            written = self.tables.get(exposure.id)
            relation = written.lower() if written else self._exposure_relation(exposure)
            view_problem = self._lookml_view_problem(exposure, written)
            for name, formula in measures.items():
                self.searched['lookml'] = self.searched.get('lookml', 0) + 1
                filter_text = str(filters.get(name) or '')
                try:
                    if view_problem:
                        raise _Unread(view_problem)
                    agg = _parse(self._lookml_sql(exposure, str(formula)), self.dialect)
                    if agg is None:
                        raise _Unread('its type and sql are not an aggregate that SQL states')
                    if why := _unfoldable(agg):
                        raise _Unread(why)
                    guards = self._lookml_filters(exposure, filter_text)
                except _Unread as why_not:
                    self._unread(exposure, str(name), str(why_not), self._lookml_line(exposure, str(name)))
                    continue
                found.append(
                    _Candidate(
                        f'{exposure.id}#{name}',
                        str(name),
                        relation,
                        (),
                        _bare(agg),
                        guards,
                        exposure,
                        _Source(exposure.path, 'lookml', label='lookml') if exposure.path else None,
                        scope=f'{exposure.name}.{name}',
                    )
                )
        return found

    def _lookml_view_problem(self, exposure: Node, written: str | None) -> str | None:
        """Why the fields of a view are not read as its file writes them: another file refines the
        view, it extends another, or it has no table of its own (a derived table reads the tables
        of its SQL, which carry conditions this does not see)."""
        if exposure.name.lower() in self._lookml_project()[0]:
            return 'the view is refined elsewhere in the project (view: +name), which changes its fields'
        if not written:
            return (
                "the view has no sql_table_name (a derived table, or the view's own name), which is not read"
            )
        text = self._text(exposure.path) if exposure.path else None
        if text is None:
            return 'the view file cannot be read'
        from konstruct.inputs import looker

        for view in looker.parse(text, exposure.path or '').views:
            if view.get('name') == exposure.name and any(k.startswith('extends') for k in view):
                return 'the view extends another, whose fields and conditions are not read'
        return None

    def _lookml_filters(self, exposure: Node, text: str) -> list[exp.Expr]:
        if not text:
            return []
        if not re.fullmatch(r'(?:\s*[\w.]+:\s*"[^"]*"\s*(?:,|$))+', text):
            raise _Unread(f'its filters ({text}) are not field: "value" pairs')
        guards = []
        for name, value in re.findall(r'([\w.]+):\s*"([^"]*)"', text):
            tree = _parse(self._lookml_guard(exposure, name, value), self.dialect)
            if tree is None:
                raise _Unread(f'the filter {name}: "{value}" is not a condition SQL reads')
            guards.append(_bare(tree))
        return guards

    def _powerbi_candidates(self) -> list[_Candidate]:
        found = []
        for exposure in self.graph.nodes.values():
            measures = exposure.attrs.get('measures')
            if (
                exposure.kind != 'exposure'
                or not isinstance(measures, dict)
                or 'powerbi' not in exposure.origins
            ):
                continue
            relation = self._exposure_relation(exposure)
            text = self._text(exposure.path) if exposure.path else None
            columns = _tmdl_columns(text, exposure.path or '', exposure.name)
            sites = self.sites('dax', exposure.path or '', text) if text is not None else []
            unsafe = next((s for s in sites if s['kind'] == 'unsafe'), None)
            for name, dax in measures.items():
                self.searched['dax'] = self.searched.get('dax', 0) + 1
                scoped = [s for s in sites if s['scope'] == name]
                line = next((s['line'] for s in scoped if s['kind'] == 'item'), None)
                try:
                    if unsafe is not None:
                        raise _Unread(f'the file holds {unsafe["text"]}, so no measure of it is read')
                    agg, guards = self._dax_measure(str(dax), exposure.name, columns, scoped)
                except _Unread as why_not:
                    self._unread(exposure, str(name), str(why_not), line)
                    continue
                found.append(
                    _Candidate(
                        f'{exposure.id}#{name}',
                        str(name),
                        relation,
                        (),
                        _bare(agg),
                        [_bare(g) for g in guards],
                        exposure,
                        _Source(exposure.path, 'dax', label='dax') if exposure.path else None,
                        scope=str(name),
                    )
                )
        return found

    def _dax_measure(
        self, dax: str, table: str, columns: dict[str, str], sites: list[dict[str, Any]]
    ) -> tuple[exp.Expr, list[exp.Expr]]:
        """A measure as the aggregate it computes and the conditions of its ``CALCULATE``."""
        aggregates = [s for s in sites if s['kind'] == 'item' and s['clause'] == 'aggregate']
        filters = [s for s in sites if s['kind'] == 'conjunct']
        if not aggregates:
            first, conditions = dax, []
        else:
            if len({s['select'] for s in aggregates + filters}) != 1 or len(aggregates) != 1:
                raise _Unread('it nests CALCULATE, which is not read')
            whole = next(s for s in sites if s['clause'] == 'measure')
            last = max(aggregates + filters, key=lambda s: s['end'])
            if not dax.lstrip().upper().startswith('CALCULATE') or (
                whole['text'][last['end'] - whole['start'] :].strip() != ')'
            ):
                raise _Unread('it is more than one CALCULATE, which is not read')
            first, conditions = aggregates[0]['text'], [s['text'] for s in filters]
        agg = _parse(_dax_aggregate(first, table, columns), self.dialect)
        if agg is None:
            raise _Unread(f'its aggregate ({first}) is not one SQL states')
        if why := _unfoldable(agg):
            raise _Unread(why)
        guards = []
        for condition in conditions:
            tree = _parse(_dax_sql(condition, table, columns), self.dialect)
            if tree is None or not _plain(tree):
                raise _Unread(f'its filter ({condition}) is not a condition SQL states')
            guards += _conjuncts(tree)
        return agg, guards

    def candidates(self) -> list[_Candidate]:
        found = [
            c
            for n in self.graph.nodes.values()
            if n.kind == 'column' and n.attrs.get('expression')
            for c in [self._column_candidate(n)]
            if c is not None
        ]
        found += self._looker_candidates() + self._powerbi_candidates()
        indexes = []
        for candidate in found:
            indexes.append(self.formulas.add(candidate.folded))
        prints = self.formulas.fingerprints(indexes)
        for candidate, fingerprint in zip(found, prints, strict=True):
            shape = '|'.join(candidate.shape)
            candidate.fingerprint = f'{fingerprint}|{shape}'
            # What makes a column look like the term: a condition of its definition, or, when the
            # formula is what changes, the same expression over rows of another shape.
            parts = (
                [*candidate.guards, *_guards_of(candidate.agg)] if self.where is not None else [candidate.agg]
            )
            candidate.predicates = [self.formulas.fingerprint(self.formulas.add(g)) for g in parts]
        return found

    # The change.

    def old_conditions(self, reference: _Candidate) -> list[exp.Expr]:
        """The conditions the term's definition holds now: its ``filters``, or else those of the
        column it is bound to."""
        filters = (self.term_node.attrs.get('filters') if self.term_node else None) or []
        parsed = [_parse(str(f), self.dialect) for f in filters]
        if parsed and all(p is not None for p in parsed):
            return [_bare(c) for p in parsed if p is not None for c in _conjuncts(p)]
        return [*reference.guards, *_guards_of(reference.agg)]

    def new_conditions(self) -> tuple[list[exp.Expr], list[dict[str, Any]]]:
        assert self.where is not None
        tree = _parse(self.where, self.dialect)
        if tree is not None and tree.find(exp.Select):
            raise RedefineError(f'--where {self.where!r} holds a subquery, which is not supported')
        sites = [s for s in _sites('sql', f'select 1 from t where {self.where}') if s['kind'] == 'conjunct']
        if tree is None or not sites:
            raise RedefineError(f'cannot read --where {self.where!r} as a SQL condition')
        conjuncts = [_bare(c) for c in _conjuncts(tree)]
        if len(sites) != len(conjuncts):
            # The scanner ends a WHERE at a keyword such as ORDER, and a condition it did not
            # see would be proved and never written.
            raise RedefineError(
                f'cannot split --where {self.where!r} into the conditions it is written with: '
                'write a column named like a SQL keyword in quotes'
            )
        return conjuncts, sites

    def new_formula(self) -> exp.Expr:
        assert self.formula is not None
        tree = _parse(self.formula, self.dialect)
        if tree is None:
            raise RedefineError(f'cannot read --formula {self.formula!r} as a SQL expression')
        if tree.find(exp.Select):
            raise RedefineError(f'--formula {self.formula!r} holds a subquery, which is not supported')
        if tree.find(exp.Window):
            raise RedefineError(
                f'--formula {self.formula!r} holds a window function (OVER), which a rewrite does not '
                'support: the rows it ranges over are not the rows of the select'
            )
        if (why := _unfoldable(tree)) is not None:
            raise RedefineError(f'--formula {self.formula!r}: {why}')
        return _bare(tree)


# DAX, as far as a measure's filter and aggregate go.

_DAX_TOKEN = re.compile(
    r'"(?:[^"]|"")*"|//[^\n]*|/\*.*?\*/|(?:\'[^\']+\'|\w+)?\[[^\]]+\]|\bTODAY\s*\(\s*\)|\bTRUE\s*\(\s*\)|\bFALSE\s*\(\s*\)|&&|\|\|',
    re.I | re.S,
)
_DAX_AGGREGATES = {
    'SUM': 'SUM({})',
    'AVERAGE': 'AVG({})',
    'MIN': 'MIN({})',
    'MAX': 'MAX({})',
    'COUNT': 'COUNT({})',
    'COUNTA': 'COUNT({})',
    # DISTINCTCOUNT counts a blank as a value and COUNT(DISTINCT) does not, so it is not read as it.
    'DISTINCTCOUNTNOBLANK': 'COUNT(DISTINCT {})',
}
_PLAIN = (
    exp.Column,
    exp.Identifier,
    exp.Literal,
    exp.Boolean,
    exp.Null,
    exp.CurrentDate,
    exp.Paren,
    exp.Neg,
    exp.Not,
    exp.EQ,
    exp.NEQ,
    exp.GT,
    exp.GTE,
    exp.LT,
    exp.LTE,
    exp.And,
    exp.Or,
    exp.Add,
    exp.Sub,
    exp.Mul,
    exp.Div,
)


def _plain(tree: exp.Expr) -> bool:
    """Whether a condition is only columns, literals, comparisons and arithmetic: what DAX and
    SQL read the same."""
    return all(isinstance(node, _PLAIN) for node in tree.walk())


def _tmdl_columns(text: str | None, path: str, table: str) -> dict[str, str]:
    """The warehouse column each data column of a table is imported from, by its name in the model."""
    if text is None:
        return {}
    from konstruct.inputs import powerbi

    found = powerbi.parse(text.removeprefix('\ufeff'), path)
    return {
        c.name: c.source_column for t in found.tables if t.name == table for c in t.columns if c.source_column
    }


def _dax_sql(text: str, table: str, columns: dict[str, str]) -> str:
    """A DAX condition as SQL: the model's columns by their warehouse names, strings in single
    quotes, ``TODAY()`` as ``current_date``."""

    def one(match: re.Match[str]) -> str:
        token = match.group(0)
        upper = token.upper().replace(' ', '')
        if token.startswith(('//', '/*')):
            return ' '
        if token.startswith('"'):
            return "'" + token[1:-1].replace('""', '"').replace("'", "''") + "'"
        if upper == 'TODAY()':
            return 'current_date'
        if upper in ('TRUE()', 'FALSE()'):
            return upper[:-2]
        if token == '&&':
            return ' AND '
        if token == '||':
            return ' OR '
        owner, _, name = token.rpartition('[')
        name = name.rstrip(']')
        owner = owner.strip("'")
        if owner.lower() != table.lower():
            raise _Unread(f'{token} is not a column of the table the measure is in')
        column = {k.lower(): v for k, v in columns.items()}.get(name.lower())
        if column is None:
            raise _Unread(f'{token} is not a column imported from the warehouse')
        return column

    return _DAX_TOKEN.sub(one, text)


def _dax_aggregate(text: str, table: str, columns: dict[str, str]) -> str:
    """The aggregate of a measure (``SUM(Orders[amount])``) as SQL."""
    found = re.fullmatch(r'\s*(\w+)\s*\((.*)\)\s*', text, re.S)
    name = found.group(1).upper() if found else ''
    if found and name == 'COUNTROWS' and found.group(2).strip().strip("'").lower() == table.lower():
        return 'COUNT(*)'
    if not found or name not in _DAX_AGGREGATES:
        raise _Unread(
            f'its aggregate ({text.strip()}) is not one of {", ".join(sorted(_DAX_AGGREGATES))} or COUNTROWS'
            + (
                '; DISTINCTCOUNT counts a blank as a value, which COUNT(DISTINCT) does not'
                if name == 'DISTINCTCOUNT'
                else ''
            )
        )
    inner = _dax_sql(found.group(2), table, columns)
    if not re.fullmatch(r'\w+', inner.strip()):
        raise _Unread(f'its aggregate ({text.strip()}) is over more than one column')
    return _DAX_AGGREGATES[name].format(inner.strip())


def _to_dax(condition: str, table: str, columns: dict[str, str], dialect: Any) -> str | None:
    """A SQL condition as a DAX filter argument, when it is a column compared with a value, a
    string, a number or a date a number of days from today; else None."""
    tree = _parse(condition, dialect)
    ops: dict[type[exp.Binary], str] = {
        exp.EQ: '=',
        exp.NEQ: '<>',
        exp.GT: '>',
        exp.GTE: '>=',
        exp.LT: '<',
        exp.LTE: '<=',
    }
    if not isinstance(tree, exp.Binary) or type(tree) not in ops or not isinstance(tree.left, exp.Column):
        return None
    right = tree.right
    if not _plain(right) or right.find(exp.Column) is not None:
        return None
    shown = {warehouse.lower(): name for name, warehouse in columns.items()}
    column = shown.get(tree.left.name.lower())
    if column is None:
        return None
    owner = table if re.fullmatch(r'\w+', table) else f"'{table}'"
    value = right.sql(dialect=dialect)
    value = re.sub(r'\bcurrent_date\b', 'TODAY()', value, flags=re.I)
    value = re.sub(
        r"'((?:[^']|'')*)'", lambda m: '"' + m.group(1).replace("''", "'").replace('"', '""') + '"', value
    )
    return f'{owner}[{column}] {ops[type(tree)]} {value}'


def _same_relation(relation: str, wanted: str, known: set[str]) -> str:
    """``relation``, written as ``wanted`` when the two differ only in the database in front of
    the schema (``analytics.raw.orders`` and ``raw.orders``) and no other database of the project
    has that schema and table. A name without its schema is not matched to one with it: which
    schema it means is the connection's, which is not known here."""
    if relation == wanted:
        return relation
    long, short = sorted((relation, wanted), key=lambda r: r.count('.'), reverse=True)
    if long.count('.') == 2 and short.count('.') == 1 and long.endswith(f'.{short}'):
        rivals = {k for k in known if k.count('.') == 2 and k.endswith(f'.{short}')} - {long}
        if not rivals:
            return wanted
    return relation


def _group(text: str, dialect: Any) -> str:
    """``text`` in parentheses when it is an ``OR``, which would otherwise bind to what it is
    joined to by an ``AND`` in the file it is spliced into."""
    tree = _parse(text, dialect)
    return f'({text})' if isinstance(tree, exp.Or) else text


def _qkey(column: exp.Column) -> tuple[tuple[bool, str], ...]:
    """The table of a column as the file writes it: each part, with whether it is quoted. A
    quoted part is exact; an unquoted one ignores case."""
    parts = [column.args.get(k) for k in ('catalog', 'db', 'table')]
    return tuple((bool(p.quoted), p.name if p.quoted else p.name.lower()) for p in parts if p)


def _form_key(written: str, dialect: Any) -> tuple[tuple[bool, str], ...] | None:
    """The same key for a relation or an alias as a ``FROM`` writes it."""
    tree = _parse(f'{written}.x', dialect)
    return _qkey(tree) if isinstance(tree, exp.Column) else None


def _binding(
    binders: list[dict[str, Any]], key: tuple[tuple[bool, str], ...], dialect: Any
) -> dict[str, Any] | None:
    """The one relation a table written as ``key`` refers to in a select: by its alias, or, when it
    has none, by its name or the end of it (``orders``, ``raw.orders``)."""
    hits = []
    for binder in binders:
        if binder.get('alias'):
            if _form_key(binder['alias'], dialect) == key:
                hits.append(binder)
        elif binder.get('relation'):
            named = _form_key(binder['relation'], dialect)
            if named and key in {named[i:] for i in range(len(named))}:
                hits.append(binder)
    return hits[0] if len(hits) == 1 else None


def _ident(binder: dict[str, Any], dialect: Any) -> tuple[str, Any]:
    """What a relation of a select is, apart from the name it is given in it."""
    if binder.get('relation'):
        return 'relation', _form_key(binder['relation'], dialect)
    return 'alias', _form_key(binder['alias'], dialect)


def _colkey(column: exp.Column) -> tuple[bool, str]:
    this = column.this
    quoted = bool(getattr(this, 'quoted', False))
    return quoted, column.name if quoted else column.name.lower()


def _tables_of(old_text: str, dialect: Any) -> dict[str, str]:
    """The table each column is written with in ``old_text``, as a prefix that is the file's own
    text (quotes included). A column written with two tables is left out."""
    tree = _parse(old_text, dialect)
    if tree is None:
        return {}
    found: dict[str, set[str]] = {}
    for column in tree.find_all(exp.Column):
        if column.table:
            parts = [column.args.get(k) for k in ('catalog', 'db', 'table')]
            written = '.'.join(p.sql(dialect=dialect) for p in parts if p) + '.'
            found.setdefault(column.name, set()).add(written)
    return {name: next(iter(w)) for name, w in found.items() if len(w) == 1}


def _qualified(text: str, prefix: str | dict[str, str], dialect: Any) -> str:
    """``text`` with the columns it names written after ``prefix``, or after the prefix its own
    name has in a mapping."""
    if not prefix:
        return text
    tree = _parse(text, dialect)
    if tree is None:
        return text
    names = {c.name for c in tree.find_all(exp.Column) if not c.table}
    try:
        tokens = Tokenizer().tokenize(text)
    except PARSE_ERRORS:
        return text
    out: list[str] = []
    at = 0
    for index, token in enumerate(tokens):
        if token.token_type not in (TokenType.VAR, TokenType.IDENTIFIER) or token.text not in names:
            continue
        before = tokens[index - 1].token_type if index else None
        after = tokens[index + 1].token_type if index + 1 < len(tokens) else None
        if before == TokenType.DOT or after in (TokenType.L_PAREN, TokenType.DOT):
            continue
        if isinstance(prefix, dict) and token.text not in prefix:
            continue
        out.append(text[at : token.start])
        out.append(prefix if isinstance(prefix, str) else prefix[token.text])
        at = token.start
    out.append(text[at:])
    return ''.join(out)


def _chains(text: str, dialect: Any) -> list[list[Any]]:
    """The dotted names of ``text`` that are not calls, as lists of tokens."""
    try:
        tokens = dialect.tokenize(text)
    except PARSE_ERRORS:
        return []
    chains: list[list[Any]] = []
    index = 0
    while index < len(tokens):
        chain = [tokens[index]]
        while (
            index + 2 < len(tokens)
            and tokens[index + 1].token_type == TokenType.DOT
            and (
                tokens[index + 2].token_type == TokenType.IDENTIFIER
                or re.fullmatch(r'[A-Za-z_]\w*', tokens[index + 2].text)
            )
        ):
            chain.append(tokens[index + 2])
            index += 2
        index += 1
        if len(chain) > 1 and (index >= len(tokens) or tokens[index].token_type != TokenType.L_PAREN):
            chains.append(chain)
    return chains


def _chain_key(chain: list[Any]) -> tuple[tuple[bool, str], ...]:
    return tuple(
        (
            t.token_type == TokenType.IDENTIFIER,
            t.text if t.token_type == TokenType.IDENTIFIER else t.text.lower(),
        )
        for t in chain[:-1]
    )


def _requalified(
    text: str, replace: Callable[[tuple[tuple[bool, str], ...]], str | None], dialect: Any
) -> str:
    """``text`` with the table before each dotted column replaced by what ``replace`` gives for
    it: nothing to drop it, ``None`` to keep it."""
    out: list[str] = []
    at = 0
    for chain in _chains(text, dialect):
        new = replace(_chain_key(chain))
        if new is None:
            continue
        out.append(text[at : chain[0].start])
        out.append(new)
        at = chain[-1].start
    out.append(text[at:])
    return ''.join(out)


def _dequalified(text: str, keep: set[tuple[tuple[bool, str], ...]], dialect: Any) -> str:
    """``text`` with the table written before a column dropped, unless it is one of ``keep``: a
    file's alias is that file's, not a definition's."""
    return _requalified(text, lambda key: None if key in keep else '', dialect)


def redefine(
    root: str | Path,
    graph: Graph,
    term: str,
    *,
    where: str | None = None,
    formula: str | None = None,
    dialect: str | None = None,
    build: Callable[[Path], Graph],
) -> Redefinition:
    """Plan the redefinition of ``term`` and prove it.

    Args:
        root: The project's directory.
        graph: Its built graph.
        term: A term of ``definitions.yml`` or a glossary (its name or a synonym), or a column.
        where: The term's new filter, as a SQL condition.
        formula: The term's new formula, as a SQL expression.
        dialect: The SQL dialect, when the graph does not say.
        build: Builds the graph of a copy of the project, the way ``graph`` was built.

    Raises:
        RedefineError: The term is unknown or bound to no formula, or the change is not given.
    """
    run = _Run(Path(root).resolve(), graph, term, where=where, formula=formula, dialect=dialect)
    candidates = run.candidates()
    reference = next((c for c in candidates if c.id == run.reference_node.id), None)
    if reference is None:
        own = _parse(str(run.reference_node.attrs.get('expression')), run.dialect)
        why = _unfoldable(own) if own is not None else None
        if why:
            raise RedefineError(f'{run.reference_node.id} cannot be redefined: {why}')
        raise RedefineError(f'cannot read the formula of {run.reference_node.id}')
    planning = _Planning(run, candidates, reference)
    return planning.execute(build)


class _Planning:
    def __init__(self, run: _Run, candidates: list[_Candidate], reference: _Candidate) -> None:
        self.run = run
        self.candidates = candidates
        self.reference = reference
        self.edits: list[dict[str, Any]] = []
        self.expect: dict[tuple[str, int], list[Any]] = {}
        self.items: list[Implementation] = []
        self.sources: dict[str, _Candidate] = {}
        self.old: list[exp.Expr] = run.old_conditions(reference)
        self.new_where: list[exp.Expr] = []
        self.new_sites: list[dict[str, Any]] = []
        self.new_formula: exp.Expr | None = None
        self._prints: dict[str, str | None] = {}
        if run.where is not None:
            if not self.old:
                raise RedefineError(
                    f'{run.reference_node.id} has no filter to change: give the term `filters:` in its '
                    'definition, or use --formula'
                )
            self.new_where, self.new_sites = run.new_conditions()
        else:
            self.new_formula = run.new_formula()

    # Classification.

    def classify(self) -> list[tuple[_Candidate, dict[str, Any]]]:
        run = self.run
        names = [*run.names]
        old_prints = [run.formulas.fingerprint(run.formulas.add(c)) for c in self.old]
        self.old_prints = old_prints
        looks = (
            old_prints
            if run.where is not None
            else [run.formulas.fingerprint(run.formulas.add(self.reference.agg))]
        )
        reference = {
            'fingerprint': self.reference.fingerprint,
            'relation': self.reference.relation,
            'predicates': looks,
            'names': names,
        }
        known = {n.relation.lower() for n in run.graph.nodes.values() if n.relation}
        candidates = [
            {
                'id': c.id,
                'name': c.name,
                'fingerprint': c.fingerprint,
                'relation': _same_relation(c.relation, self.reference.relation, known),
                'bound': c.id in run.bound,
                'predicates': c.predicates,
            }
            for c in self.candidates
        ]
        verdicts = json.loads(_core.redefine_classify(json.dumps(reference), json.dumps(candidates)))
        return list(zip(self.candidates, verdicts, strict=True))

    # Sites.

    def _print(self, text: str | None) -> str | None:
        """The fingerprint of a condition or an expression as the file writes it, read once."""
        if text is None:
            return None
        if text not in self._prints:
            tree = _parse(text, self.run.dialect)
            run = self.run
            self._prints[text] = (
                None if tree is None else run.formulas.fingerprint(run.formulas.add(_bare(tree)))
            )
        return self._prints[text]

    def _pool(self, candidate: _Candidate) -> tuple[list[dict[str, Any]], str | None, str]:
        """The sites of the file a candidate is computed in that are its own, or why there are none."""
        source = candidate.source
        if source is None:
            return [], 'the file that computes it is not known', ''
        text = self.run._text(source.path)
        if text is None:
            return [], _why_unread(self.run.root, source.path), ''
        sites = self.run.sites(source.scan, source.path, text)
        if source.scan in ('lookml', 'dax'):
            # A file nested too deeply to be read has one site, with no field to belong to.
            sites = [
                s
                for s in sites
                if s['scope'] == candidate.scope or (s['kind'] == 'unsafe' and not s['scope'])
            ]
        if source.lines is not None:
            low, high = source.lines
            sites = [s for s in sites if low <= s['line'] < high]
        for site in sites:
            site['sql'] = self._sql_of(candidate, site)
            if site['kind'] == 'unsafe' and site['text'].startswith('nesting so deep'):
                return (
                    [],
                    f'{source.path} is nested so deeply that its sites would repeat its text many times '
                    'over, so it is not read',
                    text,
                )
            if site['kind'] == 'unsafe':
                return (
                    [],
                    f'{source.path}:{site["line"]} holds {site["text"]}, which SQL dialects read differently; '
                    'not rewritten',
                    text,
                )
        return sites, None, text

    def _sql_of(self, candidate: _Candidate, site: dict[str, Any]) -> str | None:
        """A site's condition as SQL, whatever the tool writes it in; None when it cannot be read."""
        source = candidate.source
        try:
            if source is not None and source.scan == 'dax' and site['kind'] == 'conjunct':
                exposure = candidate.node
                columns = _tmdl_columns(self.run._text(source.path), source.path, exposure.name)
                text = _dax_sql(site['text'], exposure.name, columns)
                return text if (tree := _parse(text, self.run.dialect)) is not None and _plain(tree) else None
            if site['clause'] == 'filter':
                return self.run._lookml_guard(candidate.node, str(site['alias']), str(site['text']))
        except _Unread:
            return None
        return str(site['text'])

    def _items_of(self, candidate: _Candidate, sites: list[dict[str, Any]]) -> list[dict[str, Any]]:
        wanted = self._print(candidate.agg.sql(dialect=self.run.dialect))
        if wanted is None:
            return []
        # Whatever it is called: a column passes an aggregate on through CTEs under other names,
        # so the item that computes it is the one whose expression is its formula.
        return [
            s for s in sites if s['kind'] == 'item' and not s['jinja'] and self._print(s['text']) == wanted
        ]

    def _where_sites(self, candidate: _Candidate) -> tuple[list[dict[str, Any]], str | None, str]:
        """The sites holding each of the old conditions in the select that computes the candidate:
        one each, or the reason there is not."""
        source = candidate.source
        sites, reason, text = self._pool(candidate)
        if reason or source is None:
            return [], reason, text
        select: int | None = None
        if source.scan == 'sql' or source.scan == 'python':
            # A condition counts for the aggregate only in the select that holds both.
            selects = {i['select'] for i in self._items_of(candidate, sites)}
            if len(selects) != 1:
                what = 'is not written out in' if not selects else 'is written in several selects of'
                return (
                    [],
                    f'its formula {what} {source.path}, so the select its condition is in is not known',
                    text,
                )
            select = next(iter(selects))
        sites = [s for s in sites if s['kind'] == 'conjunct']
        chosen: list[dict[str, Any]] = []
        for index, wanted in enumerate(self.old_prints):
            hits = [s for s in sites if not s['jinja'] and self._print(s['sql']) == wanted]
            elsewhere = [h for h in hits if select is not None and h['select'] != select]
            hits = [h for h in hits if h not in elsewhere]
            if not hits:
                blocked = [s for s in sites if s['jinja'] and (select is None or s['select'] == select)]
                if blocked:
                    return (
                        [],
                        f'the condition is built with Jinja at {source.path}:{blocked[0]["line"]}',
                        text,
                    )
                if elsewhere:
                    return (
                        [],
                        f'the condition is in another select than the aggregate, at {source.path}:{elsewhere[0]["line"]}',
                        text,
                    )
                return (
                    [],
                    f"no condition in {source.path} is the term's condition {index + 1} written out",
                    text,
                )
            if len(hits) > 1:
                where = ', '.join(f'{source.path}:{h["line"]}' for h in hits)
                return [], f'the condition appears {len(hits)} times, at {where}', text
            chosen.append(hits[0])
        return chosen, None, text

    def _item_site(self, candidate: _Candidate) -> tuple[dict[str, Any] | None, str | None]:
        source = candidate.source
        if source is not None and source.scan in ('lookml', 'dax'):
            kept = 'its type and sql: together' if source.scan == 'lookml' else 'its aggregate'
            return None, f'a measure keeps its formula in {kept}, which is not rewritten'
        sites, reason, _text = self._pool(candidate)
        if reason or source is None:
            return None, reason
        hits = self._items_of(candidate, sites)
        if len(hits) == 1:
            return hits[0], None
        if not hits:
            return None, f'no select item in {source.path} is its formula written out'
        where = ', '.join(f'{source.path}:{h["line"]}' for h in hits)
        return None, f'its formula is written {len(hits)} times, at {where}'

    def _safe(self, source: _Source, new: str, site: dict[str, Any] | None = None) -> str | None:
        if site is not None and site['clause'] == 'filter' and '"' in new:
            return 'the new value holds a quote'
        if source.scan == 'python' and any(c in new for c in '\'"\\\n'):
            return 'the new text holds a quote or a backslash, which the Python string it goes into would need escaped'
        if source.scan == 'lookml' and ';;' in new:
            return 'the new text holds ;;'
        if '--' in new or new.count('/*') != new.count('*/'):
            return 'the new text holds a comment marker, which would comment out what follows it in the file'
        return None

    def _written_as(
        self, candidate: _Candidate, parts: list[str], site: dict[str, Any]
    ) -> tuple[str | None, str | None]:
        """The new conditions written the way the file writes the old one, each grouped so that it
        keeps its meaning beside the others, and joined the way the file joins conditions."""
        dialect = self.run.dialect
        source = candidate.source
        old_text = site['text']
        if site['clause'] == 'filter':
            # `filters: [field: "value"]` holds the value of one field, and nothing else.
            if len(parts) != 1:
                return (
                    None,
                    'a LookML filter holds one value of one field, so it cannot take another condition',
                )
            tree = _parse(parts[0], dialect)
            old = _parse(str(site['sql']), dialect)
            if (
                not isinstance(tree, exp.EQ)
                or old is None
                or not isinstance(tree.left, exp.Column)
                or not isinstance(tree.right, exp.Literal)
                or not isinstance(old, exp.EQ)
                or not isinstance(old.left, exp.Paren | exp.Column)
                or _bare(old.left.this if isinstance(old.left, exp.Paren) else old.left) != _bare(tree.left)
            ):
                return None, 'a LookML filter is rewritten only to another value of the same field'
            try:
                self.run._lookml_value(candidate.node, str(site['alias']), str(tree.right.this))
            except _Unread as why:
                return None, f'the new value is not one Looker reads as itself: {why}'
            return str(tree.right.this), None
        if source is not None and source.scan == 'dax':
            if '//' in old_text or '/*' in old_text:
                return None, 'the filter has a comment inside it, which a rewrite would drop'
            columns = _tmdl_columns(self.run._text(source.path), source.path, candidate.node.name)
            written = [_to_dax(p, candidate.node.name, columns, dialect) for p in parts]
            if None in written:
                return (
                    None,
                    'the new condition is not a column compared with a value, which DAX is written from',
                )
            return ', '.join(w for w in written if w), None
        qualified, problem = self._qualify(candidate, parts, site)
        if qualified is None:
            return None, problem
        return ' AND '.join(_group(p, dialect) for p in qualified), None

    def _qualify(
        self, candidate: _Candidate, parts: list[str], site: dict[str, Any]
    ) -> tuple[list[str] | None, str | None]:
        """``parts`` (conditions, or a formula) written for the select of ``site``: each table named
        by its name written as the select's own alias for it, each bare column given the table the
        old text gives it, or left bare where the select reads one table and sees no other."""
        dialect = self.run.dialect
        source = candidate.source
        old_text = site['text']
        option = '--where' if self.run.where is not None else '--formula'
        if site.get('from_jinja'):
            return None, (
                'its FROM holds Jinja statements, which may add tables, so a bare column cannot be '
                f'given its table; write the table by its name in {option} (for example orders.tier)'
            )
        # A column is written with a table the file names for it, or bare where that is
        # unambiguous. The proof reads columns without their tables, so this is where each column
        # of the new text is resolved, against the select it goes into.
        known = _tables_of(old_text, dialect)
        relations = []
        for binder in site.get('binders') or []:
            key = _form_key(binder['relation'], dialect) if binder.get('relation') else None
            if key:
                relations.append((binder.get('alias'), key, binder['relation']))
        problem: list[str] = []

        def own(key: tuple[tuple[bool, str], ...]) -> str | None:
            # A table you write is a table's name, not a file's alias: each file writes its own.
            hits = [r for r in relations if key in {r[1][i:] for i in range(len(r[1]))}]
            written = '.'.join(k[1] for k in key)
            if len(hits) != 1:
                reads = (
                    f'it reads {", ".join(r[2] for r in relations)}'
                    if relations
                    else 'this select gives its table no name to qualify with'
                )
                problem.append(
                    f'{written} is not the name of exactly one table this select reads ({reads}); '
                    f'write the table by its name in {option}, as in orders.tier, which each file writes with its own '
                    'alias, and a file that reads it another way needs its own change'
                )
                return None
            return f'{hits[0][0]}.' if hits[0][0] else None

        parts = [_requalified(p, own, dialect) for p in parts]
        if problem:
            return None, f'{problem[0]} ({source.path if source else ""}:{site["line"]})'
        if not site['joined']:
            # A bare column may be the name of an item of the select, which some dialects read in
            # a WHERE before a column of the table.
            items = {
                str(i['alias']).lower()
                for i in self._pool(candidate)[0]
                if i['kind'] == 'item' and i['select'] == site['select'] and i['alias']
            }
            for part in parts:
                tree = _parse(part, dialect)
                for column in tree.find_all(exp.Column) if tree else []:
                    if not column.table and column.name not in known and column.name.lower() in items:
                        return None, (
                            f'{column.name} is also the alias of an item of this select, which a '
                            'WHERE may read instead of the column'
                        )
            # `${TABLE}` is the view's own table, which LookML always means.
            prefix = _TABLE if _TABLE in old_text else known
            return [_qualified(p, prefix, dialect) for p in parts], None
        # Over a join, or where the select around it is in scope, a bare column may belong to
        # either table, so it is not written bare either.
        out = []
        for part in parts:
            tree = _parse(part, dialect)
            bare = sorted({c.name for c in tree.find_all(exp.Column) if not c.table}) if tree else []
            unknown = [name for name in bare if name not in known]
            if unknown:
                return None, (
                    f'it reads from a join, and {", ".join(unknown)} could belong to either table; '
                    f'write the table by its name in {option} (for example customers.tier)'
                )
            out.append(_qualified(part, known, dialect))
        return out, None

    def edits_for(self, candidate: _Candidate) -> tuple[list[dict[str, Any]], str | None]:
        source = candidate.source
        if self.run.where is not None:
            chosen, reason, _text = self._where_sites(candidate)
            if reason or source is None:
                return [], reason
            if len(self.new_sites) < len(chosen):
                return (
                    [],
                    'the new definition has fewer conditions than the old, and a condition is not removed',
                )
            edits = []
            if source.scan == 'dax':
                # DAX is not SQL: a blank is not NULL (`<>` and `<=` keep it), text compares
                # ignoring case, and a filter given to CALCULATE replaces the report's filters on
                # its column. A rewrite would be proved by reading its own text back as SQL, which
                # cannot see those differences, so it is shown and not made.
                parts = [s['text'] for s in self.new_sites]
                written, problem = self._written_as(candidate, parts, chosen[-1])
                if problem or written is None:
                    return [], problem
                return [], (
                    'DAX is read as SQL only approximately (a blank is not NULL, text compares ignoring '
                    "case, a CALCULATE filter replaces the report's own), so a rewrite could not be "
                    f'proved and is not made; the filter would be `{written}`'
                )
            for index, site in enumerate(chosen):
                last = index == len(chosen) - 1
                parts = [self.new_sites[index]['text']]
                if last:
                    parts += [s['text'] for s in self.new_sites[len(chosen) :]]
                written, problem = self._written_as(candidate, parts, site)
                if problem or written is None:
                    return [], problem
                new = written
                problem = self._safe(source, new, site)
                if problem:
                    return [], problem
                if source.scan in ('sql', 'python'):
                    expected = self._expect(parts, site)
                    if expected is None:
                        return [], 'cannot tell which table each column of the new condition belongs to'
                    self.expect[(source.path, site['start'])] = expected
                edits.append(
                    {
                        'path': source.path,
                        'start': site['start'],
                        'end': site['end'],
                        'old': site['text'],
                        'new': new,
                        'line': site['line'],
                        'clause': site['clause'],
                    }
                )
            return edits, None
        inline = candidate.agg.find(exp.Case, exp.If, exp.Filter, exp.Anonymous)
        if inline is not None:
            return [], (
                'its aggregate holds a condition of its own '
                f'(`{inline.sql(dialect=self.run.dialect)[:60]}`), which replacing the whole formula would drop'
            )
        item_site, reason = self._item_site(candidate)
        if item_site is None or source is None:
            return [], reason
        assert self.run.formula is not None
        qualified, why = self._qualify(candidate, [self.run.formula], item_site)
        if qualified is None:
            return [], why
        written = qualified[0]
        problem = self._safe(source, written)
        if problem:
            return [], problem
        if source.scan in ('sql', 'python'):
            expected = self._expect([self.run.formula], item_site)
            if expected is None:
                return [], 'cannot tell which table each column of the new formula belongs to'
            self.expect[(source.path, item_site['start'])] = expected
        edit = {
            'path': source.path,
            'start': item_site['start'],
            'end': item_site['end'],
            'old': item_site['text'],
            'new': written,
            'line': item_site['line'],
            'clause': 'select',
        }
        return [edit], None

    # The whole.

    def run_plan(self) -> None:
        run = self.run
        classified = self.classify()
        implementations = [(c, v) for c, v in classified if v['class'] == 'implementation']
        member = {c.id for c, _ in implementations}
        for candidate, verdict in classified:
            if verdict['class'] == 'unrelated':
                continue
            if verdict['class'] == 'similar':
                why = (
                    'it has a condition of the term, but computes another quantity'
                    if run.where is not None
                    else 'it computes the same expression, over rows grouped, joined or filtered another way'
                )
                self.items.append(self._item(candidate, 'similar', None, 'meaning', False, why))
                continue
            how = verdict['by'] or 'binding'
            if verdict['class'] == 'bound_differs':
                self.items.append(
                    self._item(
                        candidate,
                        'found',
                        how,
                        how,
                        False,
                        "the term is bound to it, but its formula is not the term's",
                    )
                )
                continue
            edits, reason = self.edits_for(candidate)
            if not reason:
                reason = self._collateral(candidate, member)
            if reason:
                self.items.append(self._item(candidate, 'found', how, how, verdict['renamed'], reason))
                continue
            item = self._item(candidate, 'rewritten', how, how, verdict['renamed'], None)
            item.edits = edits
            self.items.append(item)
            self.edits += edits
            self.sources[candidate.id] = candidate

    def _collateral(self, candidate: _Candidate, member: set[str]) -> str | None:
        """A ``WHERE`` filters every column of its relation: refuse when it also filters one that
        is not the term."""
        if self.run.where is None or candidate.node.kind != 'column':
            return None
        edited = {e['clause'] for e in self.edits_for(candidate)[0]}
        if 'where' not in edited:
            return None
        parent = self.run.graph.parent_of(candidate.node)
        if parent is None:
            return None
        others = [
            c.name
            for c in self.run.graph.columns_of(parent.id)
            if c.id != candidate.id and c.id not in member and c.attrs.get('aggregates_rows')
        ]
        if others:
            return (
                f'its WHERE also filters {", ".join(sorted(others))}, which are not the term; not rewritten'
            )
        return None

    def _item(
        self,
        candidate: _Candidate,
        status: str,
        how: str | None,
        by: str | None,
        renamed: bool,
        reason: str | None,
    ) -> Implementation:
        source = candidate.source
        return Implementation(
            candidate.id,
            candidate.name,
            source.label if source else 'unknown',
            source.path if source else (candidate.node.path or ''),
            self._line_of(candidate),
            _HOW.get(how or 'meaning', how or 'meaning') if how else '',
            renamed,
            status,
            reason,
        )

    def _line_of(self, candidate: _Candidate) -> int | None:
        """The line the condition or expression sits on, for a report."""
        pool, _reason, _text = self._pool(candidate)
        if self.run.where is not None:
            for site in pool:
                if (
                    site['kind'] == 'conjunct'
                    and not site['jinja']
                    and self._print(site['sql']) in self.old_prints
                ):
                    return int(site['line'])
        else:
            hits = self._items_of(candidate, pool)
            if hits:
                return int(hits[0]['line'])
        return int(pool[0]['line']) if pool else None

    def definition_edit(self) -> Implementation | None:
        """The edit of the term's own ``filters`` in definitions.yml, so the meaning and the code agree."""
        run = self.run
        node = run.term_node
        if node is None or run.where is None or not node.path:
            return None
        filters = [str(f) for f in node.attrs.get('filters') or []]
        text = run._text(node.path)
        if not filters or text is None:
            return None
        line = int(node.attrs.get('line') or 1)
        starts = [m.start() for m in re.finditer(r'(?m)^', text)]
        from_byte = len(text[: starts[line - 1]].encode('utf-8')) if 0 < line <= len(starts) else 0
        item = Implementation(
            node.id, node.name, 'definitions.yml', node.path, line, 'binding', False, 'rewritten'
        )
        old_pairs = list(zip(filters, self.old, strict=False))
        if len(filters) != len(self.old) or len(self.new_sites) < len(filters):
            item.status, item.reason = (
                'found',
                'the filters of the term do not pair up with the new condition',
            )
            return item
        encoded = text.encode('utf-8')
        for index, (old_text, _tree) in enumerate(old_pairs):
            at = encoded.find(old_text.encode('utf-8'), from_byte)
            if at < 0 or encoded.count(old_text.encode('utf-8')) != 1:
                item.status, item.reason = (
                    'found',
                    f'the filter {old_text!r} is not written once in {node.path}',
                )
                return item
            parts = [self.new_sites[index]['text']]
            if index == len(filters) - 1:
                parts += [s['text'] for s in self.new_sites[len(filters) :]]
            tables = _tables_of(old_text, run.dialect)
            old_tree = _parse(old_text, run.dialect)
            keep = {_qkey(c) for c in old_tree.find_all(exp.Column) if c.table} if old_tree else set()
            new = ' AND '.join(
                _group(_qualified(_dequalified(p, keep, run.dialect), tables, run.dialect), run.dialect)
                for p in parts
            )
            quote = encoded[at - 1 : at].decode('ascii', 'ignore')
            if (
                (quote == '"' and ('"' in new or '\\' in new))
                or (quote == "'" and "'" in new)
                or (quote not in ('"', "'") and re.search(r': | #|^[\[\]{}&*!|>%@`\'"-]', new))
            ):
                item.status, item.reason = 'found', 'the new filter needs quoting that is not rewritten'
                return item
            end = at + len(old_text.encode('utf-8'))
            item.edits.append(
                {
                    'path': node.path,
                    'start': at,
                    'end': end,
                    'old': old_text,
                    'new': new,
                    'line': encoded[:at].count(b'\n') + 1,
                    'clause': 'definition',
                }
            )
        return item

    def execute(self, build: Callable[[Path], Graph]) -> Redefinition:
        run = self.run
        self.run_plan()
        definition = self.definition_edit()
        if definition is not None:
            if definition.status == 'rewritten':
                self.edits += definition.edits
            self.items.append(definition)
        files: dict[str, str] = {}
        originals: dict[str, str] = {}
        unique: dict[tuple[str, int, int, str], dict[str, Any]] = {}
        for edit in self.edits:
            # Two implementations under one condition are one edit of it.
            unique.setdefault((edit['path'], edit['start'], edit['end'], edit['new']), edit)
            text = run._text(edit['path'])
            assert text is not None
            files[edit['path']] = text
            originals[edit['path']] = hashlib.sha256(text.encode('utf-8')).hexdigest()
        planned = [{k: e[k] for k in ('path', 'start', 'end', 'old', 'new')} for e in unique.values()]
        applied: dict[str, Any] = {'files': {}, 'diff': ''}
        outside = {'identical': True, 'files': 0}
        if planned:
            try:
                applied = json.loads(_core.redefine_apply(json.dumps(files), json.dumps(planned)))
            except ValueError as error:
                raise RedefineError(f'a planned edit is not exact: {error}') from error
            # The text outside the edited spans, read again here from the originals and the result.
            outside = {
                'identical': all(
                    _outside(files[path], [e for e in planned if e['path'] == path], new)
                    for path, new in applied['files'].items()
                ),
                'files': len(applied['files']),
            }
        downstream: dict[str, Any] = {
            'checked': 0,
            'unchanged': 0,
            'changed': [],
            'inputs': [],
            'unexpected': [],
            'exposures': [],
        }
        if applied['files']:
            downstream = self._prove(applied['files'], build)
        change = self._change()
        facts = {
            'term': run.term_node.name if run.term_node else run.reference_node.name,
            'change': change,
            'implementations': [i.to_dict() for i in self.items if i is not definition],
            'definition': definition.to_dict() if definition is not None else None,
            'downstream': downstream,
            'outside': outside,
            'searched': self._searched(),
        }
        certificate = json.loads(_core.redefine_certificate(json.dumps(facts)))
        return Redefinition(certificate, applied['diff'], applied['files'], run.root, originals)

    def _searched(self) -> dict[str, Any]:
        """Every input that was searched, how much of it, and what was not."""
        run = self.run
        by_label: dict[str, int] = {}
        for candidate in self.candidates:
            if candidate.source is None or candidate.source.label not in ('lookml', 'dax'):
                label = candidate.source.label if candidate.source else 'none'
                by_label[label] = by_label.get(label, 0) + 1
        names = {
            'sql': 'columns of SQL files',
            'jinja sql': 'columns of SQL files with Jinja',
            'airflow sql': 'columns of Airflow SQL (files, strings)',
            'none': 'columns with no file known',
        }
        inputs = [{'name': names.get(k, k), 'count': v} for k, v in sorted(by_label.items())]
        inputs += [
            {'name': 'LookML measures', 'count': run.searched.get('lookml', 0)},
            {'name': 'Power BI measures', 'count': run.searched.get('dax', 0)},
            {'name': 'the term in definitions.yml', 'count': 1 if run.term_node else 0},
        ]
        return {
            'inputs': inputs,
            'not_read': [*run.not_read, *run.unparsed()],
            'not_searched': list(_NOT_SEARCHED),
        }

    def _change(self) -> dict[str, Any]:
        run = self.run
        if run.where is not None:
            old = ' AND '.join(c.sql(dialect=run.dialect) for c in self.old)
            return {'kind': 'where', 'old': old, 'new': run.where, 'summary': 'the filter of the term'}
        return {
            'kind': 'formula',
            'old': self.reference.agg.sql(dialect=run.dialect),
            'new': run.formula,
            'summary': 'the formula of the term',
        }

    # The proof.

    def _expected(self, candidate: _Candidate) -> exp.Expr:
        """What the candidate's formula must be once it is redefined: the old definition changed
        in the tree, not in the text, so that the proof does not depend on the edit."""
        if self.new_formula is not None:
            # From the term, not from the candidate: the edit replaces the whole item, whatever
            # condition it held, so what the candidate held cannot be what is expected of it.
            return _fold(self.new_formula, self.old)
        keep = [
            g
            for g in candidate.guards
            if self.run.formulas.fingerprint(self.run.formulas.add(g)) not in self.old_prints
        ]
        agg = candidate.agg
        guards_in = _guards_of(agg)
        if guards_in:
            # A guard inside the formula (a LookML measure): the aggregate is rebuilt without the
            # old guards and with the new ones folded in.
            agg = _strip_guards(agg, self.old_prints, self.run.formulas)
        return _fold(agg, [*keep, *self.new_where])

    def _expect(self, parts: list[str], site: dict[str, Any]) -> list[Any] | None:
        """What each column of the new conditions must resolve to once written: the relation of
        the select it goes into, and the column. Read from what was asked for, not from what is
        written, so that the check after the edit does not depend on the edit."""
        dialect = self.run.dialect
        binders = site.get('binders') or []
        known = _tables_of(site['text'], dialect)
        out = []
        for part in parts:
            tree = _parse(part, dialect)
            if tree is None:
                return None
            for column in tree.find_all(exp.Column):
                target: dict[str, Any] | None
                if column.table:
                    key = _qkey(column)
                    hits = [
                        b
                        for b in binders
                        if b.get('relation')
                        and (named := _form_key(b['relation'], dialect))
                        and key in {named[i:] for i in range(len(named))}
                    ]
                    target = hits[0] if len(hits) == 1 else None
                elif column.name in known:
                    old_key = _form_key(known[column.name].rstrip('.'), dialect)
                    target = _binding(binders, old_key, dialect) if old_key else None
                else:
                    target = binders[0] if len(binders) == 1 and not site['joined'] else None
                if target is None:
                    return None
                out.append((_ident(target, dialect), _colkey(column)))
        return sorted(out, key=repr)

    def _unresolved(self, files: dict[str, str]) -> dict[str, str]:
        """The rewritten items whose new conditions, read again from the files as written, do not
        resolve each column to the relation and column that was planned: the proof reads columns
        without their tables, so this is where a column that moved to another table is seen."""
        run = self.run
        dialect = run.dialect
        problems: dict[str, str] = {}
        for item in self.items:
            source = self.sources[item.id].source if item.id in self.sources else None
            if item.status != 'rewritten' or source is None:
                continue
            if source.scan not in ('sql', 'python'):
                continue
            text = files.get(source.path)
            if text is None:
                problems[item.id] = f'{source.path} is not among the files written'
                continue
            sites = _sites(source.scan, text)
            for edit in item.edits:
                if edit['clause'] not in ('where', 'when', 'select'):
                    continue
                # Edits that two implementations share are one edit.
                distinct = {(e['path'], e['start'], e['end'], e['new']) for e in self.edits}
                shift = sum(
                    len(new.encode()) - (end - start)
                    for path, start, end, new in distinct
                    if path == edit['path'] and start < edit['start']
                )
                begin = edit['start'] + shift
                end = begin + len(edit['new'].encode())
                if edit['clause'] == 'select':
                    inside = [
                        s for s in sites if s['kind'] == 'item' and s['start'] == begin and s['end'] == end
                    ]
                else:
                    inside = [
                        s
                        for s in sites
                        if s['kind'] == 'conjunct'
                        and s['clause'] in ('where', 'when')
                        and begin <= s['start'] < end
                    ]
                expected = self.expect.get((edit['path'], edit['start']))
                tree = _parse(edit['new'], dialect)
                if not inside or expected is None or tree is None or len({s['select'] for s in inside}) != 1:
                    problems[item.id] = (
                        f'the condition written at {edit["path"]}:{edit["line"]} cannot be found again '
                        'in the file as written, so its columns are not known to resolve as planned'
                    )
                    continue
                site = inside[0]
                binders = site.get('binders') or []
                items = {
                    str(s['alias']).lower()
                    for s in sites
                    if s['kind'] == 'item' and s['select'] == site['select'] and s['alias']
                }
                found = []
                for column in tree.find_all(exp.Column):
                    target: dict[str, Any] | None
                    if column.table:
                        target = _binding(binders, _qkey(column), dialect)
                    elif not site['joined'] and len(binders) == 1 and column.name.lower() not in items:
                        target = binders[0]
                    else:
                        target = None
                    if target is None:
                        problems[item.id] = (
                            f'after the edit, {column.sql(dialect=dialect)} at {edit["path"]}:{edit["line"]} '
                            'does not resolve to one table of its select'
                        )
                        break
                    found.append((_ident(target, dialect), _colkey(column)))
                else:
                    if sorted(found, key=repr) != expected:
                        problems[item.id] = (
                            f'after the edit, a column at {edit["path"]}:{edit["line"]} resolves to a '
                            'different table than the one planned'
                        )
        return problems

    def _prove(self, files: dict[str, str], build: Callable[[Path], Graph]) -> dict[str, Any]:
        run = self.run
        with tempfile.TemporaryDirectory(prefix='konstruct-redefine-') as scratch:
            before_root, after_root = Path(scratch) / 'before', Path(scratch) / 'after'
            shutil.copytree(run.root, before_root, ignore=_IGNORED, symlinks=True)
            shutil.copytree(run.root, after_root, ignore=_IGNORED, symlinks=True)
            for path, text in files.items():
                target, why = _reach(after_root, path)
                if target is None:
                    raise RedefineError(f'cannot prove an edit of {path}: {why}')
                target.write_bytes(text.encode('utf-8'))
            before, after = build(before_root), build(after_root)
            # The candidates of the build after the edits, read the way the first were, from the
            # files that build read.
            later = run.over(after, after_root)
            counterparts = {c.id: c for c in later.candidates()}
        unresolved = self._unresolved(files)
        for item in self.items:
            if item.status != 'rewritten' or item.language == 'definitions.yml':
                continue
            candidate = self.sources[item.id]
            found = counterparts.get(item.id)
            expected = self._expected(candidate)
            if found is None:
                item.proof = {
                    'identical': False,
                    'found': 'not found after the edit',
                    'expected': expected.sql(),
                }
                continue
            a = run.formulas.add(found.folded)
            b = run.formulas.add(expected)
            verdict = run.formulas.compare(a, b)
            item.proof = {
                'identical': bool(verdict.equal),
                'bound': f'identity test error bound {verdict.error_bound:.1e}' if verdict.equal else None,
                'witness': str(verdict.witness) if verdict.witness is not None else None,
                'found': found.folded.sql(dialect=run.dialect),
                'expected': expected.sql(dialect=run.dialect),
            }
            if item.id in unresolved:
                item.proof['identical'] = False
                item.proof['bound'] = None
                item.proof['witness'] = unresolved[item.id]
        self._prove_definition(after)
        return self._downstream(before, after)

    def _prove_definition(self, after: Graph) -> None:
        run = self.run
        for item in self.items:
            if item.language != 'definitions.yml' or item.status != 'rewritten':
                continue
            node = after.nodes.get(item.id)
            filters = [str(f) for f in (node.attrs.get('filters') if node else None) or []]
            trees = [_parse(f, run.dialect) for f in filters]
            found = [_bare(c) for t in trees if t is not None for c in _conjuncts(t)]
            expected = list(self.new_where)
            same = len(found) == len(expected) and all(
                run.formulas.compare(run.formulas.add(a), run.formulas.add(b)).equal
                for a, b in zip(sorted(found, key=str), sorted(expected, key=str), strict=True)
            )
            item.proof = {
                'identical': bool(same),
                'found': ' AND '.join(f.sql(dialect=run.dialect) for f in found),
                'expected': ' AND '.join(f.sql(dialect=run.dialect) for f in expected),
            }

    def _downstream(self, before: Graph, after: Graph) -> dict[str, Any]:
        rewritten = [i for i in self.items if i.status == 'rewritten' and i.id in before.nodes]
        fp_before = column_fingerprints(before)
        fp_after = column_fingerprints(after)
        # A source column that the new condition names is known to the build after the edit and was
        # not before: nothing was computed from it, so nothing changed.
        changed_ids = sorted(
            i
            for i in fp_before.keys() | fp_after.keys()
            if fp_before.get(i) != fp_after.get(i)
            and not (i not in before.nodes and not after.in_edges(i, 'derived_from'))
        )
        depends, exposures = _depends(before, [i.id for i in rewritten], strict=True)
        expected = set(depends)
        # What a rewritten column reads, before or after: a source column that it started or
        # stopped reading is read differently, which is the rewrite, not something else moving.
        read: dict[str, str] = {}
        for item in rewritten:
            for graph in (before, after):
                if item.id in graph.nodes:
                    for edge in graph.out_edges(item.id, 'derived_from'):
                        read.setdefault(edge.target, item.id)
        changed = []
        inputs = []
        unexpected = []
        for column_id in changed_ids:
            if column_id in expected:
                changed.append({'id': column_id, 'via': depends[column_id]})
            elif column_id in read and (column_id in before.nodes) != (column_id in after.nodes):
                inputs.append({'id': column_id, 'via': read[column_id]})
            else:
                unexpected.append(column_id)
        # The measure of an exposure is not a column: its exposure moves because it was rewritten.
        for item in self.items:
            if item.status == 'rewritten' and item.id not in before.nodes and '#' in item.id:
                owner = item.id.split('#', 1)[0]
                exposures.setdefault(owner, item.id)
        for column_id in changed_ids:
            for edge in before.out_edges(column_id, 'feeds') if column_id in before.nodes else []:
                target = before.nodes[edge.target]
                if target.kind == 'exposure':
                    exposures.setdefault(target.id, column_id)
        for entry in changed:
            for found, via in _depends(before, [str(entry['id'])])[1].items():
                exposures.setdefault(found, via)
        moved = [
            {'id': e, 'path': (before.nodes[e].path if e in before.nodes else '') or '', 'via': via}
            for e, via in sorted(exposures.items())
        ]
        total = sum(1 for n in before.nodes.values() if n.kind == 'column')
        return {
            'checked': total,
            'unchanged': total - len(changed_ids),
            'changed': changed,
            'inputs': inputs,
            'unexpected': unexpected,
            'exposures': moved,
        }


def _outside(old: str, edits: list[dict[str, Any]], new: str) -> bool:
    """Whether ``new`` is ``old`` except at the spans of ``edits``, each replaced by its text."""
    data, result = old.encode('utf-8'), new.encode('utf-8')
    at, out = 0, bytearray()
    for edit in sorted(edits, key=lambda e: e['start']):
        if edit['start'] < at or data[edit['start'] : edit['end']].decode('utf-8', 'replace') != edit['old']:
            return False
        out += data[at : edit['start']] + edit['new'].encode('utf-8')
        at = edit['end']
    out += data[at:]
    return bytes(out) == result


def _strip_guards(agg: exp.Expr, old: list[str], formulas: Formulas) -> exp.Expr:
    """``agg`` with each ``CASE WHEN`` guard that is one of the old conditions made unconditional,
    so that the new conditions can be folded in once."""
    tree = agg.copy()
    for case in list(tree.find_all(exp.Case)):
        branches = case.args.get('ifs') or []
        if len(branches) != 1 or case.args.get('default') is not None:
            continue
        parts = _conjuncts(branches[0].this)
        rest = [p for p in parts if formulas.fingerprint(formulas.add(p)) not in old]
        if len(rest) == len(parts):
            continue
        value = branches[0].args.get('true')
        if value is None:
            continue
        if rest:
            branches[0].set('this', functools.reduce(lambda a, b: exp.and_(a, b), [r.copy() for r in rest]))
        elif case.parent is not None:
            case.replace(value.copy())
        else:
            copied: exp.Expr = value.copy()
            return copied
    return tree


def _depends(graph: Graph, starts: list[str], strict: bool = False) -> tuple[dict[str, str], dict[str, str]]:
    """The columns that depend on the columns ``starts``, or on the rows of their relations, and
    the exposures that read them, each with the start it was reached from. With ``strict``, a column
    that aggregates the rows of a start's relation is expected to change only when it is a start
    itself: a sibling that is not an implementation changing is not something the edit was for."""
    columns: dict[str, str] = {}
    exposures: dict[str, str] = {}
    relations: dict[str, str] = {}
    queue: deque[tuple[str, str]] = deque()
    for start in starts:
        node = graph.nodes.get(start)
        if node is None:
            continue
        columns.setdefault(start, start)
        queue.append((start, start))
        parent = graph.parent_of(node) if node.kind == 'column' else None
        if parent is not None:
            relations.setdefault(parent.id, start)
            for sibling in graph.columns_of(parent.id):
                if strict and sibling.attrs.get('aggregates_rows') and sibling.id not in starts:
                    continue
                if sibling.id not in columns:
                    columns[sibling.id] = start
                    queue.append((sibling.id, start))
    while queue:
        current, via = queue.popleft()
        node = graph.nodes[current]
        steps: list[str] = []
        if node.kind == 'column':
            steps += [e.source for e in graph.in_edges(current, 'derived_from')]
            steps += [e.target for e in graph.out_edges(current, 'feeds')]
        else:
            steps += [e.target for e in graph.out_edges(current, 'feeds')]
        for nxt in steps:
            target = graph.nodes.get(nxt)
            if target is None:
                continue
            if target.kind == 'column':
                if nxt not in columns:
                    columns[nxt] = via
                    queue.append((nxt, via))
            elif target.kind == 'exposure':
                exposures.setdefault(nxt, via)
            elif target.kind in ('model', 'table', 'snapshot', 'source', 'seed') and nxt not in relations:
                relations[nxt] = via
                queue.append((nxt, via))
                for column in graph.columns_of(nxt):
                    if column.attrs.get('row_reading') and column.id not in columns:
                        columns[column.id] = via
                        queue.append((column.id, via))
    return columns, exposures

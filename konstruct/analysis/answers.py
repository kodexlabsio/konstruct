"""Numbers an answer may cite: queries Konstruct checked and ran, kept as results by id.

``konstruct ask``, ``konstruct agent`` and the ``verify_answer`` MCP tool share this module. A
query reaches the data only through :class:`Runner`, which:

1. checks the SQL with ``check_sql`` against the governed definitions (a metric asked for by name
   is compiled by ``compile_metric``, which applies the filters its definition requires), and
   keeps the verdict with the result, so a deviation is stated wherever the number is shown;
2. parses it as exactly one query that only reads (:func:`~konstruct.analysis.verify.read_only_query`);
3. runs it in verify's sandbox: an in-memory DuckDB with the warehouse file attached read-only,
   or a Postgres transaction that is rolled back, with no access to other files, URLs or
   extensions and its configuration locked. A relation the warehouse holds is read from it; a
   model it does not hold (a project whose models are not built, or whose sources are data
   files) is composed down to its sources from the project's own SQL, as ``verify --why`` does,
   and each data file it reads is copied, opened without following a link, into a private
   directory that is the only one DuckDB may read;
4. keeps the first :data:`MAX_ROWS` rows, under a time limit, as a result with an id
   (``r1``, ``r2``), its SQL, the SQL run, the definitions it rests on, the check's verdict and
   the source columns it reads, by lineage;
5. marks each column no value read from a relation reaches (``select 99999.99``,
   ``sum(x) * 0 + 12345``) or that a literal of the query moves (``sum(x) + 1000``) as a constant
   of the query, which the guard does not let an answer show as computed.

A query loads a data file only when the project's own SQL reads it or it is a seed, and never one
whose path is hidden, in an output directory or named as a file that may hold a credential (the
rules are the core's, ``src/answers/``).

The values of a result are what :mod:`konstruct.analysis.guard` lets an answer cite.
"""

from __future__ import annotations

import datetime as dt
import math
import os
import re
import shutil
import tempfile
import time
from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any

from konstruct.analysis.query import QueryError

if TYPE_CHECKING:
    from sqlglot import exp

    from konstruct.interfaces.project import Project

__all__ = [
    'MAX_ROWS',
    'AnswerCheck',
    'Ledger',
    'Result',
    'Runner',
    'verify_answer',
    'write_private',
]

FORMAT_VERSION = 1
"""The version of the ``verify_answer`` document."""
MAX_ROWS = 1000
"""The most rows of a result kept."""
SHOWN_ROWS = 50
"""The most rows of a result shown to a model."""
MAX_SQL = 100_000
"""The longest SQL a tool runs, in characters."""
QUERY_SECONDS = 120.0
"""How long one query may run before it is stopped."""
MAX_RESULTS = 200
"""The most results one conversation keeps."""
MAX_ANSWER = 64_000
"""The longest answer ``verify_answer`` reads, in characters."""
MAX_QUERIES = 20
"""The most queries ``verify_answer`` reruns."""
MEMORY_LIMIT = '2GB'
"""The memory DuckDB may use while it runs a query."""
FILE_BYTES = 256 << 20
"""The largest data file copied for a query."""
FILES_BYTES = 1 << 30
"""The most bytes of data files copied for one query."""
MAX_FILES = 1000
"""The most data files one query may read."""

_NAME = re.compile(r'[a-z_][a-z0-9_$]*')


def _plain(value: Any) -> Any:
    """``value`` as JSON holds it: a decimal as a number, a date or time as ISO text, an integer
    past 64 bits as text."""
    if isinstance(value, Decimal):
        number = float(value)
        return int(value) if value == value.to_integral_value() and abs(number) < 2**53 else number
    if isinstance(value, (dt.date, dt.datetime, dt.time)):
        return value.isoformat()
    if isinstance(value, dt.timedelta):
        return str(value)
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, (bytes, bytearray, memoryview)):
        return f'<{len(bytes(value))} bytes>'
    if isinstance(value, int) and not isinstance(value, bool) and not -(2**63) <= value < 2**64:
        # A HUGEINT past what JSON readers take as an integer: kept exactly, as text.
        return str(value)
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    return str(value)


def _number(value: Any) -> float | None:
    """``value`` as a number an answer may cite, or None: booleans, text and dates are not."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float, Decimal)):
        number = float(value)
        return number if math.isfinite(number) else None
    return None


@dataclass
class Result:
    """A query Konstruct checked and ran, kept by id."""

    id: str
    sql: str
    """The SQL asked for, or compiled from the metric asked for."""
    ran: str = ''
    """The SQL Konstruct ran: the relations named as the sandbox holds them, and models composed
    down to their sources where the warehouse does not hold them."""
    how: str = ''
    """``warehouse`` (read from the relations the warehouse holds) or ``composed`` (computed
    from the sources by the project's own SQL)."""
    engine: str = ''
    """What it ran on: the warehouse, the seeds or the data files read."""
    columns: list[str] = field(default_factory=list)
    keys: list[str] = field(default_factory=list)
    """Each column's name in a reference: its name in lower case, or ``c<n>`` for a name that is
    not one word."""
    rows: list[list[Any]] = field(default_factory=list)
    row_count: int = 0
    truncated: bool = False
    """Whether there were more rows than :data:`MAX_ROWS`; only those were kept."""
    metric: str | None = None
    """The metric asked for by name, when it was."""
    purpose: str | None = None
    """What the model said the query is for."""
    passed: bool = False
    """Whether ``check_sql`` passed it: checked, with no error against an approved definition."""
    findings: list[dict[str, Any]] = field(default_factory=list)
    """``check_sql``'s findings, each with its rule, severity, message and fix."""
    corrected: str | None = None
    """The SQL with the governed fixes applied, when check_sql had one."""
    definitions: list[dict[str, Any]] = field(default_factory=list)
    """The governed definitions it rests on: name, definition, status, required filters, unit."""
    lineage: list[str] = field(default_factory=list)
    """The source columns its columns are computed from."""
    constants: list[str] = field(default_factory=list)
    """The keys of the columns the query states rather than reads: no value read from a relation
    reaches them, or a literal of the query moves them by more than a change of unit."""
    notes: list[str] = field(default_factory=list)
    seconds: float = 0.0

    def values(self) -> list[tuple[str, float]]:
        """Each numeric value by the key a reference names it with: ``r1.revenue[2]`` for row 2,
        and ``r1.revenue`` when there is one row, ``r1`` when there is one value."""
        found: list[tuple[str, float]] = []
        for index, row in enumerate(self.rows, start=1):
            for key, cell in zip(self.keys, row, strict=True):
                number = _number(cell)
                if number is None:
                    continue
                if len(self.rows) == 1:
                    found.append((f'{self.id}.{key}', number))
                found.append((f'{self.id}.{key}[{index}]', number))
        if len(self.rows) == 1 and len(self.keys) == 1 and found:
            found.insert(0, (self.id, found[0][1]))
        return found

    def constant_values(self) -> list[str]:
        """The keys of :meth:`values` that are constants of the query."""
        if not self.constants:
            return []
        stated = set(self.constants)
        return [
            key
            for key, _ in self.values()
            if key == self.id or key.split('.', 1)[1].split('[', 1)[0] in stated
        ]

    def references(self) -> list[str]:
        """How to cite its values, as examples for a model."""
        if len(self.rows) == 1:
            numeric = [k for k, v in zip(self.keys, self.rows[0], strict=True) if _number(v) is not None]
            return (
                [f'{{{{{self.id}}}}}']
                if len(self.keys) == 1 and numeric
                else [f'{{{{{self.id}.{k}}}}}' for k in numeric]
            )
        return [f'{{{{{self.id}.{k}[N]}}}} for row N' for k in self.keys]

    def to_dict(self) -> dict[str, Any]:
        return {
            'id': self.id,
            'sql': self.sql,
            'ran': self.ran,
            'how': self.how,
            'engine': self.engine,
            'metric': self.metric,
            'purpose': self.purpose,
            'columns': self.columns,
            'keys': self.keys,
            'rows': self.rows,
            'row_count': self.row_count,
            'truncated': self.truncated,
            'check': {'passed': self.passed, 'findings': self.findings, 'corrected': self.corrected},
            'definitions': self.definitions,
            'lineage': self.lineage,
            'constants': self.constants,
            'notes': self.notes,
            'seconds': round(self.seconds, 4),
        }

    def for_model(self) -> dict[str, Any]:
        """What a model is shown: the rows it may cite, how to cite them and the check's verdict."""
        shown = self.rows[:SHOWN_ROWS]
        return {
            'result': self.id,
            'how_to_cite': self.references(),
            'columns': self.keys,
            'rows': [{'row': i, **dict(zip(self.keys, r, strict=True))} for i, r in enumerate(shown, 1)],
            'row_count': self.row_count,
            'rows_shown': len(shown),
            'truncated': self.truncated,
            'check_sql': {
                'passed': self.passed,
                'findings': [
                    {k: f[k] for k in ('rule', 'severity', 'message', 'fix') if f.get(k)}
                    for f in self.findings
                ],
                'corrected': self.corrected,
            },
            'definitions': [
                {k: d[k] for k in ('name', 'definition', 'status', 'filters', 'unit', 'currency') if d.get(k)}
                for d in self.definitions
            ],
            'sql': self.ran or self.sql,
            'constants': self.constants,
            'notes': self.notes,
        }


class Ledger:
    """The results of one conversation, by id."""

    def __init__(self, prefix: str = 'r') -> None:
        self.prefix = prefix
        self.results: dict[str, Result] = {}

    def next_id(self) -> str:
        if len(self.results) >= MAX_RESULTS:
            raise QueryError(f'this conversation already holds {MAX_RESULTS} results')
        return f'{self.prefix}{len(self.results) + 1}'

    def add(self, result: Result) -> Result:
        self.results[result.id] = result
        return result

    def values(self) -> list[tuple[str, float]]:
        return [pair for result in self.results.values() for pair in result.values()]

    def constants(self) -> list[str]:
        """The keys of the values that are constants of their query."""
        return [key for result in self.results.values() for key in result.constant_values()]

    def result_of(self, key: str) -> Result | None:
        """The result a value's key (``r3.revenue[2]``) belongs to."""
        return self.results.get(key.split('.', 1)[0].split('[', 1)[0])


def _column_keys(names: Sequence[str]) -> list[str]:
    keys: list[str] = []
    for index, name in enumerate(names, start=1):
        key = name.lower()
        if not _NAME.fullmatch(key) or key in keys:
            key = f'c{index}'
        keys.append(key)
    return keys


def _first_line(error: BaseException) -> str:
    text = str(error).strip()
    return text.splitlines()[0][:300] if text else type(error).__name__


_ARITHMETIC = {'Add': '+', 'Sub': '-', 'Mul': '*', 'Div': '/', 'IntDiv': '/', 'Mod': '%'}
"""sqlglot's arithmetic, by class name, as the core's origin trees write it."""
_MAX_TREE = 2_000
"""The most nodes read out of one query for its columns' origins; past it, none is marked."""


class _Trees:
    """The origin tree of each column a query returns (see ``src/answers/``), each reference to a
    CTE, a subquery or an earlier alias of the same select followed to the expression that computes
    it. A column of a relation, or one this reading cannot follow, is data."""

    def __init__(self) -> None:
        self.nodes = 0

    def query(
        self, query: exp.Expr, ctes: Mapping[str, list[tuple[str, Any]]]
    ) -> list[tuple[str, Any]] | None:
        """Each column of ``query`` by name, with its tree; None where the columns are not known
        (a ``*`` of a relation)."""
        from sqlglot import exp

        if isinstance(query, exp.Subquery):
            return self.query(query.this, ctes)
        scope = dict(ctes)
        with_ = query.args.get('with') or query.args.get('with_')
        if isinstance(with_, exp.With):
            for cte in with_.expressions:
                found = self.query(cte.this, scope)
                if found is not None:
                    columns = [c.name for c in cte.args['alias'].columns] if cte.args.get('alias') else []
                    if columns and len(columns) == len(found):
                        found = [(name, tree) for name, (_, tree) in zip(columns, found, strict=True)]
                    scope[cte.alias_or_name.lower()] = found
                else:
                    scope.pop(cte.alias_or_name.lower(), None)
        if isinstance(query, exp.SetOperation):
            left, right = self.query(query.left, scope), self.query(query.right, scope)
            if left is None or right is None or len(left) != len(right):
                return None
            return [(name, ['union', [a, b]]) for (name, a), (_, b) in zip(left, right, strict=True)]
        if not isinstance(query, exp.Select):
            return None
        sources: dict[str, list[tuple[str, Any]] | None] = {}
        order: list[str] = []
        for source in [query.args.get('from') or query.args.get('from_'), *(query.args.get('joins') or [])]:
            if source is None:
                continue
            this = source.this
            alias = this.alias_or_name.lower()
            if isinstance(this, exp.Subquery):
                sources[alias] = self.query(this.this, scope)
            elif isinstance(this, exp.Table) and not this.db and this.name.lower() in scope:
                sources[alias] = scope[this.name.lower()]
            else:
                sources[alias] = None
            order.append(alias)
        made: list[tuple[str, Any]] = []
        for projection in query.expressions:
            if isinstance(projection, exp.Star) or (
                isinstance(projection, exp.Column) and isinstance(projection.this, exp.Star)
            ):
                table = projection.table.lower() if isinstance(projection, exp.Column) else ''
                for alias in [table] if table else order:
                    starred = sources.get(alias)
                    if starred is None:
                        return None
                    made.extend(starred)
                continue
            made.append((projection.alias_or_name, self.tree(projection, sources, made)))
        return made

    def tree(
        self,
        node: exp.Expr,
        sources: Mapping[str, list[tuple[str, Any]] | None],
        earlier: Sequence[tuple[str, Any]] = (),
    ) -> Any:
        from sqlglot import exp

        self.nodes += 1
        if self.nodes > _MAX_TREE:
            raise RecursionError('the query is too large to read its columns')
        if isinstance(node, (exp.Alias, exp.Paren, exp.Cast, exp.TryCast, exp.Window)):
            return self.tree(node.this, sources, earlier)
        if isinstance(node, exp.Column):
            return self._column(node, sources, earlier)
        if isinstance(node, exp.Literal):
            if node.is_string:
                return ['lit', None]
            try:
                return ['lit', float(node.this)]
            except ValueError:
                return ['lit', None]
        if isinstance(node, (exp.Null, exp.Boolean, exp.DataType, exp.Var, exp.Identifier)):
            return ['lit', None]
        if isinstance(node, exp.Star):
            return ['rows']
        if isinstance(node, exp.Neg):
            return ['neg', self.tree(node.this, sources, earlier)]
        name = type(node).__name__
        if name in _ARITHMETIC:
            return [
                'op',
                _ARITHMETIC[name],
                self.tree(node.this, sources, earlier),
                self.tree(node.expression, sources, earlier),
            ]
        if isinstance(node, exp.Case):
            conditions, results = [], []
            if node.this is not None:
                conditions.append(self.tree(node.this, sources, earlier))
            for branch in node.args.get('ifs') or []:
                conditions.append(self.tree(branch.this, sources, earlier))
                results.append(self.tree(branch.args['true'], sources, earlier))
            default = node.args.get('default')
            results.append(self.tree(default, sources, earlier) if default is not None else ['lit', None])
            return ['case', conditions, results]
        if isinstance(node, exp.If):
            false = node.args.get('false')
            return [
                'case',
                [self.tree(node.this, sources, earlier)],
                [
                    self.tree(node.args['true'], sources, earlier),
                    self.tree(false, sources, earlier) if false is not None else ['lit', None],
                ],
            ]
        if isinstance(node, exp.Subquery):
            found = self.query(node.this, {})
            return found[0][1] if found and len(found) == 1 else ['col']
        if isinstance(node, (exp.Exists, exp.Query)):
            return ['col']
        args = [self.tree(child, sources, earlier) for child in node.iter_expressions()]
        if isinstance(node, exp.AggFunc):
            return ['agg', node.key, args]
        return ['fn', node.name if isinstance(node, exp.Anonymous) else node.key, args]

    def _column(
        self,
        column: exp.Column,
        sources: Mapping[str, list[tuple[str, Any]] | None],
        earlier: Sequence[tuple[str, Any]],
    ) -> Any:
        name, table = column.name.lower(), column.table.lower()
        for alias, columns in sources.items():
            if (table and alias != table) or columns is None:
                continue
            for found, tree in columns:
                if found.lower() == name:
                    return tree
        if not table and all(columns is not None for columns in sources.values()):
            # A lateral alias: an earlier column of the same select, where no relation may hold it.
            for found, tree in reversed(earlier):
                if found.lower() == name:
                    return tree
        return ['col']


def _origins(tree: exp.Expr, count: int) -> list[str]:
    """Each of the ``count`` columns of ``tree``'s result: ``data``, ``chosen`` or ``constant``.
    Every column is data where the query's columns cannot be followed."""
    import json

    from konstruct import _core

    try:
        columns = _Trees().query(tree, {})
    except RecursionError:
        columns = None
    if columns is None or len(columns) != count:
        return ['data'] * count
    try:
        return list(_core.answers_origins(json.dumps([t for _, t in columns])))
    except ValueError:
        return ['data'] * count


class _Engine:
    """verify's sandbox for one query: an in-memory DuckDB with the warehouse file attached
    read-only, the seeds it lacks read from their CSV files, and the data files the query reads
    copied into a private directory first. Nothing runs on it until :meth:`lock` has locked its
    configuration."""

    def __init__(
        self,
        warehouse: Path | None,
        root: Path,
        seeds: Mapping[str, Any],
        named: AbstractSet[str] = frozenset(),
    ) -> None:
        import duckdb

        from konstruct.analysis.seedfiles import load_seeds, seed_database
        from konstruct.analysis.verify import _literal

        self.root = root
        self.named = named
        """The data files :meth:`load` may read, relative to ``root``."""
        self.con = duckdb.connect()
        self.con.execute(f'SET memory_limit = {_literal(MEMORY_LIMIT)}')
        self.con.execute('SET threads = 2')
        self.files_dir = Path(tempfile.mkdtemp(prefix='konstruct-ask-files-')).resolve()
        seeds_dir = Path(tempfile.mkdtemp(prefix='konstruct-ask-seeds-')).resolve()
        allowed = [str(seed_database(seeds_dir))]
        if warehouse is not None:
            allowed += [str(warehouse.resolve()), f'{warehouse.resolve()}.wal']
        for setting in ('autoinstall_known_extensions', 'autoload_known_extensions'):
            self.con.execute(f'SET {setting} = false')
        self.con.execute(f'SET allowed_paths = [{", ".join(_literal(p) for p in allowed)}]')
        self.con.execute(f'SET allowed_directories = [{_literal(str(self.files_dir) + os.sep)}]')
        self.con.execute('SET enable_external_access = false')
        self.database = ''
        self.labels: list[str] = []
        if warehouse is not None:
            self.con.execute(f'ATTACH {_literal(str(warehouse))} (READ_ONLY)')
            row = self.con.execute(
                'SELECT database_name FROM duckdb_databases() WHERE path = ?', [str(warehouse.resolve())]
            ).fetchone()
            self.database = (row[0] if row else warehouse.stem).lower()
            self.labels.append(warehouse.name)
        wanted = {key: seed for key, seed in seeds.items() if self._in_warehouse(key) is None}
        self.seeds: dict[str, str] = {}
        if wanted:
            self.seeds, _ = load_seeds(self.con, root, wanted, memory_limit=MEMORY_LIMIT, directory=seeds_dir)
            if self.seeds:
                self.labels.append(f'the seeds {", ".join(sorted(k.rsplit(".", 1)[-1] for k in self.seeds))}')
        shutil.rmtree(seeds_dir, ignore_errors=True)
        self.files: dict[str, str] = {}
        self.copied = 0
        self.locked = False

    @property
    def label(self) -> str:
        return ', '.join(self.labels) if self.labels else 'no warehouse'

    def _in_warehouse(self, key: str) -> str | None:
        from konstruct.analysis.verify import quote

        if not self.database:
            return None
        parts = key.lower().split('.')
        candidates = [parts] if len(parts) == 3 else [[self.database, *parts], [self.database, 'main', key]]
        for candidate in candidates:
            if len(candidate) != 3 or candidate[0] != self.database:
                continue
            row = self.con.execute(
                'SELECT table_catalog, table_schema, table_name FROM information_schema.tables '
                'WHERE lower(table_catalog) = ? AND lower(table_schema) = ? AND lower(table_name) = ? LIMIT 1',
                candidate,
            ).fetchone()
            if row:
                return '.'.join(quote(str(p)) for p in row)
        return None

    def table(self, key: str) -> str | None:
        """The relation ``key`` as the sandbox names it, or None when it holds no such relation."""
        return self.seeds.get(key) or self.files.get(key) or self._in_warehouse(key)

    def load(self, key: str, call: exp.Expr, paths: Sequence[str]) -> str:
        """Copy the data files of ``paths`` (relative to the project, globs allowed) into the
        private directory and read them with ``call``, the table function as the query wrote it,
        into a table; returns its name. Each file must be one of :attr:`named`, and one the core's
        rules let a query read: not hidden, not in an output directory, not named as a credential,
        and a data file by its kind."""
        from sqlglot import exp

        from konstruct import _core
        from konstruct.analysis.seedfiles import read_seed

        if key in self.files:
            return self.files[key]
        if self.locked:
            raise QueryError('the sandbox is locked before the data files were read')
        mapping: dict[str, str] = {}
        for pattern in paths:
            refused = _core.answers_refusal(pattern, 'data')
            if refused is not None:
                raise QueryError(refused)
            matched = (
                sorted(self.root.glob(pattern)) if any(c in pattern for c in '*?[') else [self.root / pattern]
            )
            if len(matched) > MAX_FILES:
                raise QueryError(f'{pattern} matches more than {MAX_FILES} files')
            for path in matched:
                relative = path.relative_to(self.root).as_posix()
                refused = _core.answers_refusal(relative, 'data')
                if refused is not None:
                    raise QueryError(refused)
                if relative not in self.named:
                    raise QueryError(
                        f'{relative} is not a data file the project reads: a query loads only the files '
                        "the project's own SQL reads and its seeds"
                    )
                try:
                    data = read_seed(self.root, relative)
                except OSError as error:
                    raise QueryError(f'cannot read the data file {relative}: {_first_line(error)}') from error
                self.copied += len(data)
                if len(data) > FILE_BYTES or self.copied > FILES_BYTES:
                    raise QueryError(f'the data files this query reads are larger than {FILES_BYTES:,} bytes')
                target = self.files_dir / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                _write_private(target, data)
            mapping[pattern] = str(self.files_dir / pattern)
        call = call.copy().transform(
            lambda node: (
                exp.Literal.string(mapping[node.this])
                if isinstance(node, exp.Literal) and node.is_string and node.this in mapping
                else node
            )
        )
        name = f'kp_files.f{len(self.files)}'
        self.con.execute('CREATE SCHEMA IF NOT EXISTS kp_files')
        try:
            self.con.execute(f'CREATE TABLE {name} AS SELECT * FROM {call.sql(dialect="duckdb")}')
        except Exception as error:  # a file DuckDB cannot read as the query asks
            raise QueryError(f'cannot read {", ".join(paths)}: {_first_line(error)}') from error
        self.files[key] = name
        if 'the data files' not in self.labels:
            self.labels.append('the data files')
        return name

    def lock(self) -> None:
        self.con.execute('SET lock_configuration = true')
        self.locked = True
        shutil.rmtree(self.files_dir, ignore_errors=True)

    def run(self, sql: str, seconds: float) -> tuple[list[str], list[tuple[Any, ...]]]:
        from konstruct.analysis.twin_plan import within
        from konstruct.analysis.verify import _run

        if not self.locked:
            raise QueryError('the sandbox is not locked')
        with within(self.con, 'the query', seconds):
            return _run(self.con, sql, limit=MAX_ROWS)

    def close(self) -> None:
        self.con.close()
        shutil.rmtree(self.files_dir, ignore_errors=True)


def _write_private(path: Path, data: bytes) -> None:
    """Write ``data`` to a new file at ``path``, readable by its owner alone, never through a link."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0)
    descriptor = os.open(path, flags, 0o600)
    with os.fdopen(descriptor, 'wb') as file:
        file.write(data)


def write_private(path: Path, data: bytes) -> None:
    """Put ``data`` at ``path`` whole, readable by its owner alone: written to a new file beside it,
    never through a link, then moved into place."""
    staged = path.with_name(f'.{path.name}.{os.getpid()}.tmp')
    staged.unlink(missing_ok=True)
    try:
        _write_private(staged, data)
        staged.replace(path)
    finally:
        staged.unlink(missing_ok=True)


class Runner:
    """Checks and runs queries for one conversation over one project, read-only."""

    def __init__(
        self,
        project: Project,
        *,
        warehouse: str | Path | None = None,
        seconds: float = QUERY_SECONDS,
        prefix: str = 'r',
        root: Path | None = None,
        compose: bool = False,
    ) -> None:
        self.project = project
        self.compose = compose
        """Compute every relation the project's SQL builds from that SQL, never from the warehouse's
        copy of it: what ``konstruct agent`` compares, before and after a change."""
        self.warehouse = warehouse
        self.seconds = seconds
        self.ledger = Ledger(prefix)
        self.root = root or project.root
        self._found: dict[str, Any] | None = None
        self._named: set[str] | None = None

    @property
    def dialect(self) -> str:
        found = self.project.graph.meta.get('dialect')
        return found if isinstance(found, str) and found else 'duckdb'

    def metric(
        self,
        metric: str,
        *,
        by: Sequence[str] = (),
        where: Sequence[str] = (),
        since: str | None = None,
        until: str | None = None,
        purpose: str | None = None,
    ) -> Result:
        """Compile a metric by its governed definition and run it."""
        compiled = self.project.compile_metric(metric, by=by, where=where, since=since, until=until)
        if compiled.sql is None:
            reasons = '; '.join(f'{r.item}: {r.reason}' for r in compiled.refused)
            raise QueryError(
                f'{metric} cannot be compiled from its governed definition ({reasons}); '
                'write the SQL and pass it as sql, and check_sql will say how it deviates'
            )
        result = self.sql(compiled.sql, purpose=purpose)
        result.metric = compiled.metric or metric
        for item in compiled.filters:
            how = item.applied or 'the SQL of the column it reads'
            result.notes.append(f'the definition requires {item.filter}, applied as {how}')
        return result

    def sql(self, sql: str, *, purpose: str | None = None, check: bool = True) -> Result:
        """Check ``sql`` against the governed definitions and run it. ``check=False`` runs it
        unchecked, for a query Konstruct wrote itself."""
        from konstruct.analysis.verify import read_only_query
        from konstruct.core.formats import document

        if len(sql) > MAX_SQL:
            raise QueryError(f'the SQL is longer than {MAX_SQL:,} characters')
        try:
            tree = read_only_query(sql, self.dialect)
        except ValueError as error:
            raise QueryError(f'only one query that reads is run: {error}') from error
        except Exception as error:  # sqlglot cannot parse it
            raise QueryError(f'the SQL cannot be read: {_first_line(error)}') from error
        started = time.perf_counter()
        result = Result(self.ledger.next_id(), sql, purpose=purpose)
        if check:
            checked = self.project.check_sql(sql)
            result.passed = checked.passed
            result.findings = [
                {
                    k: v
                    for k, v in document(f).items()
                    if k in ('rule', 'severity', 'message', 'fix', 'term', 'column')
                }
                for f in checked.findings
            ]
            result.corrected = checked.corrected
            result.definitions = self._definitions(checked.terms, tree)
            result.lineage = self._lineage(tree)
        else:
            result.passed = True
        self._execute(tree, result)
        origins = _origins(tree, len(result.keys))
        result.constants = [key for key, origin in zip(result.keys, origins, strict=True) if origin != 'data']
        if result.constants:
            result.notes.append(
                f'{", ".join(result.constants)}: stated by the query, not read from the data; an answer '
                'may show such a value only where the question states it'
            )
        result.seconds = time.perf_counter() - started
        return self.ledger.add(result)

    def _definitions(self, terms: Sequence[str], tree: exp.Expr) -> list[dict[str, Any]]:
        from konstruct.analysis.memory import _term_digest, _term_node
        from konstruct.core.formats import document

        names = list(dict.fromkeys(terms))
        graph = self.project.graph
        # The terms bound to the columns the query reads, as well as those check_sql named.
        for column in self._columns(tree):
            for edge in graph.in_edges(column.id, 'defines'):
                term = graph.nodes.get(edge.source)
                if term is not None and term.name not in names:
                    names.append(term.name)
        found: list[dict[str, Any]] = []
        for name in names[:20]:
            try:
                terms_found = document(self.project.define(name)).get('terms', [])
            except QueryError:
                continue
            for term in terms_found[:1]:
                found.append(
                    {
                        k: term.get(k)
                        for k in (
                            'name',
                            'definition',
                            'status',
                            'owner',
                            'filters',
                            'grain',
                            'unit',
                            'currency',
                            'path',
                            'line',
                        )
                        if term.get(k) not in (None, [], '')
                    }
                )
                # What the definition said and required when the result was computed, pinned as the
                # crew's memory pins it, so a ledger of runs can tell later that it has changed.
                node = _term_node(graph, str(term.get('name') or ''))
                if node is not None:
                    found[-1]['fact'] = f'term:{node.id}'
                    found[-1]['digest'] = _term_digest(node)
        return found

    def _relations(self, tree: exp.Expr) -> list[Any]:
        """The graph's relations the query reads: its tables and data files, not its CTEs."""
        from sqlglot import exp

        from konstruct.analysis.verify import defaults
        from konstruct.core.sql import file_relation, table_key

        graph = self.project.graph
        catalog, schema = defaults(graph)
        ctes = {c.alias_or_name.lower() for c in tree.find_all(exp.CTE)}
        relations = []
        for table in tree.find_all(exp.Table):
            files = file_relation(table, self.dialect) if not table.name else None
            if files is not None:
                node = graph.node_for_relation(files[0])
            elif table.name and not (not table.db and table.name.lower() in ctes):
                node = graph.node_for_reading(table_key(table, catalog, schema).lower())
            else:
                node = None
            if node is not None:
                relations.append(node)
        return relations

    def _columns(self, tree: exp.Expr) -> list[Any]:
        """The graph's columns the query names, of the relations it reads."""
        from sqlglot import exp

        graph = self.project.graph
        relations = self._relations(tree)
        names = {c.name.lower() for c in tree.find_all(exp.Column)}
        found = []
        for relation in relations:
            for column in graph.columns_of(relation.id):
                if column.name.lower() in names:
                    found.append(column)
        return found

    def _lineage(self, tree: exp.Expr) -> list[str]:
        graph = self.project.graph
        sources: list[str] = []
        for column in self._columns(tree):
            steps = graph.trace(column)
            leaves = [
                s.node
                for s in steps
                if s.node.kind == 'column'
                and s.node.id != column.id
                and not graph.out_edges(s.node.id, 'derived_from')
            ]
            if not leaves:
                # A column with nothing upstream is a source only where no SQL of the project
                # builds its relation; a count of rows, say, reads no column.
                parent = graph.parent_of(column)
                if parent is None or parent.kind == 'model' or self._builds(parent.relation):
                    continue
                leaves = [column]
            for leaf in leaves:
                label = graph.label(leaf)
                if label not in sources:
                    sources.append(label)
        return sources[:100]

    def _builds(self, relation: str | None) -> bool:
        """Whether SQL of the project builds ``relation``."""
        from konstruct.analysis.twin import queries_of

        if self._found is None:
            self._found = queries_of(self.project.graph, self.root)
        return bool(relation) and str(relation).lower() in {k.lower() for k in self._found}

    def forget(self) -> None:
        """Read the project's SQL and data files again on the next query: its files changed."""
        self._found = None
        self._named = None

    def named(self) -> set[str]:
        """The data files a query may load, relative to the root: those the project's own SQL reads
        (the graph's file relations) and its seeds."""
        from konstruct.analysis.seedfiles import seed_files
        from konstruct.core.sql import is_local_path

        if self._named is None:
            named = {seed.path for seed in seed_files(self.project.graph, self.root).values()}
            for node in self.project.graph.nodes.values():
                if node.kind != 'file':
                    continue
                for pattern in node.attrs.get('paths') or []:
                    if not is_local_path(pattern) or '..' in Path(pattern).parts:
                        continue
                    if any(c in pattern for c in '*?['):
                        named.update(
                            p.relative_to(self.root).as_posix()
                            for p in sorted(self.root.glob(pattern))[:MAX_FILES]
                            if p.is_file()
                        )
                    else:
                        named.add(Path(pattern).as_posix())
            self._named = named
        return self._named

    def _target(self) -> tuple[Path | None, str | None]:
        """The DuckDB file, or the Postgres URL, the project's warehouse is; neither when none is
        found."""
        try:
            target = self.project._target(self.warehouse)
        except QueryError:
            if self.warehouse is not None:
                raise
            return None, None
        if not isinstance(target, str):
            raise QueryError('ask reads a DuckDB or Postgres warehouse; a sampled warehouse is not read')
        if target.startswith(('postgres://', 'postgresql://')) or 'host=' in target or 'dbname=' in target:
            return None, target
        return Path(target), None

    def _execute(self, tree: exp.Expr, result: Result) -> None:
        from konstruct.analysis.seedfiles import seed_files

        warehouse, postgres = self._target()
        if postgres is not None:
            self._execute_postgres(tree, result, postgres)
            return
        engine = _Engine(warehouse, self.root, seed_files(self.project.graph, self.root), self.named())
        try:
            ran, how = self._plan(tree, engine)
            engine.lock()
            result.engine = engine.label
            names, rows = engine.run(ran, self.seconds)
        except QueryError:
            raise
        except Exception as error:  # the database refused the query
            raise QueryError(f'the query failed: {_first_line(error)}') from error
        finally:
            engine.close()
        self._keep(result, ran, how, names, rows)

    def _execute_postgres(self, tree: exp.Expr, result: Result, dsn: str) -> None:
        from konstruct.analysis.verify import PostgresEngine

        engine = PostgresEngine(dsn)
        ran = tree.sql(dialect='postgres')
        con = engine.con
        try:
            # verify's read-only subtransaction, with this conversation's time limit, and only the
            # rows kept fetched.
            con.execute('SAVEPOINT kp_ask')
            try:
                con.execute('SET LOCAL transaction_read_only = on')
                con.execute(f'SET LOCAL statement_timeout = {round(self.seconds * 1000)}')
                cursor = con.execute(ran)
                names = [d.name.lower() for d in cursor.description or []]
                rows = list(cursor.fetchmany(MAX_ROWS + 1))
            finally:
                con.execute('ROLLBACK TO SAVEPOINT kp_ask')
                con.execute('RELEASE SAVEPOINT kp_ask')
        except Exception as error:  # the database refused the query
            raise QueryError(f'the query failed: {_first_line(error)}') from error
        finally:
            engine.close()
        result.engine = engine.label
        self._keep(result, ran, 'warehouse', names, rows)

    def _keep(
        self, result: Result, ran: str, how: str, names: list[str], rows: list[tuple[Any, ...]]
    ) -> None:
        result.ran, result.how = ran, how
        result.columns = list(names)
        result.keys = _column_keys(names)
        result.truncated = len(rows) > MAX_ROWS
        result.rows = [[_plain(v) for v in row] for row in rows[:MAX_ROWS]]
        result.row_count = len(result.rows)
        if result.truncated:
            result.notes.append(f'only the first {MAX_ROWS} rows were kept')

    def _plan(self, tree: exp.Expr, engine: _Engine) -> tuple[str, str]:
        """The SQL to run on ``engine`` and how it reads the data: each relation from the
        warehouse where it holds it, and otherwise composed down to sources from the project's
        SQL, with each data file loaded."""
        from sqlglot import exp

        from konstruct.analysis.twin import queries_of
        from konstruct.analysis.verify import Candidate, defaults, rewrite
        from konstruct.analysis.why import _Composer
        from konstruct.core.graph import Node
        from konstruct.core.sql import file_relation, table_key

        graph = self.project.graph
        catalog, schema = defaults(graph)
        ctes = {c.alias_or_name.lower() for c in tree.find_all(exp.CTE)}
        read: list[str] = []
        files = False
        for table in tree.find_all(exp.Table):
            if not table.name:
                files = files or file_relation(table, self.dialect) is not None
            elif not (not table.db and table.name.lower() in ctes):
                read.append(table_key(table, catalog, schema))
        if self._found is None:
            self._found = queries_of(graph, self.root)
        built = set(self._found) if self.compose else set()
        held = {key: None if key in built else engine.table(key) for key in read}
        if not files and all(held.values()):
            mapping = {key: str(name) for key, name in held.items() if name}
            sql, _ = rewrite(tree.sql(dialect=self.dialect), mapping, catalog, schema, self.dialect, 'duckdb')
            return sql, 'warehouse'
        found = {key: c for key, c in self._found.items() if key in built or engine.table(key) is None}
        composer = _Composer(graph, found, self.dialect, 'duckdb')
        query = Candidate(Node('query', 'table', 'query'), tree.sql(dialect=self.dialect), catalog, schema)
        try:
            composed = composer.query(query)
        except QueryError:
            raise
        except Exception as error:  # SQL of a model sqlglot cannot rewrite
            raise QueryError(
                f'the query cannot be composed from the project: {_first_line(error)}'
            ) from error
        names: dict[str, str] = {}
        for key, index in composer.sources.items():
            name = None if key in built else engine.table(key)
            if name is None:
                raise QueryError(
                    f'{key} is not in the warehouse, and no SQL of the project that Konstruct can '
                    'read builds it'
                )
            names[f'__kp_src{index}'] = name
        for table in list(composed.find_all(exp.Table)):
            if table.name in names and not table.db:
                replacement = exp.to_table(names[table.name])
                replacement.set(
                    'alias', table.args.get('alias') or exp.TableAlias(this=exp.to_identifier(table.name))
                )
                table.replace(replacement)
            elif not table.name:
                files_read = file_relation(table, 'duckdb')
                if files_read is None:
                    continue
                key, details = files_read
                name = engine.load(key, table.this, details['paths'])
                replacement = exp.to_table(name)
                replacement.set('alias', table.args.get('alias'))
                table.replace(replacement)
        return composed.sql(dialect='duckdb'), 'composed'


# verify_answer


@dataclass
class AnswerCheck:
    """Which numbers of another agent's answer are backed by the queries it says it ran, each
    rerun by Konstruct read-only and checked against the governed definitions
    (``verify_answer``, ``format_version`` 1)."""

    numbers: list[dict[str, Any]] = field(default_factory=list)
    """Each number of the answer: its text, value and status (``backed``, ``derived``,
    ``quoted``, ``constant`` or ``unbacked``), the result values that back it and the expression.
    ``derived`` is weaker than ``backed``: the number is a difference, sum, ratio or relative change
    of two values of one column, which the answer does not say it computed. ``constant`` is a value
    the query states rather than reads from the data."""
    queries: list[dict[str, Any]] = field(default_factory=list)
    """Each query rerun: its result id, the check's verdict and findings, the governed fix
    (``corrected``), the rows and what it rests on; or the error that stopped it."""
    summary: dict[str, int] = field(default_factory=dict)
    accept_derived: bool = False
    """Whether a derived number counts as backed."""

    @property
    def verified(self) -> bool:
        """Whether every number is backed or quoted from the question (or derived, when that is
        accepted) and every query ran and passed check_sql."""
        backed = ('backed', 'quoted', 'derived') if self.accept_derived else ('backed', 'quoted')
        return (
            bool(self.numbers or self.queries)
            and all(n['status'] in backed for n in self.numbers)
            and all(q.get('passed') for q in self.queries)
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            'format_version': FORMAT_VERSION,
            'verified': self.verified,
            'summary': self.summary,
            'numbers': self.numbers,
            'queries': self.queries,
        }


def verify_answer(
    project: Project,
    answer: str,
    queries: Sequence[str],
    *,
    question: str = '',
    warehouse: str | Path | None = None,
    accept_derived: bool = False,
) -> AnswerCheck:
    """Rerun ``queries`` read-only, check each against the governed definitions, and say of each
    number of ``answer`` which result backs it. A number derived from two values of one column
    counts as backed only with ``accept_derived``; a constant of a query never does.

    Raises:
        konstruct.QueryError: The answer or the queries are past the limits.
    """
    from konstruct.analysis.guard import trace

    if len(answer) > MAX_ANSWER:
        raise QueryError(f'the answer is longer than {MAX_ANSWER:,} characters')
    if len(queries) > MAX_QUERIES:
        raise QueryError(f'at most {MAX_QUERIES} queries are rerun')
    runner = Runner(project, warehouse=warehouse, prefix='q')
    checked = AnswerCheck(accept_derived=accept_derived)
    for sql in queries:
        try:
            result = runner.sql(sql)
        except QueryError as error:
            checked.queries.append({'sql': sql, 'passed': False, 'error': str(error)})
            continue
        entry = result.to_dict()
        entry['passed'] = result.passed
        entry['rows'] = result.rows[:SHOWN_ROWS]
        checked.queries.append(entry)
    try:
        claims = trace(answer, runner.ledger.values(), question, runner.ledger.constants())
    except ValueError as error:
        raise QueryError(str(error)) from error
    for claim in claims:
        item = claim.to_dict()
        backing = runner.ledger.result_of(claim.keys[0]) if claim.keys else None
        if backing is not None and not backing.passed:
            item['note'] = (
                f'{backing.id} did not pass check_sql: the number is what the query computes, '
                'not what the governed definition says'
            )
        checked.numbers.append(item)
    statuses = [n['status'] for n in checked.numbers]
    checked.summary = {
        'numbers': len(statuses),
        'backed': statuses.count('backed'),
        'derived': statuses.count('derived'),
        'quoted': statuses.count('quoted'),
        'constant': statuses.count('constant'),
        'unbacked': statuses.count('unbacked'),
        'queries': len(checked.queries),
        'queries_passed': sum(1 for q in checked.queries if q.get('passed')),
    }
    return checked

"""``konstruct heal``: a source table changed shape, the SQL that reads it rewritten to read the new
shape, and a proof that no number moved.

The change is written in a small grammar (``rename raw.orders.amount to total``,
``raw.orders.amount = amount_cents / 100``, ``move raw.orders.email to raw.customers.email via
customer_id``, ``recode raw.orders.status 'completed' -> 'done'``) that the Rust core reads
(:func:`konstruct._core.heal_parse`). The graph says which relations read the changed columns, and
the files that define them are rewritten by the core (:func:`konstruct._core.heal_rewrite`) so that
every relation keeps its columns and what they hold.

The rewrite is then proved. Synthetic twins of the old shape (:mod:`konstruct.analysis.twin`) are
drawn, the old project runs over each, and the healed project runs over the same twin turned into
the new shape (:func:`konstruct._core.heal_transform`), in a locked DuckDB that can read nothing but
the twin. Every output column of every relation the project builds is compared, row for row, as a
digest of its canonical values. A rewrite is written to the patch only for a relation whose outputs
are identical on every twin and whose own upstream relations are written with it; what cannot be
rewritten, and what the proof does not clear, is reported with the reason, and never patched.

Nothing is written outside the heal's own directory, no SQL runs outside a DuckDB that can read
nothing but the twin, and no user code runs."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from konstruct import _core
from konstruct.analysis import twin as tw
from konstruct.analysis.query import QueryError, resolve_one
from konstruct.analysis.simulate import _Clock, _own_directory, _publish
from konstruct.analysis.twin_plan import Schema, SourceTable, listing_of, plan_schema, within
from konstruct.core.graph import RELATION_KINDS, Graph, Node

FORMAT_VERSION = 1
"""The version of the ``--json`` document and the receipt."""

MAX_RUNS = 20
"""The most independent twins a heal may be proved on."""
MAX_ROWS = 100_000
"""The most rows of a table that refers to no other, in a twin a heal draws."""
MAX_SECONDS = 1800.0
"""The longest a heal may take, in all."""
MAX_FILE = 4 * 1024 * 1024
"""The largest file, in bytes, a heal reads to rewrite."""
MAX_SEED = 2**62
"""The largest seed: each twin of a heal adds its number to it, and the core takes an unsigned
64-bit one."""
MAX_PASSES = 4
"""The most times the proof is repeated on a smaller set of rewrites."""
PATCH = 'heal.patch'
RECEIPT = 'heal.json'
DIGITS = 10
"""Significant digits at which two numbers are the same value, for a column whose type differs
between the shapes (DECIMAL and DOUBLE) or that floating point arithmetic rounds."""

PLACEHOLDER_COLUMN = '_unlisted'
"""The one column a table gets when nothing says what it holds (see ``twin_plan._drawn``)."""
FLOATING_DECIMAL_DIVISION = frozenset({'duckdb'})
"""The dialects whose ``/`` of a decimal by a whole number is a double, so that a quotient of more
than 15 digits loses them before it is cast back."""
MAX_FILES = 5000
MAX_SCAN_BYTES = 64 * 1024 * 1024
"""The most the project's ``.sql`` files may hold, in all, for the search for readers the lineage
missed."""
_SKIP_DIRECTORIES = frozenset(
    {'.git', 'node_modules', 'konstruct-out', 'target', 'dbt_packages', '.venv', 'venv', '__pycache__'}
)

_INTEGER = re.compile(r'^U?(?:TINY|SMALL|BIG|HUGE)?INT(?:EGER)?\b', re.IGNORECASE)
_FLOAT = re.compile(r'^(?:DOUBLE|FLOAT|REAL)\b', re.IGNORECASE)
_NUMBER = re.compile(r'^(?:DECIMAL|DOUBLE|FLOAT|REAL|NUMERIC)\b', re.IGNORECASE)


class _HealClock(_Clock):
    """The time a heal has left, said in a heal's words."""

    def left(self, what: str) -> float:
        remaining = self.end - time.monotonic()
        if remaining <= 0:
            raise QueryError(f'the heal ran longer than {self.seconds:g} s while {what}, and was stopped')
        return remaining


@dataclass
class Relation:
    """What became of one relation that reads a changed column, or that the proof found moved."""

    relation: str
    status: str
    """``healed`` (rewritten, and proved identical on every twin), ``refused`` (the rewrite could not
    be made), ``unproved`` (rewritten, and the proof did not clear it), ``blocked`` (it reads a
    relation that is not healed), ``missed`` (nothing was rewritten and its outputs moved) or
    ``unchanged`` (nothing to rewrite, and its outputs did not move)."""
    path: str | None = None
    edits: int = 0
    reason: str | None = None
    rows: int | None = None
    columns: list[str] = field(default_factory=list)
    """The columns the proof found different, or missing."""

    def to_dict(self) -> dict[str, Any]:
        return {
            'relation': self.relation,
            'status': self.status,
            'path': self.path,
            'edits': self.edits,
            'reason': self.reason,
            'rows': self.rows,
            'columns': list(self.columns),
        }


@dataclass
class Heal:
    """The result of a heal."""

    FORMAT_VERSION = FORMAT_VERSION

    change: str
    statements: list[dict[str, Any]]
    runs: int
    seed: int
    rows: int
    out: str
    relations: list[Relation] = field(default_factory=list)
    checked: int = 0
    """Relations whose outputs were compared on every twin."""
    identical: int = 0
    """Of those, how many came out identical on every twin."""
    files: list[dict[str, Any]] = field(default_factory=list)
    diff: str = ''
    patch: str | None = None
    twin: dict[str, Any] = field(default_factory=dict)
    proof: list[dict[str, Any]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    seconds: dict[str, float] = field(default_factory=dict)
    assumptions: list[dict[str, Any]] = field(default_factory=list)
    """What the twin was made to satisfy for each statement, which the proof holds under."""

    @property
    def healed(self) -> list[Relation]:
        return [r for r in self.relations if r.status == 'healed']

    @property
    def unhealed(self) -> list[Relation]:
        """What the heal could not heal, each with why."""
        return [r for r in self.relations if r.status not in ('healed', 'unchanged')]

    @property
    def proved(self) -> bool:
        """Whether every statement was made and every relation that reads the change is healed and
        proved: a statement that was refused is a change nothing was proved for."""
        return not self.unhealed and not self.refused

    @property
    def refused(self) -> list[dict[str, Any]]:
        """The statements of the change that were refused, each with its reason."""
        return [s for s in self.statements if s.get('refused')]

    def to_dict(self) -> dict[str, Any]:
        return {
            'format_version': FORMAT_VERSION,
            'change': self.change,
            'statements': self.statements,
            'runs': self.runs,
            'seed': self.seed,
            'rows': self.rows,
            'out': self.out,
            'proved': self.proved,
            'healed': [r.to_dict() for r in self.healed],
            'unhealed': [r.to_dict() for r in self.unhealed],
            'totals': {
                'healed': len(self.healed),
                'unhealed': len(self.unhealed),
                'checked': self.checked,
                'identical': self.identical,
            },
            'files': self.files,
            'patch': self.patch,
            'diff': self.diff,
            'twin': self.twin,
            'proof': self.proof,
            'assumptions': self.assumptions,
            'notes': list(self.notes),
            'seconds': {k: round(v, 3) for k, v in self.seconds.items()},
        }

    def text(self, style: Any = None) -> str:
        from konstruct.interfaces.render import heal_lines, show

        return show(heal_lines, self, style)

    def __str__(self) -> str:
        return self.text()


# Reading the change


def parse(text: str) -> list[dict[str, Any]]:
    """The statements of a change, each as a dictionary, or a :class:`QueryError` that says what is
    not the grammar and where."""
    if len(text.encode('utf-8', 'replace')) > 4096:
        raise QueryError('a change is at most 4096 bytes')
    try:
        return list(json.loads(_core.heal_parse(text)))
    except ValueError as error:
        raise QueryError(str(error)) from None


@dataclass
class _Change:
    statement: dict[str, Any]
    table: SourceTable
    column: str
    target: SourceTable | None
    node: Node
    cast: dict[str, str | None] | None = None
    """The types a division is written through, where the dialect's ``/`` truncates two integers or
    keeps the scale of its operands: the dividend is cast to ``wide`` and the quotient back to
    ``back``, the type of the column it replaces."""
    problem: str | None = None
    """Why the quotient cannot be written in the dialect, when it cannot."""

    def spec(self) -> dict[str, Any]:
        """The statement as the core's rewrite and transform read it, resolved against the twin."""
        spec = dict(self.statement)
        spec['key'] = [p.lower() for p in self.table.key.split('.')]
        spec['column'] = self.column
        spec['twin_table'] = self.table.name
        spec['division_cast'] = self.cast
        if self.target is not None:
            spec['twin_target'] = self.target.name
            spec['target_key'] = [p.lower() for p in self.target.key.split('.')]
        return spec


def _twin_column(table: SourceTable, name: str, ref: str) -> str:
    found = table.column(name) or next((c for c in table.columns if c.name.lower() == name.lower()), None)
    if found is None or found.name == PLACEHOLDER_COLUMN:
        listed = [str(e['name']) for e in _listing(table.node)]
        if listed and name.lower() not in {c.lower() for c in listed}:
            raise QueryError(
                f'{ref}: the warehouse or catalog already lists {table.name} without {name} (it lists '
                f'{", ".join(listed[:8])}{", ..." if len(listed) > 8 else ""}), so the table already has its new '
                'shape. A heal starts from the old shape: build the graph before the source changes, or '
                'without the warehouse connection that lists the new one'
            )
        raise QueryError(f'{table.name} has no column {name} in the twin ({ref})')
    return found.name


def _resolve(
    graph: Graph,
    schema: Schema,
    statements: Sequence[dict[str, Any]],
) -> list[_Change]:
    dialect = tw._dialect(graph).lower()
    out: list[_Change] = []
    seen: set[tuple[str, str]] = set()
    named: set[tuple[str, str]] = set()
    for statement in statements:
        ref = str(statement['subject'])
        node = resolve_one(graph, ref)
        relation = graph.parent_of(node) if node.kind == 'column' else None
        if node.kind != 'column' or relation is None:
            raise QueryError(
                f'{ref} is a {node.kind}; name a column of a source table, as in raw.orders.amount'
            )
        table = schema.table(relation.relation or '')
        if table is None:
            raise QueryError(
                f'{ref} is computed by the project, and a change is stated on the source table it reads'
            )
        column = _twin_column(table, node.name, ref)
        if (table.key, column.lower()) in seen:
            raise QueryError(f'{ref} is changed twice')
        seen.add((table.key, column.lower()))
        if statement['kind'] == 'rename':
            if (table.key, str(statement['to']).lower()) in named:
                raise QueryError(
                    f'{ref}: {statement["to"]} is also the new name of another column of {table.key}'
                )
            named.add((table.key, str(statement['to']).lower()))
        target: SourceTable | None = None
        if statement['kind'] == 'move':
            other = resolve_one(graph, str(statement['target_table']))
            if other.kind not in RELATION_KINDS or schema.table(other.relation or '') is None:
                raise QueryError(f'{statement["target_table"]} is not a source table the project reads')
            target = schema.table(other.relation or '')
            assert target is not None
            if target.key == table.key:
                raise QueryError('a column moves to another table, not its own')
            try:
                statement = {
                    **statement,
                    'via': _twin_column(table, str(statement['via']), ref),
                    'target_via': _twin_column(
                        target, str(statement['target_via']), str(statement['target'])
                    ),
                }
            except QueryError as error:
                # The statement is not made; the others still are.
                out.append(_Change(statement, table, column, target, node, None, str(error)))
                continue
        if statement['kind'] == 'rename':
            written = _new_name_written(dialect, str(statement['to']), bool(statement.get('to_quoted')))
            if written is not None:
                statement = {**statement, 'to_written': written}
        kind = _listed_type(table.node, node)
        cast, problem = _division_cast(dialect, statement, kind)
        out.append(_Change(statement, table, column, target, node, cast, problem))
    return out


# Names a dialect reads as a value when they are written bare, though no brackets follow them.
_NILADIC = frozenset(
    {
        'user',
        'current_user',
        'session_user',
        'system_user',
        'current_role',
        'current_schema',
        'current_catalog',
        'current_database',
        'current_date',
        'current_time',
        'current_timestamp',
        'localtime',
        'localtimestamp',
        'sysdate',
        'systimestamp',
    }
)


def _new_name_written(dialect: str, name: str, quoted: bool) -> str | None:
    """The new name of a rename as the dialect must have it written, when a bare name would not be
    the column: a keyword, or a name the dialect reads as a value (``user`` in PostgreSQL is the
    session's user, not a column). ``None`` where the bare name is a plain column."""
    from sqlglot import exp
    from sqlglot.dialects.dialect import Dialect

    try:
        found = Dialect.get_or_raise(dialect)
    except ValueError:
        found = Dialect.get_or_raise('')
    keywords = {str(k).lower() for k in found.tokenizer_class.KEYWORDS}
    keywords |= {str(k).lower() for k in getattr(found, 'RESERVED_KEYWORDS', ())}
    lower = name.lower()
    if not quoted and lower not in _NILADIC and lower not in keywords:
        return None
    identifier = exp.to_identifier(name)
    if not quoted:
        # Written bare, the dialect would fold it: quoted, it must be the folded name.
        identifier = found.normalize_identifier(identifier)
    return exp.to_identifier(identifier.name, quoted=True).sql(dialect=dialect)


_DECIMAL = re.compile(r'^(?:DECIMAL|NUMERIC|NUMBER|DEC)\s*\(\s*(\d+)\s*(?:,\s*(\d+)\s*)?\)$', re.IGNORECASE)


def _truncating(dialect: str) -> bool:
    """Whether ``/`` of two integers is an integer in ``dialect``, as sqlglot knows it; a dialect it
    does not know is taken to truncate, so that the quotient is always written out."""
    from sqlglot.dialects.dialect import Dialect

    if dialect == 'druid':
        return True  # sqlglot marks it as keeping fractions; Druid's `/` truncates whole numbers
    try:
        return bool(Dialect.get_or_raise(dialect).TYPED_DIVISION)
    except ValueError:
        return True


def _listing(node: Node) -> list[dict[str, Any]]:
    """The columns the warehouse or a dbt catalog reported for ``node``, or its seed's header gave,
    in order: what the build recorded as its ``listing``, which is not the graph's columns (the graph
    also holds the ones a query inferred and a YAML file documented)."""
    return listing_of(node)


def _listed_type(relation: Node, column: Node) -> str:
    """The type of ``column`` as the warehouse or a catalog reports it, and nothing else: a type a
    YAML file declares, a seed's header (which has none) or the project's own SQL (a cast, a
    comparison) is not the type the column has. A bare ``NUMBER``, which Snowflake's catalog
    reports for every fixed-point column whatever its precision and scale, says no type."""
    for entry in _listing(relation):
        if str(entry['name']).lower() == column.name.lower():
            kind = str(entry.get('type') or '')
            if entry.get('source') not in ('warehouse', 'catalog') or kind.strip().upper() == 'NUMBER':
                return ''
            return kind
    return ''


def _type_sql(kind: str, dialect: str) -> str | None:
    """``kind`` written as ``dialect`` writes it as the target of a cast (MySQL casts to ``SIGNED``,
    not ``BIGINT``), or None when it is not a type sqlglot reads."""
    from sqlglot import exp

    try:
        text = exp.Cast(this=exp.column('x'), to=exp.DataType.build(kind, dialect=dialect)).sql(
            dialect=dialect
        )
    except Exception:
        return None
    found = re.fullmatch(r'CAST\(x AS (.+)\)', text)
    return found.group(1) if found else None


def _divisor_digits(expr: str) -> int:
    """The digits of every whole number in ``expr``: a chain of divisions multiplies its divisors,
    which add their digits to the quotient's."""
    return sum(len(n) for n in re.findall(r'\d+', expr))


def _nullable(kind: str | None, dialect: str) -> str | None:
    """``kind`` as a cast target: ClickHouse's types hold no NULL unless they say so."""
    return f'Nullable({kind})' if kind and dialect == 'clickhouse' else kind


def _decimal_parts(parsed: Any, dialect: str) -> tuple[int, int] | None:
    """The precision and scale a decimal type is read with: the ones it gives, else the ones the
    dialect gives a bare name (BigQuery's ``NUMERIC`` is (38, 9) and ``BIGNUMERIC`` (76, 38))."""
    from sqlglot import exp

    params = [
        int(p.this.name)
        for p in parsed.expressions
        if isinstance(p, exp.DataTypeParam) and p.this is not None and p.this.name.isdigit()
    ]
    if params:
        return params[0], params[1] if len(params) > 1 else 0
    if dialect == 'bigquery':
        return (76, 38) if parsed.this is exp.DataType.Type.BIGDECIMAL else (38, 9)
    return None


def _division_cast(
    dialect: str, statement: Mapping[str, Any], declared_type: str | None
) -> tuple[dict[str, str | None] | None, str | None]:
    """How a replacement that divides is written: through the type of the column it replaces, so
    that the new column holds that type and not the one the dialect's ``/`` gives (whole numbers
    truncate in Postgres, ``1999 * 1.0 / 100`` is 20.0 in Trino, a double in DuckDB, a scale of six
    in Snowflake). The second item says why that cannot be done."""
    from sqlglot import exp

    if statement['kind'] != 'replace' or '/' not in str(statement['expr']):
        return None, None
    kind = ' '.join(str(declared_type or '').split())
    truncating = _truncating(dialect)
    who = f'the type of {statement["subject"]}'
    if dialect == 'sqlite':
        return {'wide': 'REAL', 'back': None}, None
    try:
        parsed = exp.DataType.build(kind, dialect=dialect) if kind else None
    except Exception:
        parsed = None
    decimal = (
        _decimal_parts(parsed, dialect)
        if parsed is not None and parsed.this in {exp.DataType.Type.DECIMAL, exp.DataType.Type.BIGDECIMAL}
        else None
    )
    whole = parsed is not None and (parsed.this in exp.DataType.INTEGER_TYPES or (decimal or (0, 1))[1] == 0)
    if whole and parsed is not None:
        # Whole numbers divide to whole numbers where the dialect truncates, and to a fraction
        # where it does not; either way the quotient is brought back to the type the column had.
        back = _nullable(_type_sql(kind, dialect), dialect)
        wide = None if truncating else _nullable(_type_sql('DECIMAL(38, 6)', dialect), dialect)
        return {'wide': wide, 'back': back}, None
    if parsed is not None and parsed.this in {exp.DataType.Type.FLOAT, exp.DataType.Type.DOUBLE}:
        floating = _nullable(_type_sql(kind, dialect), dialect)
        return (
            ({'wide': floating, 'back': None}, None)
            if floating
            else (None, f'{who} ({kind}) is not a type sqlglot writes')
        )
    if parsed is not None and decimal is not None:
        precision, scale = decimal
        big = dialect == 'bigquery'
        if precision > (76 if big else 38) or scale > precision:
            return None, (
                f'{who} ({kind}) has more digits than the {76 if big else 38} a decimal can be cast '
                'through, so its quotient cannot be written without losing some'
            )
        if dialect in FLOATING_DECIMAL_DIVISION and precision > 15:
            return None, (
                f'{who} ({kind}) holds more than the 15 digits that {dialect} keeps when it divides '
                'a decimal, so the quotient could lose some'
            )
        if not big and precision + _divisor_digits(str(statement['expr'])) > 32:
            return None, (
                f'{who} ({kind}) and the divisors together have more digits than the 32 a quotient '
                'is cast through, so the cast could overflow'
            )
        wide = (
            'BIGNUMERIC'
            if big
            else _nullable(_type_sql(f'DECIMAL(38, {min(scale + 6, 30)})', dialect), dialect)
        )
        back = _nullable(_type_sql(kind if big else f'DECIMAL({precision}, {scale})', dialect), dialect)
        return {'wide': wide, 'back': back}, None
    if not truncating:
        return None, None
    return None, (
        f'in {dialect} the quotient of whole numbers is not the quotient the old column holds, and '
        f'{who} ({kind or "not given by the warehouse or a dbt catalog"}) does not say how to write it: '
        'connect the warehouse or give a dbt catalog, with the column as a DECIMAL(p, s), a '
        'floating point type or an integer'
    )


def _type_key(kind: str) -> tuple[str, ...]:
    """A column's type as values and the text built from them see it: a decimal by its scale (its
    precision only bounds it), any other type by its name."""
    found = _DECIMAL.match(kind.strip())
    if found is not None:
        return ('DECIMAL', found.group(2) or '0')
    return (''.join(kind.upper().split()),)


# Which relations read the change


def _readers(graph: Graph, changes: Sequence[_Change]) -> dict[str, Node]:
    """The relations that read a changed column: through a formula, or through a filter, join or
    group."""
    found: dict[str, Node] = {}
    for change in changes:
        for edge in graph.in_edges(change.node.id, 'derived_from'):
            node = graph.nodes.get(edge.source)
            parent = graph.parent_of(node) if node is not None else None
            if parent is not None and parent.relation and parent.id != change.table.node.id:
                found[parent.relation] = parent
        for edge in graph.out_edges(change.node.id, 'feeds'):
            target = graph.nodes.get(edge.target)
            if target is not None and target.kind in RELATION_KINDS and target.relation:
                found[target.relation] = target
    return found


def _consumers(graph: Graph, changes: Sequence[_Change]) -> dict[str, tuple[Node, str]]:
    """What reads a changed column or its table and is not SQL heal can rewrite: a Looker view or
    measure, a dbt exposure, a dashboard or any other node the graph holds that is not a relation.
    Each with the subject it reads."""
    found: dict[str, tuple[Node, str]] = {}
    for change in changes:
        subject = str(change.statement['subject'])
        for origin in (change.node, change.table.node):
            for edge in graph.out_edges(origin.id, 'feeds'):
                target = graph.nodes.get(edge.target)
                if target is None or target.kind in RELATION_KINDS or target.kind == 'column':
                    continue
                # A task that builds a relation only carries the read on: the relation it builds is
                # what is rewritten and proved.
                if any(
                    (built := graph.nodes.get(out.target)) is not None and built.kind in RELATION_KINDS
                    for out in graph.out_edges(target.id, 'feeds')
                ):
                    continue
                found.setdefault(target.id, (target, subject))
    return found


def _upstream(graph: Graph, node: Node, known: Mapping[str, Any]) -> set[str]:
    """The relations, among those the project builds, that ``node`` reads, directly or not."""
    seen = {node.id}
    stack = [node.id]
    out: set[str] = set()
    while stack:
        for edge in graph.in_edges(stack.pop(), 'feeds'):
            source = graph.nodes.get(edge.source)
            if source is None or source.id in seen or source.kind not in RELATION_KINDS:
                continue
            seen.add(source.id)
            stack.append(source.id)
            if source.relation and source.relation in known:
                out.add(source.relation)
    return out


@dataclass
class _Unit:
    """One relation to rewrite: the statement of a file that builds it."""

    node: Node
    path: str
    statement: int
    edits: list[dict[str, Any]]
    reason: str | None = None
    hits: int = 0


class _SqlFiles:
    """The ``.sql`` files of the project, read once, for the search for readers the lineage missed.
    The walk is bounded in files, in bytes and in time, and says whether it was cut short, because
    what it did not read may hold a reader."""

    def __init__(self, root: Path, deadline: float) -> None:
        self.files: list[tuple[str, str]] = []
        self.complete = True
        root_real = root.resolve()
        total = 0
        for directory, names, files in os.walk(root):
            names[:] = sorted(n for n in names if n not in _SKIP_DIRECTORIES and not n.startswith('.'))
            for name in sorted(files):
                if not name.endswith('.sql'):
                    continue
                path = Path(directory) / name
                if len(self.files) >= MAX_FILES or time.monotonic() > deadline:
                    self.complete = False
                    return
                try:
                    relative = path.resolve().relative_to(root_real).as_posix()
                    size = path.stat().st_size
                    if path.is_symlink():
                        continue
                    if size > MAX_FILE or total + size > MAX_SCAN_BYTES:
                        self.complete = False
                        continue
                    # Only read for names, never rewritten: a file in another encoding still names columns.
                    text = path.read_text(encoding='utf-8', errors='replace')
                except (ValueError, OSError):
                    self.complete = False
                    continue
                total += size
                self.files.append((relative, text))


_PLAIN = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')


def _written_columns(node: Node, dialect: str) -> tuple[list[str], list[str]] | None:
    """Every column of a relation, in order, with each as the dialect writes it, when the build
    recorded a listing of it. A name of a seed's header is written as dbt loaded it: quoted in the
    header's case where dbt quotes the columns (the seed's ``quote_columns``, else the adapter's
    default, which Snowflake sets off), and as it is, to be folded, where it does not; a name that is
    not plain cannot be written unquoted, so the list is then not given."""
    from sqlglot import exp

    names: list[str] = []
    written: list[str] = []
    for entry in _listing(node):
        name = str(entry['name'])
        quoted = entry.get('quoted')
        if entry.get('source') == 'header' and not (
            quoted if isinstance(quoted, bool) else dialect != 'snowflake'
        ):
            if not _PLAIN.fullmatch(name):
                return None
            written.append(name)
        else:
            written.append(exp.to_identifier(name, quoted=True).sql(dialect=dialect))
        names.append(name)
    return (names, written) if names else None


def _calls(node: Node) -> list[str]:
    """The calls dbt's Jinja resolves to ``node``: ``source('s', 't')`` for a source table (by the
    names the project gave, which need not be its schema or its identifier) and ``ref('x')`` for a
    model, a seed or a snapshot."""
    name = str(node.attrs.get('dbt_name') or node.name).lower()
    if node.kind == 'source':
        source = node.attrs.get('source_name')
        return [f'source:{str(source).lower()}.{node.name.lower()}'] if source else []
    if 'dbt' in node.origins and node.kind in ('model', 'seed', 'snapshot'):
        return [f'ref:{name}']
    return []


def _catalog(
    graph: Graph,
    changes: Sequence[_Change],
    nodes: Sequence[Node],
) -> str:
    """The tables whose columns decide what a bare name belongs to and what a ``*`` is written as:
    the changed tables and what the relations being rewritten read, each with whether its list of
    columns is the whole of it, in order."""
    seen: dict[str, tuple[list[str], bool, list[str], list[str]]] = {}

    def entry(node: Node, own: list[str]) -> tuple[list[str], bool, list[str], list[str]]:
        found = _written_columns(node, tw._dialect(graph).lower()) if _listing(node) else None
        calls = _calls(node)
        return (found[0], True, found[1], calls) if found is not None else (own, False, [], calls)

    for change in changes:
        seen[change.table.key.lower()] = entry(change.table.node, [c.name for c in change.table.columns])
    for change in changes:
        if change.target is not None:
            seen.setdefault(
                change.target.key.lower(),
                entry(change.target.node, [c.name for c in change.target.columns]),
            )
    for node in nodes:
        for edge in graph.in_edges(node.id, 'feeds'):
            source = graph.nodes.get(edge.source)
            if source is None or source.kind not in RELATION_KINDS or not source.relation:
                continue
            if source.relation.lower() in seen:
                continue
            seen[source.relation.lower()] = entry(source, [c.name for c in graph.columns_of(source.id)])
    return json.dumps(
        [
            {'parts': key.split('.'), 'columns': cols, 'exact': exact, 'written': written, 'calls': calls}
            for key, (cols, exact, written, calls) in seen.items()
        ]
    )


def _builds(
    text: str, statements: Sequence[Mapping[str, Any]], resolved: Any, dialect: str
) -> dict[str, list[int]]:
    """The statements of the file that create each relation, by relation key: every statement is read
    once, in the dialect of the project."""
    import sqlglot
    from sqlglot import exp

    from konstruct.core.sql import PARSE_ERRORS, strip_templating, table_key

    catalog, schema = resolved
    built: dict[str, list[int]] = {}
    for entry in statements:
        piece = text[int(entry['start']) : int(entry['end'])]
        try:
            trees = sqlglot.parse(strip_templating(piece), dialect=dialect)
        except PARSE_ERRORS:
            continue
        for statement in trees:
            if isinstance(statement, (exp.Create, exp.Insert)) and isinstance(
                statement.expression, exp.Query
            ):
                this = statement.this
                table = this.this if isinstance(this, exp.Schema) else this
                if isinstance(table, exp.Table):
                    built.setdefault(table_key(table, catalog, schema), []).append(int(entry['index']))
    return built


def _units(
    graph: Graph,
    root: Path,
    changes: Sequence[_Change],
    readers: Mapping[str, Node],
    clock: _Clock,
) -> tuple[list[_Unit], dict[str, str], dict[str, Relation], dict[str, int]]:
    """The rewrite of every reader: the units with edits, the text of each file, the readers that
    could not be rewritten, with why, and the number of statements of each file."""
    from konstruct.analysis.verify import defaults, defining_sql_file

    resolved = defaults(graph)
    root_real = root.resolve()
    texts: dict[str, str] = {}
    by_file: dict[str, list[Node]] = {}
    refused: dict[str, Relation] = {}
    for key, node in sorted(readers.items()):
        file = defining_sql_file(graph, node, root)
        if file is None:
            refused[key] = Relation(
                key, 'refused', None, 0, 'its SQL is not in a file heal can rewrite (it is written inline)'
            )
            continue
        try:
            inside = file.resolve().relative_to(root_real)
            if file.is_symlink() or file.stat().st_size > MAX_FILE:
                raise ValueError
            if any(ord(c) < 32 or ord(c) == 127 for c in inside.as_posix()):
                # A patch header ends at a line end, so a name with one could write another file.
                refused[key] = Relation(
                    key, 'refused', None, 0, 'the name of its file holds a control character'
                )
                continue
            texts.setdefault(inside.as_posix(), file.read_text(encoding='utf-8'))
        except UnicodeDecodeError:
            # Read lossily it would be written back damaged, so it is left as it is.
            refused[key] = Relation(
                key, 'refused', None, 0, 'its file is not valid UTF-8, so heal does not rewrite it'
            )
            continue
        except (ValueError, OSError):
            refused[key] = Relation(
                key, 'refused', None, 0, 'its file is outside the project, a link or too large'
            )
            continue
        by_file.setdefault(inside.as_posix(), []).append(node)
    specs = json.dumps([c.spec() for c in changes])
    dialect = tw._dialect(graph).lower()
    units: list[_Unit] = []
    counts: dict[str, int] = {}
    for path, nodes in by_file.items():
        text = texts[path]
        clock.left(f'rewriting {path}')
        try:
            found = json.loads(_core.heal_rewrite(text, specs, _catalog(graph, changes, nodes)))
        except ValueError as error:
            for node in nodes:
                refused[node.relation or node.id] = Relation(
                    node.relation or node.id, 'refused', path, 0, str(error)
                )
            continue
        counts[path] = len(found['statements'])
        built = _builds(text, found['statements'], resolved, dialect) if counts[path] > 1 else {}
        for node in nodes:
            key = node.relation or node.id
            indexes = [0] if counts[path] == 1 else built.get(key, [])
            if len(indexes) > 1:
                # Only one statement of a relation is run over the twin, so the others would go
                # unproved.
                refused[key] = Relation(
                    key,
                    'refused',
                    path,
                    0,
                    f'{len(indexes)} statements of the file build it, and heal rewrites and proves one',
                )
                continue
            if not indexes:
                refused[key] = Relation(
                    key, 'refused', path, 0, 'Konstruct cannot tell which statement of the file builds it'
                )
                continue
            index = indexes[0]
            entry = found['statements'][index]
            if entry['refusal']:
                refused[key] = Relation(key, 'refused', path, 0, str(entry['refusal']))
                continue
            edits = [e for e in found['edits'] if e['statement'] == index]
            if edits and entry.get('branch'):
                # A render takes one branch of a block, so an edit inside it is never run.
                refused[key] = Relation(
                    key,
                    'unproved',
                    path,
                    len(edits),
                    'an edit lies inside a Jinja block ({% if %}, {% for %}), a branch the proof does not '
                    'render, so it is not proved',
                )
                continue
            units.append(_Unit(node, path, index, edits, None, int(entry['hits'])))
    return units, texts, refused, counts


def _apply(texts: Mapping[str, str], units: Sequence[_Unit]) -> tuple[dict[str, str], str]:
    """The new text of each file the units change, and the unified diff of them."""
    edits = [
        {'path': u.path, 'start': e['start'], 'end': e['end'], 'old': e['old'], 'new': e['new']}
        for u in units
        for e in u.edits
    ]
    if not edits:
        return {}, ''
    try:
        done = json.loads(_core.redefine_apply(json.dumps(dict(texts)), json.dumps(edits)))
    except ValueError as error:
        raise QueryError(f'the rewrite does not apply to the files as they are: {error}') from None
    return dict(done['files']), str(done['diff'])


def _statement_queries(
    text: str, resolved: tuple[str | None, str | None], dialect: str
) -> dict[str, str] | None:
    """The query of each relation the SQL file ``text`` builds, by relation key (the first of a
    relation that two statements build), read in one pass, or None when it does not parse."""
    import sqlglot
    from sqlglot import exp

    from konstruct.core.sql import PARSE_ERRORS, strip_templating, table_key

    try:
        statements = sqlglot.parse(strip_templating(text), dialect=dialect)
    except PARSE_ERRORS:
        return None
    built: dict[str, str] = {}
    for statement in statements:
        if isinstance(statement, (exp.Create, exp.Insert)) and isinstance(statement.expression, exp.Query):
            this = statement.this
            table = this.this if isinstance(this, exp.Schema) else this
            if isinstance(table, exp.Table):
                built.setdefault(table_key(table, *resolved), statement.expression.sql(dialect=dialect))
    return built


def _healed_queries(
    graph: Graph,
    root: Path,
    found: Mapping[str, Any],
    units: Sequence[_Unit],
    new: Mapping[str, str],
    clock: _Clock,
) -> tuple[dict[str, Any], dict[str, str]]:
    """The queries of the project with each unit's relation read from its rewritten file, and the
    relations whose rewritten SQL Konstruct cannot read. Each file is read once, however many
    statements it builds."""
    from konstruct.analysis.diff import Context
    from konstruct.analysis.seeds import _UNRENDERED
    from konstruct.analysis.verify import Candidate, defaults
    from konstruct.core.sql import PLACEHOLDER

    out = dict(found)
    bad: dict[str, str] = {}
    context: Context | None = None
    resolved = defaults(graph)
    queries: dict[str, dict[str, str] | None] = {}
    for unit in units:
        clock.left(f'reading the rewritten {unit.path}')
        relation = unit.node.relation or ''
        text = new.get(unit.path)
        if text is None or relation not in found:
            continue
        try:
            if unit.node.kind in ('model', 'snapshot'):
                context = context or Context(graph, root)
                sql, catalog, schema = context.model_sql(unit.node, text)
                if PLACEHOLDER in sql or _UNRENDERED.search(sql):
                    raise ValueError('it renders to SQL Konstruct cannot read')
                out[relation] = Candidate(unit.node, sql, catalog, schema)
            else:
                if unit.path not in queries:
                    queries[unit.path] = _statement_queries(text, resolved, tw._dialect(graph).lower())
                query = (queries[unit.path] or {}).get(relation)
                if query is None:
                    raise ValueError('its statement is not one Konstruct can read once rewritten')
                out[relation] = Candidate(unit.node, query, *resolved)
        except Exception as error:
            bad[relation] = f'the rewritten SQL cannot be read: {error}'
    return out, bad


# The worlds the proof runs in


class _Unsatisfied(QueryError):
    """A check of the twin failed: the twin cannot hold what a statement assumes of it."""

    def __init__(self, message: str, statement: int) -> None:
        super().__init__(message)
        self.statement = statement


class _Side:
    """One twin, loaded into a locked DuckDB, in the shape ``after`` gives it, with the project's
    relations built over it as tables once each."""

    def __init__(
        self,
        data: Any,
        schema: Schema,
        scratch: Path,
        clock: _Clock,
        graph: Graph,
        found: Mapping[str, Any],
        composed: dict[str, Any],
        before: Sequence[str],
        after: Sequence[str] | None,
        checks: Sequence[Mapping[str, str]] = (),
    ) -> None:
        import duckdb

        from konstruct.analysis.verify import _sandbox

        self.clock = clock
        self.graph = graph
        self.found = found
        self.composed = composed
        self.tables: dict[str, str | None] = {}
        self.errors: dict[str, str] = {}
        self.con = duckdb.connect()
        try:
            tw._limit(self.con)
            directory = Path(tempfile.mkdtemp(dir=scratch))
            try:
                self.names = tw._load(self.con, data, schema.tables, directory)
            finally:
                shutil.rmtree(directory, ignore_errors=True)
            for sql in before:
                self._run(sql, 'making the twin hold the change')
            self.rows = {t.key: self._count(self.names[t.key]) for t in schema.tables}
            if after is not None:
                for check in checks:
                    try:
                        with within(self.con, 'checking the twin', clock.statement('checking the twin')):
                            row = self.con.execute(check['sql']).fetchone()
                    except duckdb.Error as error:
                        # A check the twin cannot run (the join columns of a move share no type).
                        detail = str(error).strip().splitlines()[0] if str(error).strip() else 'it failed'
                        raise _Unsatisfied(
                            f'the twin cannot be made to satisfy it: {detail}', int(check.get('statement', 0))
                        ) from None
                    if row and row[0]:
                        raise _Unsatisfied(check['message'], int(check.get('statement', 0)))
                for sql in after:
                    self._run(sql, 'giving the twin its new shape')
            _sandbox(self.con)
        except Exception:
            self.con.close()
            raise

    def _run(self, sql: str, what: str) -> None:
        with within(self.con, what, self.clock.statement(what)):
            self.con.execute(sql)

    def _count(self, name: str) -> int:
        row = self.con.execute(f'SELECT count(*) FROM {name}').fetchone()
        return int(row[0]) if row else 0

    def table(self, key: str) -> str | None:
        """The SQL name of the relation ``key`` here, or None when its SQL cannot be run."""
        if key in self.tables:
            return self.tables[key]
        name: str | None = None
        # Composing the SQL of a large relation is not interruptible, so the clock is asked first.
        seconds = self.clock.statement(f'building {key}')
        try:
            if key not in self.found:
                raise QueryError(f'Konstruct cannot read the SQL that builds {key}')
            if key not in self.composed:
                self.composed[key] = tw._Composed(self.graph, dict(self.found), key)
            name = tw._quote(f'heal_{len(self.tables)}')
            sql = f'CREATE TABLE {name} AS {self.composed[key].sql(self.names)}'
            with within(self.con, f'building {key}', seconds):
                self.con.execute(sql)
        except Exception as error:
            text = str(error).strip()
            self.errors[key] = text.splitlines()[0][:200] if text else 'failed'
            name = None
        self.tables[key] = name
        return name

    def columns(self, key: str) -> dict[str, str]:
        name = self.table(key)
        if name is None:
            return {}
        # In the case written: a name that changes case is a column a case-sensitive reader misses.
        return {str(r[0]): str(r[1]) for r in self.con.execute(f'DESCRIBE {name}').fetchall()}

    def digest(self, key: str, modes: Mapping[str, str]) -> tuple[int, int, dict[str, int]]:
        """The rows, the digest of the rows as wholes and the digest of each column, over canonical
        values, which do not depend on the order of the rows."""
        name = self.table(key)
        assert name is not None
        described = {str(r[0]): str(r[0]) for r in self.con.execute(f'DESCRIBE {name}').fetchall()}
        order = sorted(modes)
        canon = [_canonical(tw._quote(described[c]), modes[c]) for c in order]
        # Lists of text, with NULL kept as NULL inside them, so that no value runs into the next
        # and NULL is told from any text.
        pieces = ['count(*)']
        if canon:
            pieces.append(f'sum(hash([{", ".join(canon)}])::HUGEINT)')
        pieces += [f'sum(hash([{c}])::HUGEINT)' for c in canon]
        sql = f'SELECT {", ".join(pieces)} FROM {name}'
        with within(self.con, f'comparing {key}', self.clock.statement(f'comparing {key}')):
            row = self.con.execute(sql).fetchone()
        assert row is not None
        values = [0 if v is None else int(v) for v in row]
        whole = values[1] if canon else 0
        return values[0], whole, dict(zip(order, values[2:], strict=False))

    def close(self) -> None:
        self.con.close()


def _canonical(column: str, mode: str) -> str:
    """The text a value is compared by, or NULL for NULL: exact for what both shapes hold with the
    same type, and at ``DIGITS`` significant digits for a number that is a decimal in one shape and
    a float in the other, or a float in both (a float's sum depends on the order of its rows)."""
    if mode == 'number':
        x = f'CAST({column} AS DOUBLE)'
        places = f'greatest(-300, least(300, {DIGITS - 1} - CAST(ceil(log10(abs({x}))) AS INTEGER)))'
        return (
            f'CASE WHEN {column} IS NULL THEN NULL WHEN NOT isfinite({x}) THEN CAST({x} AS VARCHAR) '
            f"WHEN {x} = 0 THEN '0' ELSE CAST(round({x}, {places}) AS VARCHAR) END"
        )
    return f'CAST({column} AS VARCHAR)'


def _mode(old: str, new: str) -> str:
    """``exact`` where both shapes hold a column with the same type, or integers, or anything but
    numbers; ``number`` where a float is compared, or a number's type differs between the shapes."""
    if _FLOAT.match(old) or _FLOAT.match(new):
        return 'number'
    if _type_key(old) == _type_key(new) or (_INTEGER.match(old) and _INTEGER.match(new)):
        return 'exact'
    if (_INTEGER.match(old) or _NUMBER.match(old)) and (_INTEGER.match(new) or _NUMBER.match(new)):
        return 'number'
    return 'exact'


@dataclass
class _Result:
    """What the proof found for one relation, over the runs."""

    measured: int = 0
    shown: int = 0
    """The runs in which the old relation held at least one row: a relation with none on any twin is
    the same as itself whatever was done to it."""
    old_failed: str | None = None
    new_failed: str | None = None
    differing: set[str] = field(default_factory=set)
    rows: tuple[int, int] | None = None
    row_mismatch: bool = False
    whole_mismatch: bool = False
    shapes: dict[str, tuple[str, str]] = field(default_factory=dict)

    @property
    def identical(self) -> bool:
        return (
            self.measured > 0
            and self.old_failed is None
            and self.new_failed is None
            and not self.differing
            and not self.row_mismatch
            and not self.whole_mismatch
        )

    @property
    def empty(self) -> bool:
        """Compared on every twin and identical, but with no row to show it on."""
        return self.identical and self.shown == 0

    def why(self) -> str:
        if self.empty:
            return 'it holds no row on any twin, so the proof shows nothing about it; raise --rows'
        if self.old_failed is not None:
            return f'it cannot be built over the twin ({self.old_failed}), so the proof cannot compare it'
        if self.new_failed is not None:
            return f'it no longer builds over the new shape: {self.new_failed}'
        parts: list[str] = []
        if self.differing:
            parts.append(f'columns differ: {", ".join(sorted(self.differing))}')
        if self.row_mismatch and self.rows is not None:
            parts.append(f'it has {self.rows[1]:,} rows where it had {self.rows[0]:,}')
        if self.whole_mismatch and not self.differing and not self.row_mismatch:
            parts.append('its rows differ as wholes, with every column the same')
        if not parts:
            return 'the proof could not compare its outputs on every twin'
        return 'the proof found its outputs moved: ' + '; '.join(parts)


def _compare(old: _Side, new: _Side, key: str, result: _Result) -> None:
    old_cols, new_cols = old.columns(key), new.columns(key)
    if not old_cols:
        result.old_failed = old.errors.get(key, 'it does not build')
        return
    if not new_cols:
        result.new_failed = new.errors.get(key, 'it does not build')
        return
    result.measured += 1
    missing = set(old_cols) - set(new_cols)
    extra = set(new_cols) - set(old_cols)
    result.differing |= {f'{c} (missing)' for c in missing} | {f'{c} (new)' for c in extra}
    if not missing and not extra and list(old_cols) != list(new_cols):
        result.differing.add('the order of its columns')
    shared = sorted(set(old_cols) & set(new_cols))
    modes = {c: _mode(old_cols[c], new_cols[c]) for c in shared}
    ordered = list(old_cols) == list(new_cols)
    for c in shared:
        if _type_key(old_cols[c]) != _type_key(new_cols[c]):
            result.shapes[c] = (old_cols[c], new_cols[c])
            # The values may be the same and the type not: text built from it, the scale it is
            # shown at and what it is added to follow the type, in a dialect the proof does not run.
            if _type_key(old_cols[c]) != _type_key(new_cols[c]) and not (
                _INTEGER.match(old_cols[c]) and _INTEGER.match(new_cols[c])
            ):
                result.differing.add(f'{c} (type {old_cols[c]} became {new_cols[c]})')
    a_rows, a_whole, a_each = old.digest(key, modes)
    b_rows, b_whole, b_each = new.digest(key, modes)
    result.rows = (a_rows, b_rows)
    if a_rows > 0:
        result.shown += 1
    if a_rows != b_rows:
        result.row_mismatch = True
    result.differing |= {c for c in shared if a_each.get(c) != b_each.get(c)}
    if a_whole != b_whole and not missing and not extra and ordered:
        result.whole_mismatch = True


@dataclass
class _Proof:
    results: dict[str, _Result]
    runs: list[dict[str, Any]]
    coverage: dict[int, int]


def _prove(
    graph: Graph,
    schema: Schema,
    plan: str,
    theta: list[float],
    transform: Mapping[str, Any],
    old_queries: Mapping[str, Any],
    new_queries: Mapping[str, Any],
    keys: Sequence[str],
    runs: int,
    seed: int,
    scratch: Path,
    clock: _Clock,
    say: Callable[[str], None],
    composed: tuple[dict[str, Any], dict[str, Any]],
) -> _Proof:
    results = {key: _Result() for key in keys}
    record: list[dict[str, Any]] = []
    coverage: dict[int, int] = {}
    for run in range(runs):
        clock.left(f'starting run {run + 1}')
        say(f'run {run + 1} of {runs}')
        run_seed = seed + run
        document = json.loads(plan)
        document['seed'] = run_seed
        try:
            drawn = _core.TwinPlan(json.dumps(document)).generate(theta)
        except ValueError as error:
            raise QueryError(str(error)) from None
        old = _Side(drawn, schema, scratch, clock, graph, old_queries, composed[0], transform['before'], None)
        try:
            new = _Side(
                drawn,
                schema,
                scratch,
                clock,
                graph,
                new_queries,
                composed[1],
                transform['before'],
                transform['after'],
                transform['checks'],
            )
        except Exception:
            old.close()
            raise
        try:
            for item in transform['coverage']:
                row = old.con.execute(item['sql']).fetchone()
                at = int(item['statement'])
                coverage[at] = coverage.get(at, 0) + (int(row[0]) if row else 0)
            for key in keys:
                _compare(old, new, key, results[key])
            record.append(
                {
                    'seed': run_seed,
                    'rows': {t.name: old.rows[t.key] for t in schema.tables},
                    'relations': {
                        key: {
                            'old': old.tables.get(key) is not None,
                            'new': new.tables.get(key) is not None,
                            'rows': list(rows) if (rows := results[key].rows) else None,
                        }
                        for key in keys
                    },
                }
            )
        finally:
            old.close()
            new.close()
    return _Proof(results, record, coverage)


# The heal


def _validate(runs: int, rows: int, seconds: float, seed: int, text: str) -> None:
    if not 1 <= runs <= MAX_RUNS:
        raise QueryError(f'--runs is between 1 and {MAX_RUNS}')
    if not 1 <= rows <= MAX_ROWS:
        raise QueryError(f'--rows is between 1 and {MAX_ROWS:,}')
    if not 0 <= seed <= MAX_SEED:
        raise QueryError(f'--seed is between 0 and {MAX_SEED}')
    if not 0 < seconds <= MAX_SECONDS:
        raise QueryError(f'the time a heal may take is above 0 and at most {MAX_SECONDS:g} s')
    if not text.strip():
        raise QueryError('the change is empty; state one, such as "rename raw.orders.amount to total"')


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _subject(statement: Mapping[str, Any]) -> str:
    return str(statement['subject'])


def _unsatisfied(
    plan_json: str,
    theta: Sequence[float],
    seed: int,
    runs: int,
    schema: Schema,
    scratch: Path,
    clock: _Clock,
    graph: Graph,
    transform: Mapping[str, Any],
) -> _Unsatisfied | None:
    """The first check of ``transform`` that the twin of any run fails, which refuses its statement."""
    for run in range(runs):
        clock.left(f'checking the twin of run {run + 1}')
        document = json.loads(plan_json)
        document['seed'] = seed + run
        try:
            data = _core.TwinPlan(json.dumps(document)).generate(list(theta))
        except ValueError as error:
            raise QueryError(str(error)) from None
        try:
            _Side(
                data,
                schema,
                scratch,
                clock,
                graph,
                {},
                {},
                transform['before'],
                transform['after'],
                transform['checks'],
            ).close()
        except _Unsatisfied as error:
            return error
    return None


def _refusals(changes: Sequence[_Change]) -> dict[int, str]:
    """The statements the heal does not make, each with why, before anything is run: a recode to a
    value the project already names, which the twin then holds, so that a row recoded to it could
    not be told from one that held it."""
    out: dict[int, str] = {}
    for at, change in enumerate(changes):
        statement = change.statement
        if change.problem is not None:
            out[at] = change.problem
            continue
        if statement['kind'] != 'recode':
            continue
        found = change.table.column(change.column)
        spec = found.spec if found is not None else {}
        target = statement['to']
        wanted = str(target['text'] if 'text' in target else target['number'])
        values = {str(v.get('value')) for v in spec.get('values', []) if isinstance(v, dict)}
        if wanted in values:
            out[at] = (
                f'the project already names {wanted!r} as a value of {_subject(statement)}, so a row '
                'recoded to it could not be told from a row that held it'
            )
    return out


def _downstream(graph: Graph, changes: Sequence[_Change]) -> set[str]:
    """Every relation that reads a changed table or column, directly or through others."""
    found: set[str] = set()
    seen: set[str] = set()
    stack = [c.table.node.id for c in changes] + [c.node.id for c in changes]
    while stack:
        current = stack.pop()
        if current in seen:
            continue
        seen.add(current)
        for edge in graph.out_edges(current, 'feeds'):
            target = graph.nodes.get(edge.target)
            if target is None or target.kind not in RELATION_KINDS or not target.relation:
                continue
            found.add(target.relation)
            stack.append(target.id)
    return found


def _path_of(graph: Graph, root: Path, key: str) -> str | None:
    """The file that builds the relation ``key``, from the root of the project, when it is a SQL file
    inside it."""
    from konstruct.analysis.verify import defining_sql_file

    node = next(iter(graph.nodes_for_relation(key)), None)
    file = defining_sql_file(graph, node, root) if node is not None else None
    if file is None:
        return None
    try:
        return file.resolve().relative_to(root.resolve()).as_posix()
    except (ValueError, OSError):
        return None


def _statement_count(text: str) -> int:
    return len(json.loads(_core.heal_rewrite(text, '[]', '[]'))['statements'])


def _unlisted(
    graph: Graph,
    root: Path,
    changes: Sequence[_Change],
    listed: set[str],
    clock: _Clock,
) -> list[Relation]:
    """The files of the project that read a changed column and that no relation of the graph was
    found to be built from: a reader the lineage missed. They are reported, never rewritten. When
    the files could not all be read, in the time or the bytes there are, that is said as a relation
    that is not proved: a file not read may be a reader."""
    sql = _SqlFiles(root, clock.end)
    specs = json.dumps([c.spec() for c in changes])
    catalog = _catalog(graph, changes, [])
    out: list[Relation] = []
    complete = sql.complete
    for relative, text in sql.files:
        if relative in listed:
            continue
        if time.monotonic() > clock.end:
            complete = False
            break
        try:
            found = json.loads(_core.heal_rewrite(text, specs, catalog))
        except ValueError:
            continue
        reading = [st for st in found['statements'] if st['hits']]
        if reading:
            # A name with a control character is shown escaped, so that it cannot write into a terminal.
            clean = not any(ord(c) < 32 or ord(c) == 127 for c in relative)
            shown = relative if clean else relative.encode('unicode_escape').decode('ascii')
            out.append(
                Relation(
                    shown,
                    'missed',
                    relative if clean else None,
                    0,
                    f'{len(reading)} statement(s) read a changed column, and the lineage did not name this '
                    'file as a reader; it is not rewritten',
                )
            )
    if not complete:
        out.append(
            Relation(
                '(the files of the project)',
                'unproved',
                None,
                0,
                'the project holds more SQL than was read in the time or the bytes a heal gives the '
                'search for readers the lineage missed, so a file not read may read a changed column',
            )
        )
    return out


def heal(
    graph: Graph,
    root: Path,
    ontology: Any,
    text: str,
    out: Path,
    *,
    runs: int = 3,
    seed: int = 1,
    rows: int = 300,
    seconds: float = MAX_SECONDS,
    sensitive: Iterable[str] = (),
    progress: Callable[[str], None] | None = None,
) -> Heal:
    """Rewrite the SQL that reads the changed columns of ``text`` and prove nothing moved, on
    twins, under the assumptions the receipt lists.

    The patch (``heal.patch``) and the proof (``heal.json``) are built in a directory of their own
    inside ``out`` and put in place when done, so that a failed heal leaves the last as it was. No
    patch is written for a rewrite the proof did not clear, and none at all when there is none.
    """
    started = time.perf_counter()
    say = progress or (lambda _text: None)
    _validate(runs, rows, seconds, seed, text)
    statements = parse(text)
    out = Path(out)
    clock = _HealClock(seconds)
    timings: dict[str, float] = {}
    _own_directory(out)
    stage = Path(tempfile.mkdtemp(prefix='konstruct-heal-', dir=out))
    scratch = Path(tempfile.mkdtemp(dir=stage))
    try:
        step = time.perf_counter()
        say('reading the project')
        dialect = tw._dialect(graph)
        old_queries = tw.queries_of(
            graph,
            root,
            compiled=False,
            tick=lambda: clock.left('reading the project'),
            dialect=dialect.lower(),
        )
        hints = [c.sql for c in old_queries.values()]
        # A recoded value must be in the twin for the proof to say anything about it.
        for statement in statements:
            if statement['kind'] == 'recode':
                literal = statement['from']
                value = (
                    f"'{literal['text'].replace(chr(39), chr(39) * 2)}'"
                    if 'text' in literal
                    else literal['number']
                )
                hints.append(f'SELECT 1 FROM {statement["table"]} WHERE {statement["column"]} = {value}')
        schema = plan_schema(
            graph,
            root,
            ontology,
            sensitive=sensitive,
            queries=hints,
            dialect=dialect,
            rows=rows,
            listed=True,
        )
        if not schema.tables:
            raise QueryError('; '.join(schema.notes) or 'the project reads no source table')
        changes = _resolve(graph, schema, statements)
        refusals = _refusals(changes)
        # Plan the twin once: its shape, and what turns the old shape into the new.
        plan_json = json.dumps(schema.plan(seed=seed, start='2024-01-01', days=366))
        try:
            plan = _core.TwinPlan(plan_json)
        except ValueError as error:
            raise QueryError(f'the project cannot be drawn as a twin: {error}') from None
        theta = [1.0] * len(plan.params())
        drawn_rows = sum(int(n) for n in plan.row_counts(theta))
        if drawn_rows > tw.MAX_ROWS:
            raise QueryError(f'the twin has {drawn_rows:,} rows, more than a twin may have')
        sample = plan.generate(theta)
        tables = [
            {'name': t.name, 'columns': [list(c) for c in sample.columns(i)]}
            for i, t in enumerate(schema.tables)
        ]
        # A statement the twin cannot be made to satisfy is refused alone, and the others go on.
        types = {(t['name'], str(c[0]).lower()): str(c[1]) for t in tables for c in t['columns']}
        for at, change in enumerate(changes):
            spec = change.statement
            if spec['kind'] == 'move' and change.target is not None and at not in refusals:
                a = types.get((change.table.name, str(spec['via']).lower()))
                b = types.get((change.target.name, str(spec['target_via']).lower()))
                if a != b:
                    refusals[at] = (
                        f'the columns it joins on have different types in the twin ({spec["via"]} is {a}, '
                        f'{spec["target_via"]} is {b}), so a key cannot name a row of the other table'
                    )
        while True:
            active = [i for i in range(len(changes)) if i not in refusals]
            chosen = [changes[i] for i in active]
            try:
                transform = json.loads(
                    _core.heal_transform(json.dumps([c.spec() for c in chosen]), json.dumps(tables))
                )
            except ValueError as error:
                raise QueryError(f'the change cannot be shown on a twin: {error}') from None
            if not chosen:
                break
            unsatisfied = _unsatisfied(plan_json, theta, seed, runs, schema, scratch, clock, graph, transform)
            if unsatisfied is None:
                break
            refusals[active[unsatisfied.statement]] = str(unsatisfied)
        readers = _readers(graph, chosen)
        notes: list[str] = []
        refused: dict[str, Relation] = {}
        # What reads a statement that is not made is not rewritten for the others either: it would
        # be healed for one change and broken by the other.
        for at, reason in sorted(refusals.items()):
            for key in _readers(graph, [changes[at]]):
                readers.pop(key, None)
                refused[key] = Relation(
                    key,
                    'refused',
                    _path_of(graph, root, key),
                    0,
                    f'{_subject(changes[at].statement)} is not changed: {reason}',
                )
        units, texts, unit_refused, counts = _units(graph, root, chosen, readers, clock)
        for key, relation in unit_refused.items():
            refused.setdefault(key, relation)
        timings['rewrite'] = time.perf_counter() - step

        result = Heal(
            change=text,
            statements=[{**c.spec(), 'refused': refusals.get(i)} for i, c in enumerate(changes)],
            runs=runs,
            seed=seed,
            rows=rows,
            out=str(out),
        )
        edited = [u for u in units if u.edits]
        new_texts, _diff = _apply(texts, edited)
        # A rewrite that adds or takes away a statement of its file is not the rewrite it was meant
        # to be, whatever the proof of the statements it builds says.
        changed_counts = set()
        for path, written in new_texts.items():
            clock.left(f'counting the statements of {path}')
            if _statement_count(written) != counts[path]:
                changed_counts.add(path)
        for unit in edited:
            if unit.path in changed_counts:
                refused[unit.node.relation or ''] = Relation(
                    unit.node.relation or '',
                    'unproved',
                    unit.path,
                    len(unit.edits),
                    'the rewrite would change the number of statements of its file',
                )
        edited = [u for u in edited if u.path not in changed_counts]
        new_texts, _diff = _apply(texts, edited)
        new_queries, unreadable = _healed_queries(graph, root, old_queries, edited, new_texts, clock)
        for unit in edited:
            built = unit.node.relation or ''
            if built in unreadable:
                refused[built] = Relation(built, 'unproved', unit.path, len(unit.edits), unreadable[built])
        edited = [u for u in edited if (u.node.relation or '') not in unreadable]
        # A relation the twin cannot read the SQL of has no old side to compare the new one with.
        for unit in edited:
            built = unit.node.relation or ''
            if built not in old_queries:
                refused[built] = Relation(
                    built,
                    'unproved',
                    unit.path,
                    len(unit.edits),
                    'Konstruct cannot read the SQL that builds it as it is, so the proof has nothing to '
                    'compare the rewrite with',
                )
        edited = [u for u in edited if (u.node.relation or '') in old_queries]
        silent = [u for u in units if not u.edits]

        step = time.perf_counter()
        result.twin = {
            'tables': {
                t.name: n
                for t, n in zip(schema.tables, (int(n) for n in plan.row_counts(theta)), strict=True)
            },
            'before': transform['before'],
            'after': transform['after'],
        }
        result.assumptions = [
            {
                'statement': active[int(a['statement'])],
                'subject': _subject(chosen[int(a['statement'])].statement),
                'text': str(a['text']),
                'basis': 'made true in the twin; not read from a warehouse',
            }
            for a in transform['assumptions']
        ]
        for at, change in enumerate(chosen):
            if change.statement['kind'] == 'recode':
                result.assumptions.append(
                    {
                        'statement': active[at],
                        'subject': _subject(change.statement),
                        'text': (
                            f'the project, its tests and its warehouse profile name no row with '
                            f'{change.statement["to"].get("text", change.statement["to"].get("number"))!r} '
                            f'as a value of {change.column}'
                        ),
                        'basis': 'checked against the values the twin draws, which come from them',
                    }
                )
        timings['twin'] = time.perf_counter() - step

        step = time.perf_counter()
        composed: tuple[dict[str, Any], dict[str, Any]] = ({}, {})
        keys = sorted(old_queries)
        if chosen:
            proof = _prove(
                graph,
                schema,
                plan_json,
                theta,
                transform,
                old_queries,
                new_queries,
                keys,
                runs,
                seed,
                scratch,
                clock,
                say,
                composed,
            )
        else:
            proof = _Proof({key: _Result() for key in keys}, [], {})
        # A statement that touches no row of the twin shows nothing: what reads it is not proved.
        untouched = {at for at in range(len(chosen)) if proof.coverage.get(at, 0) == 0} if chosen else set()
        weak: dict[str, str] = {}
        for at in sorted(untouched):
            subject = _subject(chosen[at].statement)
            notes.append(f'the twin holds no rows with a value in {subject}')
            for key in _readers(graph, [chosen[at]]):
                weak[key] = (
                    f'the twin holds no row that {subject} touches, so a proof over it would show nothing; '
                    'raise --rows'
                )
        accepted = [
            u
            for u in edited
            if proof.results[u.node.relation or ''].identical
            and not proof.results[u.node.relation or ''].empty
            and (u.node.relation or '') not in weak
        ]
        # A rewrite stands alone only if the relations it reads are rewritten with it: prove again on
        # exactly what is kept, until it is stable.
        passes = 1
        while len(accepted) < len(edited) or passes > 1:
            if passes >= MAX_PASSES:
                accepted = []
                break
            kept = {u.node.relation or '' for u in accepted}
            again = {k: (new_queries[k] if k in kept else v) for k, v in old_queries.items()}
            passes += 1
            second = _prove(
                graph,
                schema,
                plan_json,
                theta,
                transform,
                old_queries,
                again,
                sorted(kept),
                runs,
                seed,
                scratch,
                clock,
                say,
                composed=({}, {}),
            )
            still = [
                u
                for u in accepted
                if second.results[u.node.relation or ''].identical
                and not second.results[u.node.relation or ''].empty
            ]
            if len(still) == len(accepted):
                break
            accepted = still
        timings['proof'] = time.perf_counter() - step

        # What became of each relation.
        accepted_keys = {u.node.relation or '' for u in accepted}
        edited_keys = {u.node.relation or '' for u in edited}
        relations: dict[str, Relation] = dict(refused)
        for unit in edited:
            key = unit.node.relation or ''
            found = proof.results[key]
            if key in accepted_keys:
                relations[key] = Relation(
                    key, 'healed', unit.path, len(unit.edits), None, found.rows[1] if found.rows else None
                )
            elif key in weak:
                relations[key] = Relation(key, 'unproved', unit.path, len(unit.edits), weak[key])
            elif found.identical and not found.empty:
                relations[key] = Relation(
                    key,
                    'blocked',
                    unit.path,
                    len(unit.edits),
                    'it is rewritten correctly, and reads a relation that is not healed',
                    found.rows[1] if found.rows else None,
                )
            else:
                relations[key] = Relation(
                    key,
                    'unproved',
                    unit.path,
                    len(unit.edits),
                    found.why(),
                    found.rows[1] if found.rows else None,
                    sorted(found.differing),
                )
        # The rest: relations nobody rewrote whose outputs moved or that stopped building.
        broken = {
            k
            for k in keys
            if k not in edited_keys
            and k not in refused
            and not proof.results[k].identical
            and proof.results[k].old_failed is None
            and (proof.results[k].measured or proof.results[k].new_failed is not None)
        }
        bad_keys = set(refused) | {k for k in edited_keys if k not in accepted_keys} | broken
        for key in sorted(broken):
            found = proof.results[key]
            node = old_queries[key].node
            ups = _upstream(graph, node, old_queries) & bad_keys
            if ups:
                relations[key] = Relation(
                    key,
                    'blocked',
                    None,
                    0,
                    f'it reads {sorted(ups)[0]}, which is not healed',
                    None,
                )
            else:
                relations[key] = Relation(
                    key,
                    'missed',
                    _path_of(graph, root, key),
                    0,
                    'nothing was rewritten, and ' + found.why(),
                    found.rows[1] if found.rows else None,
                    sorted(found.differing),
                )
        # What reads a changed table and could not be compared is not proved to be unmoved.
        downstream = _downstream(graph, chosen)
        for key in sorted(downstream):
            if key in relations or key in broken:
                continue
            found_result = proof.results.get(key)
            if key not in old_queries:
                why = 'Konstruct cannot read the SQL that builds it, so the proof cannot compare it'
            elif found_result is not None and (
                found_result.empty or (not found_result.identical and found_result.old_failed is not None)
            ):
                why = found_result.why()
            else:
                continue
            relations[key] = Relation(key, 'unproved', _path_of(graph, root, key), 0, why)
        for unit in silent:
            key = unit.node.relation or ''
            if key in relations or key in broken:
                continue
            quiet = proof.results.get(key)
            if quiet is not None and (quiet.old_failed is not None or quiet.empty):
                relations[key] = Relation(key, 'unproved', unit.path, 0, quiet.why())
                continue
            relations[key] = Relation(
                key,
                'unchanged',
                unit.path,
                0,
                'nothing in it reads a changed column the rewrite could find',
            )
        # What is not SQL is not rewritten or proved: it is named, so that it is changed by hand.
        for consumer, subject in _consumers(graph, changes).values():
            what = str(consumer.attrs.get('type') or consumer.kind)
            relations.setdefault(
                consumer.id,
                Relation(
                    consumer.id,
                    'missed',
                    consumer.path,
                    0,
                    f'a {what} reads {subject}; heal rewrites SQL only, so it is neither changed nor '
                    'proved: change it by hand',
                ),
            )
        if changes:
            # A refused statement is searched too: a reader of it is named, though nothing is rewritten.
            known = {r.path for r in relations.values() if r.path}
            for relation in _unlisted(graph, root, changes, set(texts) | known, clock):
                relations.setdefault(relation.relation, relation)
        result.relations = sorted(
            relations.values(), key=lambda r: ({'healed': 0}.get(r.status, 1), r.relation)
        )
        measured = [r for r in proof.results.values() if r.measured]
        result.checked = len(measured)
        result.identical = sum(1 for r in measured if r.identical)
        for key, found in proof.results.items():
            whole = {c: t for c, t in found.shapes.items() if _INTEGER.match(t[0]) and _INTEGER.match(t[1])}
            if whole:
                changed = ', '.join(f'{c} {a} to {b}' for c, (a, b) in sorted(whole.items()))
                notes.append(f'{key}: the width of an integer column differs in the new shape ({changed})')
        result.notes = notes
        unmeasurable = [k for k, r in proof.results.items() if r.old_failed is not None]
        if unmeasurable:
            result.notes.append(
                f'{len(unmeasurable)} relation(s) could not be built over the twin and are not '
                f'compared: {", ".join(sorted(unmeasurable)[:5])}'
                + (' and more' if len(unmeasurable) > 5 else '')
            )

        # The patch, and the receipt.
        final_texts, diff = _apply(texts, accepted)
        result.diff = diff
        result.files = [
            {
                'path': path,
                'edits': sum(len(u.edits) for u in accepted if u.path == path),
                'relations': sorted(u.node.relation or '' for u in accepted if u.path == path),
                'sha256_before': _sha(texts[path]),
                'sha256_after': _sha(final_texts[path]),
            }
            for path in sorted(final_texts)
        ]
        result.proof = [
            {
                'relation': key,
                'runs': found.measured,
                'identical': found.identical,
                'rows': list(found.rows) if found.rows else None,
            }
            for key, found in sorted(proof.results.items())
            if key in edited_keys
        ]
        result.twin['runs'] = proof.runs
        result.twin['coverage'] = {
            _subject(chosen[at].statement): count for at, count in sorted(proof.coverage.items())
        }
        result.twin['digits'] = DIGITS
        if diff:
            result.patch = PATCH
            (stage / PATCH).write_text(diff, encoding='utf-8')
        timings['total'] = time.perf_counter() - started
        result.seconds = timings
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0)
        descriptor = os.open(stage / RECEIPT, flags, 0o600)
        document = result.to_dict()
        document['patch_sha256'] = _sha(diff) if diff else None
        with os.fdopen(descriptor, 'w', encoding='utf-8') as handle:
            handle.write(json.dumps(document, indent=2) + '\n')
        if not diff and (out / PATCH).exists():
            (out / PATCH).unlink()
        _publish(stage, out, [RECEIPT, *([PATCH] if diff else [])])
        return result
    finally:
        shutil.rmtree(stage, ignore_errors=True)

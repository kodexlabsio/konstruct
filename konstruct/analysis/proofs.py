"""Verifiable metrics: ``konstruct prove`` and ``konstruct audit``.

A published number comes with a proof that it was computed by its declared formula over specific
rows, which an auditor checks without the warehouse and without seeing the rows. The protocol is
in ``docs/guide/proofs.md``; the cryptography, the format and the checking are the Rust core's
(``src/proof/``). This module runs the one read-only query, in the sandbox ``konstruct verify
--why`` uses, and carries files between the user and the core.

``prove`` finds the source rows behind the metric's value as :mod:`konstruct.analysis.why` does,
each with its share of every aggregate, and hands them to the core, which commits to them in a
Merkle sum tree and writes the proof (``.kproof``, public) and the holder's data file
(``.kdata``, private). ``audit`` checks a proof, issues a sample request of the auditor's seed,
and checks the openings the holder returns (``prove --open``). With the project, ``audit`` also
compares the proof's formula with the code as it is now, as the lineage lockfile compares pins.
"""

from __future__ import annotations

import base64
import binascii
import datetime as dt
import re
import secrets
import threading
import time
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

import sqlglot
from sqlglot import Dialect, TokenType, exp
from sqlglot.errors import SqlglotError

from konstruct import _core
from konstruct.analysis.diff import run_git
from konstruct.analysis.explain import Explainer, joined_reading, split_condition
from konstruct.analysis.lock import (
    CANONICAL,
    Attributor,
    Lockfile,
    Pin,
    Pinner,
    display_namer,
    find,
)
from konstruct.analysis.query import QueryError, resolve_one
from konstruct.analysis.sensitivity import Settings
from konstruct.analysis.verify import Engine
from konstruct.analysis.why import _aggregates, _share, why
from konstruct.core import jsonio
from konstruct.core.graph import Graph, Node

if TYPE_CHECKING:
    from konstruct.interfaces.layout import Style

FORMAT = 'konstruct-proof'
PROOF_SUFFIX = '.kproof'
DATA_SUFFIX = '.kdata'
REQUEST_SUFFIX = '.krequest'
OPENINGS_SUFFIX = '.kopen'

MAX_LEAVES = 5_000_000
"""The most rows one proof commits to."""

PROOF_MAX = 16 * 2**20
REQUEST_MAX = 2**20
OPENINGS_MAX = 512 * 2**20
DATA_MAX = 8 * 2**30
KEY_MAX = 2**14
"""The most bytes read of each file another party can hand over, so that a hostile or mistaken
file is refused before it is read into memory."""


class ProofError(QueryError):
    """A proof cannot be made, read or checked."""


def _read_bytes(path: Path, limit: int, what: str) -> bytes:
    """``path``'s bytes, refusing a file larger than ``limit`` before reading more than that."""
    try:
        with path.open('rb') as handle:
            data = handle.read(limit + 1)
    except OSError as error:
        raise ProofError(f'cannot read {path}: {error.strerror or error}') from error
    if len(data) > limit:
        raise ProofError(f'{path} is larger than the {limit} bytes {what} may have')
    return data


def _read_text(path: Path, limit: int, what: str) -> str:
    try:
        return _read_bytes(path, limit, what).decode('utf-8')
    except UnicodeDecodeError as error:
        raise ProofError(f'{path} is not text: {error.reason}') from error


# Values


def wire(value: Any) -> Any:
    """One cell as the core reads it: JSON null, a boolean, an integer, a float, text, or
    ``{"t": kind, "v": text}`` for a decimal and for the kinds JSON has no type for."""
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, int):
        return value if -(2**63) <= value < 2**63 else {'t': 'dec', 'v': str(value)}
    if isinstance(value, float):
        if value != value or value in (float('inf'), float('-inf')):
            return {'t': 'float', 'v': {float('inf'): 'inf', float('-inf'): '-inf'}.get(value, 'NaN')}
        return value
    if isinstance(value, Decimal):
        return {'t': 'dec', 'v': format(value, 'f')} if value.is_finite() else {'t': 'float', 'v': str(value)}
    if isinstance(value, dt.datetime):
        return {'t': 'timestamp', 'v': value.isoformat(sep=' ')}
    if isinstance(value, dt.date):
        return {'t': 'date', 'v': value.isoformat()}
    if isinstance(value, dt.time):
        return {'t': 'time', 'v': value.isoformat()}
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {'t': 'bytes', 'v': bytes(value).hex()}
    return {'t': type(value).__name__.lower(), 'v': str(value)}


# Keys


def read_key(path: Path) -> bytes:
    """The 32-byte ed25519 seed in the key file the user supplied: 64 hexadecimal digits, a
    PKCS#8 PEM (``openssl genpkey -algorithm ed25519``) or the 32 raw bytes. Nothing else is read,
    stored or generated."""
    raw = _read_bytes(path, KEY_MAX, 'a signing key')
    text = raw.strip()
    try:
        decoded = text.decode('ascii')
    except UnicodeDecodeError:
        decoded = ''
    if len(text) == 64 and decoded:
        try:
            return bytes.fromhex(decoded)
        except ValueError:
            pass
    if decoded.startswith('-----BEGIN PRIVATE KEY-----'):
        body = ''.join(line for line in decoded.splitlines() if not line.startswith('-----'))
        try:
            der = base64.b64decode(body, validate=True)
        except (binascii.Error, ValueError):
            der = b''
        # PKCS#8 of an ed25519 key: a fixed 16-byte header and the 32-byte seed.
        if len(der) == 48 and der[:16] == bytes.fromhex('302e020100300506032b657004220420'):
            return der[16:]
    if len(raw) == 32:
        return raw
    raise ProofError(
        f'{path} is not an ed25519 key: expected 64 hexadecimal digits, a PKCS#8 PEM, or 32 raw bytes'
    )


_SPKI_ED25519 = bytes.fromhex('302a300506032b6570032100')
_HEX = '0123456789abcdefABCDEF'


def public_key_text(value: str, *, allow_file: bool = False) -> str:
    """A public key as 64 hexadecimal digits, from the digits or, where ``allow_file``, from a PEM
    ``PUBLIC KEY`` file. A file of bare hexadecimal digits is refused: it could as well hold a
    secret, and a secret read as a public key may end up in a message or a log. Nothing here
    prints what it was given."""
    text = value.strip()
    if len(text) == 64 and all(c in _HEX for c in text):
        return text.lower()
    if allow_file and len(text) < 4096 and '\n' not in text:
        path = Path(text)
        try:
            is_file = path.is_file()
        except OSError:
            is_file = False
        if is_file:
            try:
                raw = _read_bytes(path, KEY_MAX, 'the public key file')
            except ProofError:
                raise
            decoded = raw.decode('ascii', errors='replace').strip()
            if decoded.startswith('-----BEGIN PUBLIC KEY-----'):
                body = ''.join(line for line in decoded.splitlines() if not line.startswith('-----'))
                try:
                    der = base64.b64decode(body, validate=True)
                except (binascii.Error, ValueError):
                    der = b''
                if len(der) == 44 and der[:12] == _SPKI_ED25519:
                    return der[12:].hex()
            raise ProofError(
                'the file is not a PEM public key of an ed25519 key '
                '(a file of bare hexadecimal digits is refused: it could hold a secret key; '
                'give the 64 digits of a public key directly instead)'
            )
    raise ProofError(
        'a public key is 64 hexadecimal digits' + (', or a PEM public key file' if allow_file else '')
    )


# Results


@dataclass
class Proved:
    """A proof that was made."""

    metric: str
    """The metric's column, as the proof names it."""
    where: dict[str, str]
    """The filter that picked the row of a grouped model, as column and value."""
    result: str
    """The proven value, as the proof prints it."""
    id: str
    """The proof's identifier: the digest of its contents, which a signature covers."""
    root: str
    """The sealed root of the Merkle sum tree over the contributing source rows."""
    leaves: int
    """How many leaves the tree has: the input rows of the step that computes the metric."""
    signed: bool
    """Whether the proof carries an ed25519 signature."""
    public_key: str | None
    """The signer's public key, in hexadecimal digits."""
    recomputable: bool
    """Whether an opened row's share and filters can be recomputed from its values."""
    formula: str
    """The composed formula, down to source columns."""
    digest: str
    """The formula's digest, ``blake2b-256:`` and hexadecimal digits."""
    aggregates: list[str]
    """The aggregates the sum tree carries, such as ``SUM(...)``."""
    notes: list[str]
    """What the proof could not state: a filter or a share dropped from recomputation, and why."""
    proof: str = field(repr=False)
    """The proof file's text."""
    data: bytes = field(repr=False)
    """The holder's data file: every committed leaf."""
    path: str | None = None
    """Where the ``.kproof`` was written."""
    data_path: str | None = None
    """Where the ``.kdata`` was written."""
    seconds: float = 0.0
    """How long making the proof took."""
    timings: dict[str, float] = field(default_factory=dict)
    """Seconds per phase: query, encode, commit and write."""

    def to_dict(self) -> dict[str, Any]:
        return {
            'metric': self.metric,
            'where': self.where,
            'result': self.result,
            'id': self.id,
            'root': self.root,
            'leaves': self.leaves,
            'signed': self.signed,
            'public_key': self.public_key,
            'recomputable': self.recomputable,
            'formula': self.formula,
            'digest': self.digest,
            'aggregates': self.aggregates,
            'notes': self.notes,
            'proof': self.path,
            'data': self.data_path,
            'seconds': round(self.seconds, 3),
            'timings': {k: round(v, 3) for k, v in self.timings.items()},
        }

    def text(self, style: Style | None = None) -> str:
        from konstruct.interfaces.render import proved_lines, show

        return show(proved_lines, self, style)

    def __str__(self) -> str:
        return self.text()


@dataclass
class CodeCheck:
    """Whether the proof's formula still means what the code now says."""

    holds: bool
    """Whether the formula, its conditions and its sources are what the proof states."""
    commit: str | None
    """The commit the proof was made at."""
    head: str | None
    """The commit checked out now."""
    dirty: bool
    """Whether the working tree has uncommitted changes."""
    lines: list[str] = field(default_factory=list)
    """What changed, one line each."""
    changes: list[dict[str, Any]] = field(default_factory=list)
    """The same, with the commits that made each change."""
    notes: list[str] = field(default_factory=list)
    """What the check could not decide."""

    def to_dict(self) -> dict[str, Any]:
        return {
            'holds': self.holds,
            'commit': self.commit,
            'head': self.head,
            'uncommitted': self.dirty,
            'changes': self.changes,
            'notes': self.notes,
        }


@dataclass
class Audited:
    """What checking a proof found."""

    proof: str
    """The proof file's path."""
    ok: bool
    """Whether the proof's own checks all held."""
    checks: list[dict[str, Any]]
    """Each check's name, status (pass, fail or skip) and message."""
    id: str | None = None
    """The proof's identifier."""
    metric: str | None = None
    """The metric the proof is about."""
    result: str | None = None
    """The result the proof states."""
    leaves: int | None = None
    """How many leaves the commitment has."""
    signed: bool = False
    """Whether the proof carries a signature."""
    public_key: str | None = None
    """The key that signed it."""
    request: str | None = None
    """The sample request written, to send to the holder."""
    openings: dict[str, Any] | None = None
    """The result of checking the holder's openings."""
    code: CodeCheck | None = None
    """Whether the formula still matches the code, when asked."""
    notes: list[str] = field(default_factory=list)
    """What the proof states it could not do: the notes the holder's proof carries."""
    accepted_unchecked: list[str] = field(default_factory=list)
    """What was passed over because the auditor accepted it unchecked, named so that it is seen."""
    unchecked: list[dict[str, str]] = field(default_factory=list)
    """Everything the audit cannot check on an opened row, each with its category."""
    code_compared: bool = False
    """Whether the formula was compared with the code as it is now (``--code``). Without it a
    proof can be made of a formula the code never had."""

    @property
    def passed(self) -> bool:
        return (
            self.ok
            and (self.openings is None or bool(self.openings['ok']))
            and (self.code is None or self.code.holds)
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            'proof': self.proof,
            'ok': self.passed,
            'id': self.id,
            'metric': self.metric,
            'result': self.result,
            'leaves': self.leaves,
            'signed': self.signed,
            'public_key': self.public_key,
            'checks': self.checks,
            'notes': self.notes,
            'accepted_unchecked': self.accepted_unchecked,
            'unchecked': self.unchecked,
            'code_compared': self.code_compared,
            'request': self.request,
            'openings': self.openings,
            'code': self.code.to_dict() if self.code else None,
        }

    def text(self, style: Style | None = None) -> str:
        from konstruct.interfaces.render import audited_lines, show

        return show(audited_lines, self, style)

    def __str__(self) -> str:
        return self.text()


@dataclass
class Opened:
    """The openings a holder made for a request."""

    request: str
    """The request file answered."""
    openings: str
    """The ``.kopen`` file written."""
    leaves: list[int]
    """The indices of the leaves opened."""
    seconds: float = 0.0
    """How long opening took."""

    def to_dict(self) -> dict[str, Any]:
        return {'request': self.request, 'openings': self.openings, 'leaves': self.leaves}

    def text(self, style: Style | None = None) -> str:
        from konstruct.interfaces.render import opened_lines, show

        return show(opened_lines, self, style)

    def __str__(self) -> str:
        return self.text()


# Making a proof


T = TypeVar('T')

MAX_FORMULA = 1_000_000
"""The longest composed formula or condition read, in characters."""


MAX_DEPTH = 256
"""How deeply brackets and ``CASE`` may nest in text from a proof. sqlglot's parser is compiled, so
Python's recursion limit does not stop it: deep enough nesting overflows the C stack and ends the
process."""
MAX_OPENERS = 2_000
"""How many opening brackets and ``CASE`` one text from a proof may hold."""
MAX_PIN_TEXT = 100_000
"""The longest string, and (ten times it) the most text in all, of a proof's pin and relations."""
_CLOSER = {
    TokenType.R_PAREN: TokenType.L_PAREN,
    TokenType.R_BRACKET: TokenType.L_BRACKET,
    TokenType.R_BRACE: TokenType.L_BRACE,
    TokenType.END: TokenType.CASE,
}
"""What each closer closes, and only that: an unquoted ``end`` used as a name closes no bracket."""
_OPENS = frozenset(_CLOSER.values())
_SQL_KEYS = frozenset({'formula', 'conditions', 'filters'})
"""The keys of a pin and its relations whose strings are SQL, which the project's dialect parses."""


def _shape(text: str, dialect: str | None = None) -> tuple[int, int] | None:
    """The deepest nesting of brackets and ``CASE`` in ``text`` and the number of openers, from
    the tokens of ``dialect`` (the one that will parse it): its tokenizer is linear and never
    recurses, folds a string into one token and drops a comment, so a closer inside either does not
    lower the depth, as it would in a count of characters. Each closer closes only its own opener,
    and a closer that matches none is ignored. None where the dialect cannot tokenize the text."""
    try:
        tokens = Dialect.get_or_raise(dialect).tokenize(text)
    except (SqlglotError, RecursionError):
        return None
    stack: list[TokenType] = []
    deepest = openers = 0
    for token in tokens:
        kind = token.token_type
        if kind in _OPENS:
            stack.append(kind)
            openers += 1
            deepest = max(deepest, len(stack))
        elif (opener := _CLOSER.get(kind)) is not None and stack and stack[-1] == opener:
            stack.pop()
    return deepest, openers


def _unsafe(text: str, dialect: str | None = None) -> str | None:
    """Why ``text`` is not given to the SQL parser of ``dialect``, or None where it is safe to
    parse: it cannot be tokenized, its brackets nest too deeply or it holds too many openers."""
    shape = _shape(text, dialect)
    if shape is None:
        return 'it cannot be tokenized'
    if shape[0] > MAX_DEPTH:
        return f'brackets or CASE nested more than {MAX_DEPTH} deep'
    if shape[1] > MAX_OPENERS:
        return f'more than {MAX_OPENERS} opening brackets and CASE'
    return None


def _condition_parts(text: str) -> list[str]:
    """The texts that reading a recorded condition parses, as ``Explainer.condition`` and
    ``condition_terms`` cut them from it: the SQL after the first ``: `` and the reading a join
    names in its label."""
    label, rest = split_condition(text)
    parts = [rest]
    reading = joined_reading(label)[1]
    if reading is not None:
        parts.append(f'{reading}._')
    return parts


def _check_pin_text(dialect: str | None, *parts: Any) -> None:
    """Refuses the pin and relations of a proof (JSON read from the other party) that are too large
    or too deep to be given to the SQL parser of the project's ``dialect``, before anything reads
    them. A formula or condition the dialect cannot tokenize is refused, not skipped; other text
    (a term's definition) is prose, which is only measured where it can be tokenized. Raises
    ValueError."""
    pending: list[tuple[str, Any]] = [('', part) for part in parts]
    total = 0
    while pending:
        key, part = pending.pop()
        if isinstance(part, str):
            total += len(part)
            if len(part) > MAX_PIN_TEXT or total > 10 * MAX_PIN_TEXT:
                raise ValueError(f'the pin is too large to compare with the code ({total} characters)')
            reason = _unsafe(part, dialect)
            if reason is not None and (key in _SQL_KEYS or _shape(part, dialect) is not None):
                raise ValueError(f'the pin has text that is not read: {reason}')
            if key in _SQL_KEYS:
                # The parts of a condition that explain parses are not the text: a quote or a comment
                # that hides a bracket from the whole shows it in a part.
                for piece in _condition_parts(part):
                    if _shape(piece, dialect) is not None and (reason := _unsafe(piece, dialect)) is not None:
                        raise ValueError(f'the pin has text that is not read: {reason}')
        elif isinstance(part, dict):
            pending.extend((str(k), v) for k, v in part.items())
        elif isinstance(part, list):
            pending.extend((key, v) for v in part)


STACK = 256 * 1024 * 1024
"""The stack of the thread that parses text from a proof, in bytes. It is address space, committed
only as it is used. sqlglot's parser is compiled and recurses on nesting, about 375 levels in each
megabyte, so this holds more than the size caps let a text nest, and a mistake in the checks above
costs a refusal and not the process."""
_STACK_LOCK = threading.Lock()
_WORKER: ThreadPoolExecutor | None = None
_WORKER_NAME = 'konstruct-proof-parse'


def _worker() -> ThreadPoolExecutor:
    """The one thread that reads text from a proof, started once with a stack of ``STACK`` bytes.
    The stack size is process-wide, so it is raised only while that thread starts, and every other
    thread, started before or after, has the default."""
    global _WORKER
    with _STACK_LOCK:
        if _WORKER is None:
            pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix=_WORKER_NAME)
            previous = threading.stack_size(STACK)
            try:
                pool.submit(lambda: None).result()  # starts the thread, which keeps this stack
            except RuntimeError as error:
                pool.shutdown(wait=False)
                raise ProofError(
                    f'cannot start a thread of {STACK >> 20} MB to read the formula: {error}'
                ) from error
            finally:
                threading.stack_size(previous)
            _WORKER = pool
        return _WORKER


def _on_big_stack(work: Callable[[], T]) -> T:
    """The result of ``work``, run on the thread with a stack of ``STACK`` bytes (one at a time:
    a call from that thread runs at once)."""
    if threading.current_thread().name.startswith(_WORKER_NAME):
        return work()
    return _worker().submit(work).result()


def _parse(text: str, into: Any = None) -> exp.Expr | None:
    """``text`` as SQL, or None where it cannot be read (or is too long or too deep to try)."""
    if len(text) > MAX_FORMULA or _unsafe(text) is not None:
        return None
    try:
        return sqlglot.parse_one(text, into=into) if into else sqlglot.parse_one(text)
    except (SqlglotError, RecursionError):
        return None


def _outer(tree: exp.Expr) -> list[exp.AggFunc]:
    """The aggregates of ``tree`` that are not inside another aggregate: the ones the formula's
    result is made of, in order."""
    return [a for a in _aggregates(tree) if a.find_ancestor(exp.AggFunc) is None]


def _outer_placeholders(tree: exp.Expr, dialect: str) -> str:
    """``tree`` with each outer aggregate written ``$0``, ``$1`` in order."""
    tree = tree.copy()
    for at, aggregate in enumerate(_outer(tree)):
        target = aggregate.parent if isinstance(aggregate.parent, exp.Filter) else aggregate
        replacement = exp.column(f'__kp_agg{at}')
        if target is tree:
            tree = replacement
        else:
            target.replace(replacement)
    return re.sub(r'__kp_agg(\d+)', r'$\1', tree.sql(dialect=dialect))


def _flat(composed: str | None, functions: list[str]) -> tuple[list[str | None], list[bool], str] | None:
    """Each outer aggregate's share as the composed formula, over source columns, states it (what
    an auditor recomputes from an opened row's own values), whether the aggregate is of an
    aggregate (its share is then the value of the inner step, which no row alone gives, so it is
    None), and the formula's result over its aggregates written ``$0``, ``$1``. None where the
    composed formula cannot be read or is not the proof's aggregates."""
    tree = _parse(composed) if composed else None
    if tree is None:
        return None
    found = _outer(tree)
    if len(found) != len(functions):
        return None
    shares: list[str | None] = []
    nested_flags: list[bool] = []
    for aggregate, function in zip(found, functions, strict=True):
        nested = any(node is not aggregate for node in aggregate.find_all(exp.AggFunc))
        if nested:
            # A distinct aggregate has no share of a row, nested or not.
            if type(aggregate).__name__.upper() != function or isinstance(aggregate.this, exp.Distinct):
                return None
            shares.append(None)
        else:
            share, meta = _share(aggregate, 'duckdb')
            if meta.function != function or not meta.decomposable:
                return None
            shares.append(share.sql(dialect='duckdb'))
        nested_flags.append(nested)
    return shares, nested_flags, _outer_placeholders(tree, 'duckdb')


_FLOATING = (exp.Div, exp.Avg, exp.Sqrt, exp.Exp, exp.Ln, exp.Log, exp.Pow, exp.Stddev, exp.Variance)
_FLOAT_TYPES = {exp.DType.FLOAT, exp.DType.DOUBLE}


def _floating(composed: str | None) -> bool:
    """Whether the formula computes in floating point, where the warehouse's values are within
    rounding of an exact evaluation and only then. Read from the formula, never from the values a
    holder wrote."""
    tree = _parse(composed) if composed else None
    if tree is None:
        return False
    if any(isinstance(node, _FLOATING) for node in tree.walk()):
        return True
    return any(
        isinstance(node, exp.Cast) and node.to.this in _FLOAT_TYPES for node in tree.find_all(exp.Cast)
    )


def _scripts(name: str) -> set[str]:
    return {unicodedata.name(c, 'UNKNOWN').split()[0] for c in name if c.isalpha()}


def _suspicious(texts: list[str]) -> list[str]:
    """Names in the formula and the conditions that can be mistaken for another: one that is not
    in NFKC form, or that mixes scripts (a Cyrillic letter in a Latin word), which show as
    the name they imitate and are another column."""
    found: dict[str, None] = {}
    for text in texts:
        tree = _parse(text, exp.Condition) or _parse(text)
        if tree is None:
            continue
        for identifier in tree.find_all(exp.Identifier):
            name = str(identifier.this)
            if unicodedata.normalize('NFKC', name) != name or len(_scripts(name)) > 1:
                found[name] = None
    return list(found)


def _category(name: str, part: exp.Expr | None) -> str:
    """The kind of thing no row decides that a condition is: what an auditor accepts by name."""
    words = name.upper().split()
    if 'HAVING' in words or (part is not None and part.find(exp.AggFunc) is not None):
        return 'having'
    if 'QUALIFY' in words or (part is not None and part.find(exp.Window, exp.Subquery) is not None):
        return 'window'
    if 'LIMIT' in words or 'OFFSET' in words:
        return 'limit'
    if 'DISTINCT' in words:
        return 'distinct'
    return 'condition'


MAX_AGGREGATES = 64
MAX_CONDITIONS = 256
MAX_FORMULA_TEXT = 100_000
"""What a derivation reads of a proof, at most. Deriving is quadratic in the aggregates and the
conditions, and the proof is the other party's file."""


def _within_limits(composed: str | None, conditions: list[str], functions: list[str]) -> None:
    if len(functions) > MAX_AGGREGATES:
        raise ValueError(f'too many aggregates to derive ({len(functions)}; at most {MAX_AGGREGATES})')
    if len(conditions) > MAX_CONDITIONS:
        raise ValueError(f'too many conditions to derive ({len(conditions)}; at most {MAX_CONDITIONS})')
    size = len(composed or '') + sum(len(c) for c in conditions)
    if size > MAX_FORMULA_TEXT:
        raise ValueError(f'the formula and conditions are too large to derive ({size} characters)')
    openers = sum((_shape(text) or (0, MAX_OPENERS + 1))[1] for text in [composed or '', *conditions])
    if openers > MAX_OPENERS:
        raise ValueError(
            f'the formula and conditions have too many brackets to derive (at most {MAX_OPENERS})'
        )


def derive(composed: str | None, conditions: list[str], functions: list[str]) -> dict[str, Any]:
    """What the composed formula and the lineage's conditions give (see :func:`_derive`), read on a
    thread with the stack of ``STACK`` bytes."""
    return _on_big_stack(lambda: _derive(composed, conditions, functions))


def _derive(composed: str | None, conditions: list[str], functions: list[str]) -> dict[str, Any]:
    """What the composed formula and the lineage's conditions give for the proof's own shares,
    filters and result formula, which an audit holds the proof's to. The result formula is always
    derived, of an aggregate of aggregates too (its outer expression), and is None only where the
    composed formula cannot be read as the proof's aggregates: the audit then fails. A share that
    is the value of an inner step is None and marked ``nested``, and a condition no single row
    decides is listed under its category, for the auditor to accept by name or not."""
    _within_limits(composed, conditions, functions)
    flat = _flat(composed, functions)
    shares, nested, result = (
        flat if flat is not None else ([None] * len(functions), [False] * len(functions), None)
    )
    predicates, rest = _predicates(conditions)
    unchecked = [{'category': c, 'text': f'the condition {t} is not decided by a row alone'} for c, t in rest]
    if any(nested):
        # A leaf of such a proof is a group of rows, so no filter reads one row of it.
        unchecked += [
            {
                'category': 'nested',
                'text': f'the filter {p} applies to the rows beneath each leaf, which were not verified',
            }
            for p in predicates
        ]
        predicates = []
    return {
        'float': _floating(composed),
        'aggregates': [
            {'function': f, 'share': shares[i], 'nested': nested[i]} for i, f in enumerate(functions)
        ],
        'result': result,
        'predicates': predicates,
        'unchecked': unchecked,
        'suspicious': _suspicious([composed or '', *conditions]) if composed or conditions else [],
    }


def _rows_text(conditions: list[str]) -> tuple[list[str], list[str], list[str]]:
    """The conditions a pin states, as filters, joins and grain."""
    filters, joins, grain = [], [], []
    for condition in conditions:
        head = condition.lstrip().upper()
        if head.startswith('GROUP BY'):
            grain.append(condition)
        elif head.startswith('WHERE'):
            filters.append(condition)
        else:
            joins.append(condition)
    return filters, joins, grain


_NO_ROW_DECIDES = ('HAVING', 'QUALIFY', 'LIMIT', 'OFFSET', 'DISTINCT')


def _predicates(conditions: list[str]) -> tuple[list[str], list[tuple[str, str]]]:
    """The row conditions of a pin that a row's own values decide (each WHERE conjunct and each
    inner join's ON condition, as the pin prints them: ``WHERE: ...``, ``JOIN ON: ...``), and the
    conditions that no row decides, each with its category (HAVING, QUALIFY, LIMIT, OFFSET,
    DISTINCT, a filter over an aggregate or a window). A condition that cannot be read stays in
    the first list as it is written, so that an audit says it cannot be evaluated rather than
    passing over it."""
    found: list[str] = []
    rest: list[tuple[str, str]] = []
    for condition in conditions:
        label, _, body = condition.partition(':')
        name = label.strip().upper()
        if name in {'WHERE', 'JOIN ON'} and body.strip():
            tree = _parse(body.strip(), exp.Condition)
            if tree is None:
                found.append(body.strip())
            else:
                for part in _conjuncts(tree):
                    if part.find(exp.AggFunc, exp.Window, exp.Subquery) is not None:
                        rest.append((_category(name, part), f'{name}: {part.sql(dialect="duckdb")}'))
                    else:
                        found.append(part.sql(dialect='duckdb'))
        elif any(word in name.split() for word in _NO_ROW_DECIDES):
            rest.append((_category(name, None), condition))
    return list(dict.fromkeys(found)), rest


def _conjuncts(tree: exp.Expr) -> list[exp.Expr]:
    """The conjuncts of ``tree`` in order, found with a stack: a condition of tens of thousands of
    ANDs is the other party's to write, and must not exhaust Python's."""
    found: list[exp.Expr] = []
    pending = [tree]
    while pending:
        part = pending.pop()
        if isinstance(part, exp.Paren) and isinstance(part.this, exp.And):
            part = part.this
        if isinstance(part, exp.And):
            pending.append(part.expression)
            pending.append(part.this)
        else:
            found.append(part)
    return found


def code_state(root: Path) -> dict[str, Any]:
    """The commit checked out, and whether tracked files have uncommitted changes."""
    commit = run_git(root, 'rev-parse', '--verify', '-q', 'HEAD', check=False).strip()
    status = run_git(root, 'status', '--porcelain', '--untracked-files=no', check=False) if commit else ''
    return {'commit': commit or 'none', 'dirty': bool(status.strip())}


def prove(
    graph: Graph,
    root: Path,
    warehouse: str | Path | Engine,
    metric: Node | str,
    where: Mapping[str, str] | None = None,
    *,
    as_of: str | None = None,
    sign_key: Path | None = None,
    max_rows: int = 1_000_000,
    settings: Settings | None = None,
) -> Proved:
    """Compute ``metric`` in the read-only sandbox and prove it.

    ``where`` picks the row of the metric's model when the model has more than one; ``as_of`` is
    the reporting date the holder states, recorded and signed but not enforced. ``sign_key`` is
    the file of an ed25519 key the user supplies; without it the proof is unsigned.

    Raises:
        ProofError: The metric cannot be proven: it is not an aggregate that decomposes, the SQL
            cannot be traced, or the rows do not give the value.
    """
    started = time.perf_counter()
    seed = read_key(sign_key) if sign_key is not None else None
    node = resolve_one(graph, metric) if isinstance(metric, str) else metric
    where = dict(where or {})
    traced = why(
        graph,
        root,
        warehouse,
        node,
        where,
        limit=MAX_LEAVES,
        max_rows=max_rows,
        settings=settings,
        max_witnesses=MAX_LEAVES,
        keyless=True,
        left_out=False,
    )
    queried = time.perf_counter()
    label = traced.label
    if not traced.aggregates:
        raise ProofError(
            f'{label} is not computed by an aggregate: a proof is of SUM, COUNT, MIN, MAX, AVG and '
            'ratios of them over rows'
        )
    undecomposable = [a.sql for a in traced.aggregates if not a.decomposable]
    if undecomposable:
        raise ProofError(
            f'{label} uses {", ".join(undecomposable)}, which does not split into a share per row: '
            'a proof is of SUM, COUNT, MIN, MAX, AVG and ratios of them'
        )
    if traced.matches == 0:
        raise ProofError(f'no row of {label.rsplit(".", 1)[0]} matches the key; there is no value to prove')
    if traced.consistent is False:
        raise ProofError(
            f'the rows behind {label} do not add up to its value, so there is nothing to prove: '
            + '; '.join(traced.notes[:2])
        )
    if traced.capped or not traced.contributions:
        raise ProofError(f'no source row contributes to {label}, so there is nothing to commit to')
    if traced.result_expression is None:
        raise ProofError(f'the value of {label} is not a function of its aggregates')

    pinner = Pinner(graph, root, None)
    pin = pinner.pin(node)
    functions = [a.function for a in traced.aggregates]
    composed = pin.formula or traced.composed or traced.expression or ''
    try:
        derived = derive(composed, pin.conditions, functions)
    except (ValueError, RecursionError) as error:
        raise ProofError(f'the formula of {label} cannot be derived: {error}') from error
    if derived['result'] is None:
        raise ProofError(
            f'the formula of {label} cannot be read as its aggregates ({composed}), so no audit could '
            'hold the proof to it, and none is made'
        )
    if derived['suspicious']:
        raise ProofError(
            f'the formula of {label} has names that can be mistaken for others: {", ".join(derived["suspicious"])}'
        )
    aggregates = []
    for aggregate, given in zip(traced.aggregates, derived['aggregates'], strict=True):
        entry: dict[str, Any] = {'function': aggregate.function, 'sql': aggregate.sql}
        if given['share'] is not None:
            entry['share'] = given['share']
        aggregates.append(entry)
    filters, joins, grain = _rows_text(pin.conditions)
    stored, relations = Lockfile(pins=[pin], canonical=CANONICAL).stored()
    pin_data = stored[0][0].to_dict(stored[0][1])
    notes = list(traced.notes)
    if traced.masked:
        notes.append(f'Sensitive values are masked in the committed rows: {", ".join(traced.masked)}.')
    state = code_state(root)
    body = {
        'metric': {'name': label, 'column': node.id, 'where': where, 'as_of': as_of},
        'result': {'value': wire(traced.value)},
        'formula': {
            'expression': traced.expression,
            'composed': composed,
            'float': derived['float'],
            'fingerprint': pin.fingerprint,
            'aggregates': aggregates,
            'result': derived['result'],
            'predicates': derived['predicates'],
        },
        'lineage': {
            'sources': pin.sources,
            'filters': filters,
            'joins': joins,
            'grain': grain,
            'conditions': pin.conditions,
            'pin': pin_data,
            'relations': [{'name': n, 'conditions': c} for n, c in sorted(relations.items())],
        },
        'code': {**state, 'konstruct': graph.meta.get('konstruct_version')},
        'created': dt.datetime.now(dt.UTC).replace(microsecond=0).isoformat(),
        'notes': notes,
    }
    leaves = [
        {
            'rows': [
                {'relation': r.key or r.relation, 'values': {k: wire(v) for k, v in r.values.items()}}
                for r in c.rows
            ],
            'shares': [wire(v) for v in c.values],
        }
        for c in traced.contributions
    ]
    encoded = time.perf_counter()
    try:
        text, data = _core.proof_commit(
            jsonio.dumps(body), jsonio.dumps(leaves).encode('utf-8'), secrets.token_bytes(32), seed
        )
    except ValueError as error:
        raise ProofError(str(error)) from error
    finished = time.perf_counter()
    proof = jsonio.loads(text)
    return Proved(
        metric=label,
        where=where,
        result=proof['result']['text'],
        id=proof['id'],
        root=proof['commitment']['root'],
        leaves=proof['commitment']['leaves'],
        signed='signature' in proof,
        public_key=proof.get('signature', {}).get('public_key'),
        recomputable=any(a.get('share') for a in proof['formula']['aggregates'])
        or bool(proof['formula']['predicates']),
        formula=proof['formula']['composed'],
        digest=proof['formula']['digest'],
        aggregates=[a['sql'] for a in proof['formula']['aggregates']],
        notes=proof['notes'],
        proof=text,
        data=data,
        seconds=finished - started,
        timings={
            'query': queried - started,
            'encode': encoded - queried,
            'commit': finished - encoded,
        },
    )


def default_path(proved: Proved, directory: Path) -> Path:
    """Where a proof is written when no path is given: ``<directory>/<column>[-key].kproof``."""
    stem = proved.metric.replace('/', '_')
    if proved.where:
        stem += '-' + '-'.join(f'{k}-{v}' for k, v in proved.where.items())
    safe = ''.join(c if c.isalnum() or c in '._-' else '_' for c in stem)
    return directory / f'{safe}{PROOF_SUFFIX}'


def write(proved: Proved, path: Path, root: Path | None = None) -> Proved:
    """Write the proof and, beside it, the holder's data file (``.kdata``)."""
    path = Path(path)
    data_path = path.with_suffix(DATA_SUFFIX)
    path.parent.mkdir(parents=True, exist_ok=True)
    jsonio.write_text(path, proved.proof)
    _write_bytes(data_path, proved.data)
    base = Path.cwd() if root is None else root
    proved.path = _shown(path, base)
    proved.data_path = _shown(data_path, base)
    return proved


def _shown(path: Path, base: Path) -> str:
    resolved = path.resolve()
    return str(resolved.relative_to(base.resolve())) if resolved.is_relative_to(base.resolve()) else str(path)


def _write_bytes(path: Path, data: bytes) -> None:
    import os
    import tempfile

    descriptor, name = tempfile.mkstemp(prefix=f'.{path.name}.', dir=path.parent)
    try:
        with os.fdopen(descriptor, 'wb') as handle:
            handle.write(data)
        Path(name).replace(path)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise


# Opening and auditing


def open_sample(request: Path, data: Path | None = None, out: Path | None = None) -> Opened:
    """The holder's side: the leaves a sample request asks for, with their Merkle paths, from the
    data file ``prove`` wrote (by default beside the request, with the suffix ``.kdata``)."""
    started = time.perf_counter()
    data = data or request.with_suffix(DATA_SUFFIX)
    out = out or request.with_suffix(OPENINGS_SUFFIX)
    request_text = _read_text(request, REQUEST_MAX, 'a sample request')
    data_bytes = _read_bytes(data, DATA_MAX, 'a data file')
    try:
        openings, leaves = _core.proof_open(request_text, data_bytes)
    except ValueError as error:
        raise ProofError(str(error)) from error
    out.parent.mkdir(parents=True, exist_ok=True)
    jsonio.write_text(out, openings)
    return Opened(str(request), str(out), leaves, time.perf_counter() - started)


METHODS = ('both', 'units', 'leaves')


def audit(
    proof: Path,
    *,
    public_key: str | None = None,
    sample: int | None = None,
    method: str = 'both',
    data: Path | None = None,
    seed: str | None = None,
    accept_unchecked: bool = False,
    accept: Sequence[str] = (),
    allow_key_file: bool = False,
    graph: Graph | None = None,
    root: Path | None = None,
) -> Audited:
    """Check a proof without the warehouse.

    Always checks its structure, id, signature, that the shares, filters and result formula it
    evaluates are what its composed formula and conditions give, that its sum tree aggregates to
    its result, and that everything it states of a row can be evaluated. What cannot be checked
    fails the check unless its category is in ``accept`` (``accept_unchecked`` accepts every
    category), and the result then names it; the result formula is derived and never accepted
    unchecked. A proof is compared with the code only with ``graph`` and ``root``, and says that
    it was not otherwise. With ``sample``, writes a request for
    that many leaves chosen uniformly and, by ``method``, as many points of the total amount
    (``both``, ``units`` or ``leaves``), drawn from a seed the auditor chooses now (``seed`` as
    hexadecimal digits of at least 16 bytes, or random), beside the proof. With ``data``, a
    folder, checks the openings the holder returned there against that request. With ``graph``
    and ``root``, compares the formula with the code as it is now.
    """
    text = _read_text(proof, PROOF_MAX, 'a proof')
    key = public_key_text(public_key, allow_file=allow_key_file) if public_key else None
    body: dict[str, Any] | None
    try:
        parsed = jsonio.loads(text)
        body = parsed if isinstance(parsed, dict) else None
    except ValueError:
        body = None
    accepted = [*accept, *(['*'] if accept_unchecked else [])]
    derived = _derive_from(body) if body is not None else None
    report = jsonio.loads(_core.proof_audit(text, key, accepted, jsonio.dumps(derived) if derived else None))
    result = Audited(str(proof), bool(report['ok']), report['checks'])
    result.id = report.get('id')
    result.leaves = report.get('leaves')
    result.signed = bool(report.get('signed'))
    result.public_key = report.get('public_key')
    result.accepted_unchecked = list(report.get('accepted_unchecked', []))
    result.unchecked = list(report.get('unchecked', []))
    if body is not None:
        try:
            result.metric = str(body['metric']['name'])
            result.result = str(body['result']['text'])
            result.notes = [str(n) for n in body.get('notes', [])]
        except (KeyError, TypeError):
            pass
    if graph is not None and root is not None and body is not None and report['ok']:
        try:
            result.code = check_code(graph, root, body)
        except (KeyError, TypeError, ValueError) as error:
            raise ProofError(f'the proof cannot be compared with the code: {error}') from error
        result.code_compared = True
        again = _current_derivation(graph, root, body)
        if again is None:
            result.checks.append(
                {
                    'name': 'derivation (code now)',
                    'status': 'fail',
                    'message': 'the shares, filters and result formula cannot be derived from the code as it is now',
                }
            )
            result.ok = False
        else:
            now = jsonio.loads(_core.proof_audit(text, key, accepted, jsonio.dumps(again)))
            for check in now['checks']:
                if check['name'] == 'derivation':
                    result.checks.append({**check, 'name': 'derivation (code now)'})
                    result.ok = result.ok and check['status'] != 'fail'
    if body is not None:
        result.checks.append(_code_check(result))
    if not result.ok:
        return result
    request_path = proof.with_suffix(REQUEST_SUFFIX)
    if data is not None:
        result.openings = _check_openings(
            proof, text, request_path, data, accepted, jsonio.dumps(derived) if derived else None
        )
    elif sample is not None:
        if sample < 1:
            raise ProofError('a sample is at least one leaf or one point')
        if method not in METHODS:
            raise ProofError(f'a method is one of {", ".join(METHODS)}')
        if method == 'units':
            raise ProofError(
                'a sample of points drawn by amount alone is refused: it does not find an error towards '
                'zero (a refund stated as a sum of 0), which only draws of leaves find, so use --method '
                'both or leaves'
            )
        try:
            seed_bytes = bytes.fromhex(seed) if seed else secrets.token_bytes(32)
            request = _core.proof_request(
                text,
                sample if method in ('both', 'leaves') else 0,
                sample if method in ('both', 'units') else 0,
                seed_bytes,
            )
        except ValueError as error:
            raise ProofError(str(error)) from error
        jsonio.write_text(request_path, request)
        result.request = str(request_path)
    return result


def _code_check(result: Audited) -> dict[str, str]:
    """The line that says whether the formula was held to the code, so that a proof that was not
    compared with it does not read as one that was."""
    if result.code is None:
        return {
            'name': 'code',
            'status': 'skip',
            'message': 'the formula was not compared with the code (run with --code)',
        }
    if result.code.holds:
        return {
            'name': 'code',
            'status': 'pass',
            'message': 'the formula, conditions and sources are what the code says now',
        }
    return {'name': 'code', 'status': 'fail', 'message': 'the code no longer says what the proof states'}


def _derive_from(body: Mapping[str, Any]) -> dict[str, Any] | None:
    """What the proof's own composed formula and conditions give."""
    try:
        formula = body['formula']
        functions = [str(a['function']) for a in formula['aggregates']]
        conditions = [str(c) for c in body['lineage']['conditions']]
        return derive(str(formula['composed']), conditions, functions)
    except (KeyError, TypeError, ValueError, RecursionError):
        return None


def _current_derivation(graph: Graph, root: Path, body: Mapping[str, Any]) -> dict[str, Any] | None:
    """What the code as it is now gives, for the proof's functions: the formula and conditions of
    the pin the proof names, rebuilt from the current graph."""
    try:
        relations = {r['name']: list(r['conditions']) for r in body['lineage'].get('relations', [])}
        old = Pin.from_dict(body['lineage']['pin'], relations)
        node = find(graph, old.column, old.id)
        if node is None:
            return None
        now = Pinner(graph, root, None).pin(node)
        functions = [str(a['function']) for a in body['formula']['aggregates']]
    except (KeyError, TypeError, ValueError, QueryError):
        return None
    try:
        return derive(now.formula, now.conditions, functions)
    except (ValueError, RecursionError):
        return None


def _check_openings(
    proof: Path, text: str, request_path: Path, data: Path, accept: list[str], derived: str | None
) -> dict[str, Any]:
    stem = proof.with_suffix(OPENINGS_SUFFIX).name
    found = (data / stem) if data.is_dir() else data
    if not found.is_file():
        raise ProofError(
            f'no openings at {found}: ask the holder for the file `konstruct prove --open` wrote'
        )
    if not request_path.is_file():
        raise ProofError(f'no sample request at {request_path}: issue one with `konstruct audit --sample N`')
    report = _core.proof_check_openings(
        text,
        _read_text(request_path, REQUEST_MAX, 'a sample request'),
        _read_text(found, OPENINGS_MAX, 'a file of openings'),
        accept,
        derived,
    )
    parsed: dict[str, Any] = jsonio.loads(report)
    parsed['file'] = str(found)
    return parsed


def check_code(graph: Graph, root: Path, body: Mapping[str, Any]) -> CodeCheck:
    """Whether the proof's formula, conditions and sources are what the code says now: the
    lineage lockfile's comparison of the proof's pin with this build, naming the commits that
    changed it. The pin is the other party's text, which this build's dialect parses: it is
    measured in that dialect first, and read on a thread with the stack of ``STACK`` bytes."""
    lineage = body['lineage']
    dialect = graph.meta.get('dialect')
    _check_pin_text(
        dialect if isinstance(dialect, str) else None, lineage['pin'], lineage.get('relations', [])
    )
    return _on_big_stack(lambda: _check_code(graph, root, body))


def _check_code(graph: Graph, root: Path, body: Mapping[str, Any]) -> CodeCheck:
    lineage = body['lineage']
    state = code_state(root)
    commit = body['code'].get('commit')
    head = state['commit'] if state['commit'] != 'none' else None
    relations = {r['name']: list(r['conditions']) for r in lineage.get('relations', [])}
    old = Pin.from_dict(lineage['pin'], relations)
    node = find(graph, old.column, old.id)
    notes: list[str] = []
    change, _ = Pinner(graph, root, None).compare(old, node, display_namer(graph), notes, when='proved')
    check = CodeCheck(change is None, commit, head, bool(state['dirty']), notes=notes)
    if commit and head and commit != head:
        check.notes.append(f'the code is at {head[:7]}; the proof was made at {commit[:7]}')
    if change is not None:
        pinner = Pinner(graph, root, None)
        attribute = Attributor(graph, root, pinner, None)
        attribute.since = (body.get('created', ''), commit or '')
        try:
            change.changed_by = attribute(change, old, node)
        except Exception as error:  # history unavailable: the change itself is still reported
            check.notes.append(f'git history could not be read: {error}')
        check.lines = change.lines()
        check.changes = [change.to_dict()]
    return check


def explainer(graph: Graph) -> Explainer:
    return Explainer(graph)

"""A private data handshake between two organisations: how many customers they share, what those
customers are worth to one of them and whether their definitions agree, learned without either side
showing the other a customer list.

The work is the Rust core's (``src/handshake/``: normalising identifiers, the protocol on
ristretto255, the files); this module reads the rows from a warehouse or a file, resolves the entity
and the metric through the project's ontology, writes the files the core returns and describes what
each step reveals.

The steps are files that travel over any channel::

    konstruct handshake start --entity customer --key email -o offer.kh      # one side
    konstruct handshake answer offer.kh -o answer.kh                         # the other
    konstruct handshake finish answer.kh                                     # the first again
"""

from __future__ import annotations

import contextlib
import datetime as dt
import re
from dataclasses import dataclass, field
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

from konstruct import _core
from konstruct.core import jsonio

if TYPE_CHECKING:
    from konstruct.interfaces.layout import Style
    from konstruct.interfaces.project import Project

__all__ = [
    'HandshakeAnswer',
    'HandshakeError',
    'HandshakeOffer',
    'HandshakeResult',
    'Source',
    'answer',
    'finish',
    'start',
]

DEFAULT_STATE = 'konstruct-handshake.state'
"""Where a side keeps its secret between steps when ``--state`` does not name a file."""
DEFAULT_PAD = 1000
DEFAULT_MIN_OVERLAP = 10
DEFAULT_VALID_FOR = 7 * 24 * 3600
DEFAULT_DEADLINE = 3600
DEFAULT_SCALE = 2
MAX_SCALE = 12

_PART = r'[A-Za-z_][A-Za-z0-9_$]*'
_RELATION = re.compile(rf'^{_PART}(\.{_PART}){{0,2}}$')
_COLUMN = re.compile(rf'^{_PART}$')
_DURATION = re.compile(r'^(\d+)([smhd]?)$')
_UNITS = {'': 1, 's': 1, 'm': 60, 'h': 3600, 'd': 86400}


class HandshakeError(Exception):
    """A handshake step that was refused or could not be run. ``code`` names the kind
    (``malformed``, ``invalid_point``, ``too_large``, ``deadline``, ``expired``, ``mismatch``,
    ``bound``, ``refused``, ``state``, ``io``, ``input`` or ``source``) and the message says what to do."""

    def __init__(self, message: str, code: str = 'input') -> None:
        super().__init__(message)
        self.code = code


@dataclass
class Source:
    """Where a side's rows are: a table of a warehouse, or a CSV or Parquet file.

    Leave ``table`` and ``column`` out to have the project's ontology name them from the entity and
    the key."""

    table: str | None = None
    """A relation, as ``table``, ``schema.table`` or ``database.schema.table``."""
    column: str | None = None
    """The column that identifies one instance (an email address, a phone number, an id)."""
    sum_column: str | None = None
    """The column of the same table whose values are totalled over the overlap."""
    file: str | None = None
    """A ``.csv`` or ``.parquet`` file to read instead of a table."""
    warehouse: str | None = None
    """A DuckDB file, or a ``postgresql://`` URL; the project's own warehouse when left out."""


def _quote(name: str, what: str, pattern: re.Pattern[str]) -> str:
    if not pattern.match(name):
        raise HandshakeError(
            f'{what} {name!r} is not a plain name (letters, digits and underscores, '
            'with dots between the parts of a table)',
            'input',
        )
    return '.'.join('"' + part + '"' for part in name.split('.'))


MAX_DEADLINE = 366 * 24 * 3600


def _within(name: str, value: int, low: int, high: int) -> int:
    """``value`` when it lies in ``[low, high]``, so the core is never handed a number it cannot hold."""
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise HandshakeError(f'{name} must be a whole number from {low} to {high}', 'input')
    return value


def _check_sizes(pad: int | None, min_overlap: int, deadline: int, valid_for: int | None = None) -> None:
    if pad is not None:
        _within('--pad', pad, 1, _core.HANDSHAKE_MAX_SET)
    _within('--min-overlap', min_overlap, 1, _core.HANDSHAKE_MAX_SET)
    _within('--deadline', deadline, 1, MAX_DEADLINE)
    if valid_for is not None:
        _within('--valid-for', valid_for, 1, _core.HANDSHAKE_MAX_VALIDITY)


_MISSING_COLUMN = re.compile(r'Referenced column|\bcolumn \S+ (does not exist|not found)', re.IGNORECASE)


def _read_failure(error: Exception) -> str:
    """A column that is not there is the person's mistake (a usage error); a table or file that cannot
    be read is a failure of the run."""
    return 'input' if _MISSING_COLUMN.search(str(error)) else 'source'


def duration(text: str) -> int:
    """Seconds in ``7d``, ``12h``, ``30m``, ``90s`` or a number of seconds."""
    found = _DURATION.match(text.strip())
    if not found or int(found.group(1)) == 0 or len(found.group(1)) > 9:
        raise HandshakeError(f'{text!r} is not a duration (use 7d, 12h, 30m or 90s)', 'input')
    return int(found.group(1)) * _UNITS[found.group(2)]


def _iso(epoch: int) -> str:
    try:
        return dt.datetime.fromtimestamp(epoch, dt.UTC).strftime('%Y-%m-%dT%H:%M:%SZ')
    except (OverflowError, ValueError, OSError):
        # A time past what a date can show is printed as the number a file gave.
        return str(epoch)


def _scaled(value: Any, scale: int, row: int) -> int:
    """``value`` in units of 10^-scale, rounded half to even; a null is zero."""
    if value is None:
        return 0
    try:
        number = (
            value
            if isinstance(value, Decimal)
            else Decimal(repr(value) if isinstance(value, float) else str(value))
        )
        if not number.is_finite():
            raise InvalidOperation
        scaled = int((number * (Decimal(10) ** scale)).to_integral_value(ROUND_HALF_EVEN))
    except (InvalidOperation, ValueError, ArithmeticError) as error:
        raise HandshakeError(f'row {row} has a value that is not a number: {value!r}', 'input') from error
    if scaled > _core.HANDSHAKE_MAX_SUM:
        raise HandshakeError(
            f'row {row} has a value of {value!r}, more than a sum can carry at {scale} decimal places',
            'input',
        )
    return scaled


def _text(value: Any) -> str:
    return '' if value is None else str(value)


# Reading rows


def _connector(source: Source, project: Project | None) -> Any:
    from konstruct.inputs.warehouse import DuckDBConnector, PostgresConnector

    where = source.warehouse
    if where:
        if where.startswith(('postgres://', 'postgresql://')):
            return PostgresConnector(where)
        path = Path(where)
        if not path.is_file():
            raise HandshakeError(f'--warehouse {where} is not a DuckDB file or a postgresql:// URL', 'source')
        return DuckDBConnector(path.resolve())
    if project is None:
        raise HandshakeError(
            'name the data: --warehouse, or --file, or run in a project with a warehouse', 'input'
        )
    from konstruct.engine.config import ConfigError, dbt_projects, discover_warehouses

    config = project.config()
    refused: list[str] = []
    for warehouse in discover_warehouses(config, dbt_projects(config)):
        if warehouse.type in ('duckdb', 'postgres', 'postgresql'):
            try:
                return warehouse.connector(config.root)
            except ConfigError as error:
                refused.append(str(error))
    detail = f' ({"; ".join(refused)})' if refused else ''
    raise HandshakeError(
        f'the project has no DuckDB or Postgres warehouse to read{detail}; pass --warehouse or --file',
        'source',
    )


def read_rows(
    source: Source, scale: int, project: Project | None = None
) -> tuple[list[str], list[int] | None]:
    """The identifiers, and the values when ``sum_column`` is set, of a source, read-only.

    A value is in units of ten to the minus ``scale`` (cents, at the default of two) and a null
    value counts as zero.
    """
    column = _quote(source.column or '', 'the column', _COLUMN)
    selected = f'cast({column} as varchar)'
    if source.sum_column:
        selected += f', {_quote(source.sum_column, "the sum column", _COLUMN)}'
    if source.file:
        rows = _read_file(source.file, selected)
    else:
        from konstruct.inputs.warehouse import query

        table = _quote(source.table or '', 'the table', _RELATION)
        connector = _connector(source, project)
        try:
            found = query(connector, f'select {selected} from {table}')
        except Exception as error:
            raise HandshakeError(f'cannot read {source.table}: {error}', _read_failure(error)) from error
        if found is None:
            raise HandshakeError('this warehouse cannot run SQL; pass --file', 'source')
        rows = found
    keys = [_text(row[0]) for row in rows]
    if not source.sum_column:
        return keys, None
    return keys, [_scaled(row[1], scale, index + 1) for index, row in enumerate(rows)]


def _read_file(file: str, selected: str) -> list[tuple[Any, ...]]:
    import duckdb

    path = Path(file)
    reader = {'.csv': 'read_csv_auto', '.tsv': 'read_csv_auto', '.parquet': 'read_parquet'}.get(
        path.suffix.lower()
    )
    if reader is None:
        raise HandshakeError(f'{file}: a source file is .csv, .tsv or .parquet', 'input')
    if not path.is_file():
        raise HandshakeError(f'{file} is not a file', 'source')
    connection = duckdb.connect(':memory:')
    try:
        return [
            tuple(r)
            for r in connection.execute(f'select {selected} from {reader}(?)', [str(path)]).fetchall()
        ]
    except duckdb.Error as error:
        raise HandshakeError(f'cannot read {file}: {error}', _read_failure(error)) from error
    finally:
        connection.close()


# The ontology


def _find_column(project: Project, entity: str, key: str) -> tuple[str, str, Any]:
    """The table and column that hold ``key`` of ``entity``, and the entity's detail."""
    from konstruct.analysis.query import QueryError

    try:
        detail = project.entity(entity)
    except QueryError as error:
        raise HandshakeError(f'{error}; or name the data with --table and --column', 'input') from error
    wanted = key.lower().replace(' ', '_')
    labels: list[str] = []
    for prop in detail.properties:
        if prop.name == wanted:
            labels += prop.columns
    labels += [label for label in detail.entity.keys if label.rsplit('.', 1)[-1].lower() == wanted]
    if not labels:
        known = sorted(
            {p.name for p in detail.properties} | {k.rsplit('.', 1)[-1] for k in detail.entity.keys}
        )
        raise HandshakeError(
            f'entity {detail.entity.name!r} has no column {key!r} (it has {", ".join(known[:12]) or "none"}); '
            'or name the data with --table and --column',
            'input',
        )
    table, _, column = labels[0].rpartition('.')
    return table, column, detail


def _metric_column(project: Project, name: str, table: str) -> tuple[str, Any]:
    """The column of ``table`` that holds the metric ``name``, and the metric."""
    from konstruct.analysis.query import QueryError

    try:
        found = project.metric(name)
    except QueryError as error:
        raise HandshakeError(f'{error}; or name the column with --sum-column', 'input') from error
    chosen = next((m for m in found.metrics if not m.proposed), found.metrics[0] if found.metrics else None)
    if chosen is None:
        raise HandshakeError(f'no metric {name!r}; name its column with --sum-column', 'input')
    for column in chosen.columns:
        relation, _, leaf = column.column.rpartition('.')
        if relation == table:
            return leaf, chosen
    held = ', '.join(c.column for c in chosen.columns) or 'no column'
    raise HandshakeError(
        f'metric {chosen.name!r} is held in {held}, not in {table}; point --table at a relation that '
        'holds both the key and the value, or name the value with --sum-column',
        'input',
    )


def definition_digests(entity: Any = None, metric: Any = None) -> dict[str, str]:
    """The definitions a side states, each as a SHA-256 of its normalised wording, by name.

    Only equality can be learned from one: ``konstruct handshake`` reports each as agreeing or
    differing, and which side holds which wording stays with that side. A short wording (a currency
    code) can be guessed from its digest."""
    facts: list[tuple[str, list[str]]] = []
    if entity is not None:
        facts.append(('entity.definition', _wording(entity.entity.description)))
    if metric is not None:
        facts.append(('metric.definition', _wording(metric.definition)))
        facts.append(('metric.unit', _wording(metric.unit)))
        facts.append(('metric.currency', _wording(metric.currency)))
        facts.append(('metric.aggregation', _wording(metric.aggregation)))
        facts.append(('metric.grain', _wording(metric.grain)))
        facts.append(('metric.filters', list(metric.filters)))
        facts.append(('metric.formula', _wording(metric.formula)))
    return _core.handshake_definitions(facts)


def _wording(text: str | None) -> list[str]:
    return [text] if text else []


def _guess_normaliser(*names: str | None) -> str:
    joined = ' '.join(n.lower() for n in names if n)
    if 'email' in joined or 'e_mail' in joined:
        return 'email'
    if any(word in joined for word in ('phone', 'mobile', 'msisdn')):
        return 'phone'
    return 'text'


def _core_call(function: Any, *args: Any, **kwargs: Any) -> Any:
    try:
        return function(*args, **kwargs)
    except _core.HandshakeFailure as failure:
        code, message = failure.args
        raise HandshakeError(message, code) from None


# Results


def _reveal_lines(style: Style | None, title: str, lines: list[str]) -> list[Any]:
    from konstruct.interfaces.layout import Text, blank, header, paragraph

    plain = style
    if plain is None:
        from konstruct.interfaces.layout import Style as _Style

        plain = _Style()
    out: list[Any] = [header(title, '')]
    for line in lines:
        out += paragraph(plain, Text(line), indent=0, hanging=2) if line else [blank()]
    return out


def _render(title: str, lines: list[str], style: Style | None) -> str:
    from konstruct.interfaces.layout import Style as _Style

    style = style or _Style()
    return style.render(_reveal_lines(style, title, lines))


@dataclass
class Sizes:
    """What reading the rows made of them."""

    rows: int
    """Rows read."""
    dropped: int
    """Rows left out: empty, or not of the kind the normaliser reads."""
    distinct: int
    """Distinct identifiers after normalising."""
    padded: int
    """The size of the list in the file, the distinct count rounded up to the padding bucket."""


def _sizes(found: dict[str, int]) -> Sizes:
    return Sizes(found['rows'], found['dropped'], found['distinct'], found['padded'])


@dataclass
class Agreement:
    """Whether one definition both sides state is the same."""

    name: str
    status: str
    """``agree``, ``differ``, ``ours_only`` or ``theirs_only``."""


def _agreement(found: list[dict[str, str]]) -> list[Agreement]:
    return [Agreement(item['name'], item['status']) for item in found]


def _agreement_lines(items: list[Agreement]) -> list[str]:
    if not items:
        return []
    words = {
        'agree': 'agree',
        'differ': 'differ',
        'ours_only': 'only you state it',
        'theirs_only': 'only they state it',
    }
    return ['', 'Definitions:', *(f'  {item.name}: {words[item.status]}' for item in items)]


@dataclass
class HandshakeOffer:
    """The first step: an offer file, and what it tells the other side."""

    FORMAT_VERSION: ClassVar[int] = 1

    file: str
    state: str
    id: str
    entity: str
    key: str
    normaliser: str
    sum: str | None
    min_overlap: int
    pad: int
    expires: str
    sizes: Sizes
    definitions: list[str] = field(default_factory=list)

    def reveals(self) -> list[str]:
        return [
            f'The offer holds {self.sizes.padded} blinded points. Each is an identifier hashed to a '
            'curve point and multiplied by a secret only this side holds, so no identifier, and no hash '
            'of one, can be read or tested from the file.',
            f'It tells the other side: you hold between {max(self.sizes.padded - self.pad + 1, 1)} and '
            f'{self.sizes.padded} identifiers; the entity ({self.entity}), the key ({self.key}), how '
            f'identifiers are written ({self.normaliser}), the smallest overlap you will show '
            f'({self.min_overlap})'
            + (f', that you ask for a sum of {self.sum}' if self.sum else '')
            + (f', and a digest of each of {len(self.definitions)} definitions' if self.definitions else '')
            + '.',
            'The file holds no identifier and nothing to test a guess against. Once it is answered, '
            'though, you learn how many identifiers you share, and a party that picks what it sends can '
            'turn that count into which ones: it can send a single identifier it suspects, or give '
            'identifiers values that a total then separates. Padding does not stop this.',
        ]

    def to_dict(self) -> dict[str, Any]:
        return {
            'step': 'start',
            'file': self.file,
            'state': self.state,
            'id': self.id,
            'entity': self.entity,
            'key': self.key,
            'normaliser': self.normaliser,
            'sum': self.sum,
            'min_overlap': self.min_overlap,
            'pad': self.pad,
            'expires': self.expires,
            'sizes': {
                'rows': self.sizes.rows,
                'dropped': self.sizes.dropped,
                'distinct': self.sizes.distinct,
                'padded': self.sizes.padded,
            },
            'definitions': self.definitions,
            'reveals': self.reveals(),
        }

    def text(self, style: Style | None = None) -> str:
        """The result as the CLI prints it: plain text, as ``str()`` gives, or drawn for a
        terminal with ``style``."""
        lines = [
            f'Offer written to {self.file} ({self.sizes.distinct} identifiers from {self.sizes.rows} rows'
            + (f', {self.sizes.dropped} not of kind {self.normaliser} left out' if self.sizes.dropped else '')
            + f'; padded to {self.sizes.padded}).',
            f'Your secret is in {self.state} (mode 0600): keep it until you finish, and do not send it.',
            f'Valid until {self.expires}. Send {self.file} to the other side, then run '
            f'`konstruct handshake finish ANSWER --state {self.state}` on their answer.',
            '',
            'What this reveals:',
            *(f'  {line}' for line in self.reveals()),
        ]
        return _render('Handshake offer', lines, style)

    def __str__(self) -> str:
        return self.text()


@dataclass
class HandshakeAnswer:
    """The second step: an answer file, and what it tells the other side."""

    FORMAT_VERSION: ClassVar[int] = 1

    file: str
    state: str
    offer: str
    entity: str
    key: str
    normaliser: str
    sum: str | None
    scale: int
    min_overlap: int
    pad: int
    expires: str
    offer_size: int
    sizes: Sizes
    agreement: list[Agreement] = field(default_factory=list)

    def reveals(self) -> list[str]:
        lines = [
            f'The answer holds your {self.sizes.padded} identifiers blinded by a secret you hold, and '
            f'their {self.offer_size} points blinded again by it. Neither can be read: they name no '
            'identifier, and a party that follows the protocol learns from them only how many are shared.',
            f'It tells them: you hold between {max(self.sizes.padded - self.pad + 1, 1)} and '
            f'{self.sizes.padded} identifiers, and the smallest overlap you will show ({self.min_overlap}).',
        ]
        if self.sum:
            lines.append(
                f'Each identifier carries its {self.sum} encrypted under a key only you hold, at '
                f'{self.scale} decimal places. A party that follows the protocol adds the ones that are shared '
                'and cannot open any one; only you can read the total, and only if they send it back. A '
                'party that does not can add any subset of them, a single one included, but cannot read '
                'the result: you read it. It learns one customer only if you tell it the total you read, '
                'so do not share it, or answer with --no-sum.'
            )
        return lines

    def to_dict(self) -> dict[str, Any]:
        return {
            'step': 'answer',
            'file': self.file,
            'state': self.state,
            'offer': self.offer,
            'entity': self.entity,
            'key': self.key,
            'normaliser': self.normaliser,
            'sum': self.sum,
            'scale': self.scale if self.sum else None,
            'min_overlap': self.min_overlap,
            'pad': self.pad,
            'expires': self.expires,
            'offer_size': self.offer_size,
            'sizes': {
                'rows': self.sizes.rows,
                'dropped': self.sizes.dropped,
                'distinct': self.sizes.distinct,
                'padded': self.sizes.padded,
            },
            'agreement': [{'name': a.name, 'status': a.status} for a in self.agreement],
            'reveals': self.reveals(),
        }

    def text(self, style: Style | None = None) -> str:
        """The result as the CLI prints it: plain text, as ``str()`` gives, or drawn for a
        terminal with ``style``."""
        lines = [
            f'Answer written to {self.file} ({self.sizes.distinct} identifiers from {self.sizes.rows} rows'
            + (f', {self.sizes.dropped} not of kind {self.normaliser} left out' if self.sizes.dropped else '')
            + f'; padded to {self.sizes.padded}).',
            f'You learned: they hold {self.offer_size} identifiers or fewer, as {self.entity} by {self.key}.',
            f'Your secret is in {self.state} (mode 0600).'
            + (
                ' Keep it: it opens the sum, and finishing with their receipt needs it.'
                if self.sum
                else ' Keep it: finishing with their receipt needs it.'
            ),
            f'Send {self.file} back. The offer was valid until {self.expires}.',
            '',
            'What this reveals:',
            *(f'  {line}' for line in self.reveals()),
            *_agreement_lines(self.agreement),
        ]
        return _render('Handshake answer', lines, style)

    def __str__(self) -> str:
        return self.text()


@dataclass
class HandshakeResult:
    """The last step: what one side learned."""

    FORMAT_VERSION: ClassVar[int] = 1

    role: str
    """``starter`` after an answer, ``answerer`` after a receipt."""
    count: int | None
    """Customers in both sets, or None when fewer than ``threshold`` and so withheld."""
    threshold: int
    sum: str | None = None
    """The answerer's own total over the overlap, as a decimal in the metric's unit."""
    metric: str | None = None
    my_size: int | None = None
    their_size: int | None = None
    receipt: str | None = None
    """The receipt file written, when one was asked for."""
    receipt_sum: bool = False
    agreement: list[Agreement] = field(default_factory=list)

    def reveals(self) -> list[str]:
        if self.role == 'starter':
            if self.receipt is None:
                return ['Nothing was sent: the other side learns nothing from this step.']
            if self.count is None:
                return [
                    'The receipt says only that the overlap was below the minimum. It does not hide the '
                    'count from a party that studies the files, only from one that runs this tool.'
                ]
            return [
                'The receipt tells them the size of the overlap'
                + (
                    f' and carries the total of their {self.metric}, encrypted for them'
                    if self.receipt_sum
                    else ''
                )
                + '. It names no customer, but the other side may have chosen what it sent so that '
                'the count or the total says more than it seems to.'
            ]
        return ['Nothing is sent: this step only reads.']

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            'step': 'finish',
            'role': self.role,
            'count': self.count,
            'withheld': self.count is None,
            'threshold': self.threshold,
            'sum': self.sum,
            'metric': self.metric,
            'my_size': self.my_size,
            'their_size': self.their_size,
            'receipt': self.receipt,
            'agreement': [{'name': a.name, 'status': a.status} for a in self.agreement],
            'reveals': self.reveals(),
        }
        return data

    def text(self, style: Style | None = None) -> str:
        """The result as the CLI prints it: plain text, as ``str()`` gives, or drawn for a
        terminal with ``style``."""
        lines: list[str] = []
        if self.count is None:
            lines.append(
                f'The overlap is below the minimum of {self.threshold}, so this tool does not show it. '
                'The files still determine it, so the minimum is a courtesy of this tool and not a '
                'protection against a party that reads them.'
            )
        else:
            lines.append(f'{self.count} customers are in both sets.')
        if self.sum is not None:
            lines.append(f'Their total {self.metric}, from your values: {self.sum}.')
        elif self.role == 'answerer' and self.metric and self.count is not None:
            lines.append(f'The receipt carries no total of {self.metric}.')
        if self.their_size is not None:
            lines.append(f'They hold {self.their_size} identifiers or fewer; you offered {self.my_size}.')
        if self.metric and self.role == 'starter' and self.count is not None:
            lines.append(
                f'They sent {self.metric} encrypted: only they can read its total, and only if you send '
                'a receipt (-o).'
            )
        if self.receipt:
            lines.append(f'Receipt written to {self.receipt}.')
        lines += ['', 'What this reveals:', *(f'  {line}' for line in self.reveals())]
        lines += _agreement_lines(self.agreement)
        return _render('Handshake result', lines, style)

    def __str__(self) -> str:
        return self.text()


# The steps


def _write(path: str, text: str) -> None:
    try:
        _core.write_text(Path(path), text)
    except OSError as error:
        raise HandshakeError(f'cannot write {path}: {error.strerror or error}', 'io') from error


def _write_or_discard(path: str, text: str, state: str) -> None:
    """Write a file; if that fails, the state made for it goes too, so no secret outlives a handshake
    that has nothing to send."""
    try:
        _write(path, text)
    except HandshakeError:
        with contextlib.suppress(Exception):
            _core.handshake_discard(state)
        raise


def start(
    source: Source,
    *,
    entity: str,
    output: str | Path,
    key: str | None = None,
    state: str | Path = DEFAULT_STATE,
    sum: str | None = None,
    normaliser: str | None = None,
    pad: int = DEFAULT_PAD,
    min_overlap: int = DEFAULT_MIN_OVERLAP,
    valid_for: int = DEFAULT_VALID_FOR,
    deadline: int = DEFAULT_DEADLINE,
    project: Project | None = None,
) -> HandshakeOffer:
    """Make an offer: this side's identifiers blinded by a secret, in a file to send, and the state
    file that keeps the secret.

    Args:
        source: Where the identifiers are; with no table or column given, the ontology's.
        entity: What the identifiers identify (``customer``).
        output: The offer file to write.
        key: The column that identifies one instance (``email``); defaults to the source's column.
        state: The file that keeps the secret until the handshake finishes (created new, mode 0600).
        sum: A metric to ask the other side to total over the overlap, by name.
        normaliser: How identifiers are written before hashing (``exact``, ``text``, ``email``,
            ``email+plus``, ``email+dots``, ``email+plus+dots``, ``phone`` or ``phone:44``); inferred
            from the key's name when left out.
        pad: Round the list's size up to a multiple of this, so the exact size is not shown.
        min_overlap: The smallest overlap shown; a smaller one is withheld.
        valid_for: Seconds the offer can be answered for.
        deadline: Seconds a step may take.
        project: The project whose ontology names the table and column.

    Raises:
        HandshakeError: The data cannot be read, or the core refused the request.
    """
    _check_sizes(pad, min_overlap, deadline, valid_for)
    table, column, detail, metric = source.table, source.column, None, None
    if not source.file and not (table and column):
        if project is None:
            raise HandshakeError('name the data with --table and --column, or --file', 'input')
        if not key:
            raise HandshakeError('name the key column with --key (for example --key email)', 'input')
        table, column, detail = _find_column(project, entity, key)
    if sum and project is not None and table and project.has_graph():
        try:
            _, metric = _metric_column(project, sum, table)
        except HandshakeError:
            metric = None
    resolved = Source(table, column or key, None, source.file, source.warehouse)
    spec = normaliser or _guess_normaliser(key, column)
    keys, _ = read_rows(resolved, DEFAULT_SCALE, project)
    state_path = str(state)
    result = _core_call(
        _core.handshake_start,
        keys,
        entity=entity,
        key=key or column or entity,
        normaliser=spec,
        state_path=state_path,
        sum_metric=sum,
        definitions=definition_digests(detail, metric),
        pad=pad,
        min_overlap=min_overlap,
        valid_for=valid_for,
        deadline=deadline,
    )
    _write_or_discard(str(output), result['offer'], state_path)
    return HandshakeOffer(
        file=str(output),
        state=state_path,
        id=result['id'],
        entity=entity,
        key=key or column or entity,
        normaliser=spec,
        sum=sum,
        min_overlap=min_overlap,
        pad=pad,
        expires=_iso(result['expires']),
        sizes=_sizes(result['stats']),
        definitions=sorted(definition_digests(detail, metric)),
    )


def answer(
    offer: str | Path,
    source: Source,
    *,
    output: str | Path,
    key: str | None = None,
    state: str | Path = DEFAULT_STATE,
    no_sum: bool = False,
    sum_metric: str | None = None,
    scale: int = DEFAULT_SCALE,
    normaliser: str | None = None,
    pad: int | None = None,
    min_overlap: int = DEFAULT_MIN_OVERLAP,
    deadline: int = DEFAULT_DEADLINE,
    project: Project | None = None,
) -> HandshakeAnswer:
    """Answer an offer: this side's identifiers blinded, and the offer's points blinded again.

    With a sum asked for (and ``no_sum`` not set), each identifier carries a value, from the
    ontology's metric of the offer's name or from ``source.sum_column``, encrypted so that only this
    side can read a total.

    Raises:
        HandshakeError: The offer is expired, too small, hostile or disagrees with the settings, or
            the data cannot be read.
    """
    if not 0 <= scale <= MAX_SCALE:
        raise HandshakeError(f'--scale must be between 0 and {MAX_SCALE}', 'input')
    _check_sizes(pad or None, min_overlap, deadline)
    header = _core_call(_core.handshake_peek, str(offer))
    pad = pad or header['pad']
    table, column, detail, metric = source.table, source.column, None, None
    chosen_key = key or header['key']
    if not source.file and not (table and column):
        if project is None:
            raise HandshakeError('name the data with --table and --column, or --file', 'input')
        table, column, detail = _find_column(project, header['entity'], chosen_key)
    asked = None if no_sum else (sum_metric or header['sum'])
    sum_column = source.sum_column
    if asked and not sum_column:
        if project is not None and table and project.has_graph():
            sum_column, metric = _metric_column(project, asked, table)
        else:
            raise HandshakeError(
                f'the offer asks for a sum of {asked}: name its column with --sum-column, or answer '
                'without it using --no-sum',
                'input',
            )
    elif asked and project is not None and table and project.has_graph():
        try:
            _, metric = _metric_column(project, asked, table)
        except HandshakeError:
            metric = None
    if no_sum or not header['sum']:
        sum_column, asked = None, None
    resolved = Source(table, column or chosen_key, sum_column, source.file, source.warehouse)
    keys, values = read_rows(resolved, scale, project)
    state_path = str(state)
    result = _core_call(
        _core.handshake_answer,
        str(offer),
        keys,
        state_path=state_path,
        values=values,
        normaliser=normaliser,
        sum_metric=asked,
        scale=scale,
        definitions=definition_digests(detail, metric),
        pad=pad,
        min_overlap=min_overlap,
        deadline=deadline,
    )
    _write_or_discard(str(output), result['answer'], state_path)
    return HandshakeAnswer(
        file=str(output),
        state=state_path,
        offer=result['offer_id'],
        entity=result['entity'],
        key=result['key'],
        normaliser=result['normaliser'],
        sum=asked,
        scale=scale,
        min_overlap=min_overlap,
        pad=pad,
        expires=_iso(result['expires']),
        offer_size=result['offer_size'],
        sizes=_sizes(result['stats']),
        agreement=_agreement(result['agreement']),
    )


def _decimal(total: int, scale: int) -> str:
    return f'{Decimal(total).scaleb(-scale):.{scale}f}' if scale else str(total)


def discard(state: str | Path = DEFAULT_STATE) -> None:
    """Erase a state file that :func:`finish` kept.

    Raises:
        HandshakeError: The state cannot be erased.
    """
    _core_call(_core.handshake_discard, str(state))


def finish(
    file: str | Path,
    *,
    state: str | Path = DEFAULT_STATE,
    receipt: str | Path | None = None,
    deadline: int = DEFAULT_DEADLINE,
    keep_state: bool = False,
) -> HandshakeResult:
    """Finish with an answer (the side that made the offer) or a receipt (the side that answered),
    and delete the state file, unless ``keep_state``: a caller that has more to check before the
    result counts (as `konstruct assure` does) keeps it and erases it with :func:`discard` once the
    result is used.

    With an answer, ``receipt`` names a file to write that tells the other side the size of the
    overlap and carries the encrypted total they asked for; without it nothing is sent.

    Raises:
        HandshakeError: The file is hostile, expired, for another handshake, or the state is missing.
    """
    _within('--deadline', deadline, 1, MAX_DEADLINE)
    kind = _core_call(_core.handshake_kind, str(file))
    found = _core_call(
        _core.handshake_finish,
        str(file),
        str(state),
        share=receipt is not None and kind == 'answer',
        deadline=deadline,
    )
    written = None
    if found['role'] == 'starter' and receipt is not None and found['receipt'] is not None:
        # The receipt is written before the state is destroyed, so a failed write loses nothing.
        _write(str(receipt), found['receipt'])
        written = str(receipt)
    if not keep_state:
        _core_call(_core.handshake_discard, str(state))
    if found['role'] == 'starter':
        return HandshakeResult(
            role='starter',
            count=found['count'],
            threshold=found['threshold'],
            metric=found['metric'],
            my_size=found['my_size'],
            their_size=found['their_size'],
            receipt=written,
            receipt_sum=bool(found['metric']) and found['count'] is not None,
            agreement=_agreement(found['agreement']),
        )
    total = None if found['sum'] is None else _decimal(found['sum'], found['scale'])
    return HandshakeResult(
        role='answerer',
        count=found['count'],
        threshold=found['threshold'],
        sum=total,
        metric=found['metric'],
    )


def document(result: HandshakeOffer | HandshakeAnswer | HandshakeResult) -> str:
    """``result`` as JSON text."""
    return jsonio.dumps(result.to_dict())

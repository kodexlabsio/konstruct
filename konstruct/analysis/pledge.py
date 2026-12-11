"""Whether two lenders to the same borrower hold the same collateral, and how much each advanced
against it, learned without either lender showing the other its schedule.

The work is the Rust core's (``src/pledge/``: the keys of each asset normalised, the private set
intersection and the encrypted sum of ``src/handshake/`` over assets, the files and the signed
receipt); this module reads the schedule's columns from a CSV or Parquet file, writes the files the
core returns and describes what each step reveals.

The steps are files that travel over any channel::

    konstruct pledge offer book.csv --key vin --advanced advanced -o offer.kp   # one lender
    konstruct pledge answer offer.kp book.csv --key vin --advanced advanced     # the other
    konstruct pledge finish answer.kp --sign-key a.key -o receipt.kp            # the first again
    konstruct pledge finish receipt.kp --sign-key b.key -o receipt.kp           # the second
    konstruct pledge verify receipt.kp --public-key KEY                         # anyone
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import stat
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

from konstruct import _core
from konstruct.analysis.handshake import (
    MAX_DEADLINE,
    HandshakeError,
    _check_sizes,
    _decimal,
    _iso,
    _read_failure,
    _render,
    _scaled,
    _within,
    duration,
)
from konstruct.core import jsonio

if TYPE_CHECKING:
    from konstruct.interfaces.layout import Style

__all__ = [
    'PledgeAnswer',
    'PledgeError',
    'PledgeOffer',
    'PledgeResult',
    'PledgeRound',
    'PledgeSummary',
    'PledgeVerification',
    'Schedule',
    'ScheduleCheck',
    'answer',
    'check',
    'discard',
    'duration',
    'finish',
    'offer',
    'round_finish',
    'round_offer',
    'verify',
]

DEFAULT_STATE = 'konstruct-pledge.state'
"""Where a lender keeps its secret between steps when ``--state`` does not name a file."""
DEFAULT_PAD = 100
MAX_DEFAULT_PAD = 10_000
"""The largest bucket an answer takes from the offer when ``pad`` is not given."""
DEFAULT_MIN_OVERLAP = 1
DEFAULT_VALID_FOR = 7 * 24 * 3600
DEFAULT_DEADLINE = 3600
DEFAULT_SCALE = 2
MAX_SCALE = 12
DEFAULT_ROUND = 'pledge-round'
ROUND_INDEX = 'round.json'
"""The index of a round of checks with several lenders, in the round's directory."""
SHOWN_ROWS = 20
"""The most rows the text of a result lists; ``--json`` lists every one."""

KEY_FIELDS: dict[str, list[str]] = dict(_core.PLEDGE_KEY_FIELDS)
"""Each kind of key and the fields it is made of, in order."""
ASSET_KINDS = ('vehicle', 'invoice', 'equipment', 'other')


class PledgeError(Exception):
    """A pledge step that was refused or could not be run. ``code`` names the kind (``malformed``,
    ``invalid_point``, ``too_large``, ``deadline``, ``expired``, ``mismatch``, ``bound``,
    ``refused``, ``state``, ``io``, ``input``, ``random`` or ``source``) and the message says what
    to do."""

    def __init__(self, message: str, code: str = 'input') -> None:
        super().__init__(message)
        self.code = code


def _core_call(function: Any, *args: Any, **kwargs: Any) -> Any:
    try:
        return function(*args, **kwargs)
    except _core.HandshakeFailure as failure:
        code, message = failure.args
        raise PledgeError(message, code) from None


# The schedule


@dataclass
class Schedule:
    """A collateral schedule: a CSV, TSV or Parquet file with one row per asset."""

    file: str
    """The ``.csv``, ``.tsv`` or ``.parquet`` file."""
    keys: list[str]
    """The keys each asset is known by: a kind alone (``vin``, read from the column of that name)
    or a kind and its columns (``vin=vehicle_id``, ``invoice=debtor_id,invoice_no,face_value,issued``,
    ``equipment=make,serial_no``, ``generic=asset_tag``)."""
    advanced: str | None = None
    """The column of the amount advanced against each asset."""
    kind: str | None = None
    """The kind of every asset: ``vehicle``, ``invoice``, ``equipment`` or ``other``."""
    kind_column: str | None = None
    """The column that gives each asset's kind, for a schedule of several."""
    scale: int = DEFAULT_SCALE
    """Decimal places kept of each amount."""


def parse_key(spec: str) -> tuple[str, list[str]]:
    """The kind of key and its columns that ``spec`` names (``vin`` or ``vin=column``)."""
    kind, _, columns = spec.strip().partition('=')
    kind = kind.strip().lower()
    if kind not in KEY_FIELDS:
        raise PledgeError(f'unknown kind of key {kind!r} (expected {", ".join(KEY_FIELDS)})', 'input')
    fields = KEY_FIELDS[kind]
    names = [c.strip() for c in columns.split(',')] if columns else list(fields)
    if len(names) != len(fields) or not all(names):
        raise PledgeError(
            f'the key {kind} takes {len(fields)} column(s), {", ".join(fields)}: '
            f'--key {kind}={",".join(fields)}',
            'input',
        )
    return kind, names


def _quoted(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _specs(schedule: Schedule) -> list[tuple[str, list[str]]]:
    if not schedule.keys:
        raise PledgeError('name at least one key (--key vin, for example)', 'input')
    if not 0 <= schedule.scale <= MAX_SCALE:
        raise PledgeError(f'--scale must be between 0 and {MAX_SCALE}', 'input')
    return [parse_key(spec) for spec in schedule.keys]


def _binding(schedule: Schedule) -> str:
    """How the schedule is read, as the commitment binds it: the keys and their columns (in the
    order of their kinds, so the order they are named in does not matter), the kind of asset or
    its column, the column of the amounts and their scale."""
    return json.dumps(
        {
            'keys': sorted([kind, columns] for kind, columns in _specs(schedule)),
            'kind': schedule.kind,
            'kind_column': schedule.kind_column,
            'advanced': schedule.advanced,
            'scale': schedule.scale,
        },
        sort_keys=True,
        separators=(',', ':'),
        ensure_ascii=True,
    )


def _source(schedule: Schedule, deadline: int = DEFAULT_DEADLINE) -> tuple[bytes, str]:
    """The schedule file's bytes and their digest, read once by the core: a regular file, not a
    link, a device or a pipe."""
    suffix = Path(schedule.file).suffix.lower()
    if suffix not in ('.csv', '.tsv', '.parquet'):
        raise PledgeError(f'{schedule.file}: a schedule is a .csv, .tsv or .parquet file', 'input')
    data, digest = _core_call(_core.pledge_read, str(schedule.file), deadline=deadline)
    return data, digest


def _private_copy(folder: str, name: str, data: bytes) -> Path:
    path = Path(folder) / name
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, 'wb') as out:
        out.write(data)
    return path


def _read(schedule: Schedule, deadline: int = DEFAULT_DEADLINE) -> dict[str, Any]:
    """The columns the core needs, as text, read in one read-only query from the bytes the core
    read, so the file committed to is the file read; with ``digest`` and ``binding`` for the
    commitment."""
    import duckdb

    specs = _specs(schedule)
    binding = _binding(schedule)
    suffix = Path(schedule.file).suffix.lower()
    data, digest = _source(schedule, deadline)
    wanted: list[str] = []
    for _, columns in specs:
        wanted += [c for c in columns if c not in wanted]
    extra = [c for c in (schedule.kind_column, schedule.advanced) if c and c not in wanted]
    wanted += extra
    # Every column is read as the text the file holds, so a debtor id or an invoice number keeps
    # its leading zeros whatever type a reader would guess for it.
    reader = {
        '.csv': 'read_csv(?, all_varchar = true, header = true)',
        '.tsv': "read_csv(?, all_varchar = true, header = true, delim = '\t')",
        '.parquet': 'read_parquet(?)',
    }[suffix]
    selected = ', '.join(f'cast({_quoted(c)} as varchar)' for c in wanted)
    with tempfile.TemporaryDirectory(prefix='konstruct-pledge-') as folder:
        copy = _private_copy(folder, 'schedule' + suffix, data)
        del data
        connection = duckdb.connect(':memory:')
        try:
            found = connection.execute(f'select {selected} from {reader}', [str(copy)]).fetchall()
        except duckdb.Error as error:
            # Only the first line: the lines after it can quote a row of the file.
            reason = str(error).splitlines()[0] if str(error) else type(error).__name__
            raise PledgeError(f'cannot read {schedule.file}: {reason}', _read_failure(error)) from None
        finally:
            connection.close()
    index = {name: i for i, name in enumerate(wanted)}

    def column(name: str) -> list[str]:
        at = index[name]
        return ['' if row[at] is None else str(row[at]) for row in found]

    advanced = None
    if schedule.advanced:
        at = index[schedule.advanced]
        advanced = []
        for n, row in enumerate(found, start=1):
            try:
                advanced.append(_scaled(row[at], schedule.scale, n))
            except HandshakeError as error:
                # The value is not repeated: the message can reach an agent or a log.
                reason = (
                    f'more than an amount can carry at {schedule.scale} decimal places'
                    if 'more than' in str(error)
                    else 'not a number'
                )
                raise PledgeError(f'row {n} has an amount advanced that is {reason}', 'input') from None
    return {
        'specs': [kind for kind, _ in specs],
        'fields': [[column(c) for c in columns] for _, columns in specs],
        'rows': len(found),
        'kind': schedule.kind,
        'kinds': column(schedule.kind_column) if schedule.kind_column else None,
        'advanced': advanced,
        'digest': digest,
        'binding': binding,
    }


# Results


def _number(n: int | None) -> str:
    return '-' if n is None else f'{n:,}'


def _by_kind(n: int | None) -> str:
    return 'withheld' if n is None else f'{n:,}'


@dataclass
class Finding:
    """A row's key that was refused, or used with a warning."""

    row: int
    """The row, counting the first row of data as 1."""
    key: str | None
    """The kind of key, or None for the row's kind of asset."""
    code: str
    reason: str


@dataclass
class ScheduleCheck:
    """What a schedule holds, read locally: its assets, the keys refused with the reason, and the
    keys it names on more than one row."""

    FORMAT_VERSION: ClassVar[int] = 1

    file: str
    rows: int
    assets: int
    """Rows with at least one key to match on."""
    keyless: int
    """Rows left with no key."""
    keys: dict[str, int]
    """Keys read, by kind."""
    kinds: dict[str, int]
    """Rows by kind of asset."""
    problems: dict[str, int]
    """Findings by code (``length``, ``forbidden_letter``, ``check_digit``, ``date`` and others)."""
    refused: list[Finding]
    refused_total: int
    warnings: list[Finding]
    warnings_total: int
    duplicates: list[dict[str, Any]]
    """Keys named on more than one row: each with its ``row``, the ``first`` row that keeps it,
    and the ``key``'s kind."""
    duplicates_total: int
    advanced: str | None
    """The total advanced against the assets, as a decimal, when the schedule gives amounts."""

    @property
    def clean(self) -> bool:
        """Whether every key was read and none is named twice."""
        return not (self.refused_total or self.duplicates_total)

    def to_dict(self) -> dict[str, Any]:
        return {
            'file': self.file,
            'rows': self.rows,
            'assets': self.assets,
            'keyless': self.keyless,
            'keys': self.keys,
            'kinds': self.kinds,
            'problems': self.problems,
            'advanced': self.advanced,
            'clean': self.clean,
            'refused_total': self.refused_total,
            'refused': [f.__dict__ for f in self.refused],
            'warnings_total': self.warnings_total,
            'warnings': [f.__dict__ for f in self.warnings],
            'duplicates_total': self.duplicates_total,
            'duplicates': self.duplicates,
        }

    def lines(self) -> list[str]:
        out = [
            f'{_number(self.assets)} assets from {_number(self.rows)} rows of {self.file}; keys: '
            + (', '.join(f'{k} {_number(v)}' for k, v in self.keys.items()) or 'none')
            + '.'
        ]
        if self.advanced is not None:
            out.append(f'Advanced against them: {self.advanced}.')
        if self.keyless:
            out.append(f'{_number(self.keyless)} rows have no key to match on and are left out.')
        for title, items, total in (
            ('refused', self.refused, self.refused_total),
            ('used with a warning', self.warnings, self.warnings_total),
        ):
            if total:
                out.append(f'{_number(total)} keys {title}:')
                out += [
                    f'  row {f.row}' + (f' ({f.key})' if f.key else '') + f': {f.reason}'
                    for f in items[:SHOWN_ROWS]
                ]
                if total > SHOWN_ROWS:
                    out.append(f'  and {_number(total - SHOWN_ROWS)} more (--json lists up to 1,000)')
        if self.duplicates_total:
            out.append(
                f'{_number(self.duplicates_total)} keys are named on more than one row of this schedule '
                '(the first row keeps the key):'
            )
            out += [
                f'  row {d["row"]} repeats the {d["key"]} of row {d["first"]}'
                for d in self.duplicates[:SHOWN_ROWS]
            ]
        return out

    def text(self, style: Style | None = None) -> str:
        """The result as the CLI prints it: plain text, as ``str()`` gives, or drawn for a
        terminal with ``style``."""
        return _render('Collateral schedule', self.lines(), style)

    def __str__(self) -> str:
        return self.text()


def _check(file: str, found: dict[str, Any], scale: int) -> ScheduleCheck:
    def findings(items: list[dict[str, Any]]) -> list[Finding]:
        return [Finding(f['row'], f['key'], f['code'], f['reason']) for f in items]

    return ScheduleCheck(
        file=file,
        rows=found['rows'],
        assets=found['assets'],
        keyless=found['keyless'],
        keys=dict(found['keys']),
        kinds=dict(found['kinds']),
        problems=dict(found['problems']),
        refused=findings(found['refused']),
        refused_total=found['refused_total'],
        warnings=findings(found['warnings']),
        warnings_total=found['warnings_total'],
        duplicates=list(found['duplicates']),
        duplicates_total=found['duplicates_total'],
        advanced=None if found['advanced'] is None else _decimal(found['advanced'], scale),
    )


@dataclass
class PledgeOffer:
    """The first step: an offer file, and what it tells the other lender."""

    FORMAT_VERSION: ClassVar[int] = 1

    file: str
    state: str
    id: str
    kinds: list[str]
    keys: int
    """Keys offered, before padding."""
    points: int
    """Points in the file: the keys padded to the bucket."""
    pad: int
    min_overlap: int
    sum: bool
    reveal_matches: bool
    borrower: str | None
    facility: str | None
    expires: str
    commitment: str
    """The commitment to the schedule the offer and the receipt carry."""
    opening: str
    """What opens the commitment, with the schedule's file: keep it, and do not send it."""
    starter_key: str
    """The public key the offer names: the receipt must be signed with it."""
    schedule: ScheduleCheck
    counterparty: str | None = None

    def reveals(self) -> list[str]:
        return [
            f'The offer holds {_number(self.points)} blinded points. Each is a key hashed to a curve '
            'point and multiplied by a secret only you hold, so no VIN, invoice or serial, and no hash '
            'of one, can be read or tested from the file.',
            f'It tells the other lender: you hold between {_number(max(self.points - self.pad + 1, 1))} '
            f'and {_number(self.points)} keys, of the kinds {", ".join(self.kinds)}'
            + (f', for {self.borrower}' if self.borrower else '')
            + (f', from {self.facility}' if self.facility else '')
            + (', that you ask for its amounts advanced, encrypted for it' if self.sum else '')
            + (', and that you ask to learn which of your own assets it holds' if self.reveal_matches else '')
            + ', and the public key you will sign the receipt with.',
            'Once it is answered you learn how many of its assets share a key with yours. A lender that '
            'picks what it sends can turn that count into an answer about one asset it names, as the '
            'guide sets out.',
        ]

    def to_dict(self) -> dict[str, Any]:
        return {
            'step': 'offer',
            'file': self.file,
            'state': self.state,
            'id': self.id,
            'counterparty': self.counterparty,
            'kinds': self.kinds,
            'keys': self.keys,
            'points': self.points,
            'pad': self.pad,
            'min_overlap': self.min_overlap,
            'sum': self.sum,
            'reveal_matches': self.reveal_matches,
            'borrower': self.borrower,
            'facility': self.facility,
            'expires': self.expires,
            'commitment': self.commitment,
            'opening': self.opening,
            'starter_key': self.starter_key,
            'schedule': self.schedule.to_dict(),
            'reveals': self.reveals(),
        }

    def text(self, style: Style | None = None) -> str:
        """The result as the CLI prints it: plain text, as ``str()`` gives, or drawn for a
        terminal with ``style``."""
        lines = [
            f'Offer written to {self.file}: {_number(self.keys)} keys, padded to {_number(self.points)}.',
            *self.schedule.lines(),
            f'Your secret is in {self.state} (mode 0600): keep it until you finish, and do not send it.',
            f'Your schedule is committed to as {self.commitment}. Keep the opening {self.opening} '
            'with the schedule file to show later which schedule you used; do not send it.',
            f'The offer names your public key {self.starter_key}: the other lender countersigns only '
            'a receipt it signed, so finish with the same --sign-key.',
            f'Valid until {self.expires}. Send {self.file} to the other lender, then run '
            f'`konstruct pledge finish ANSWER --state {self.state} --sign-key KEY -o receipt.kp`.',
            '',
            'What this reveals:',
            *(f'  {line}' for line in self.reveals()),
        ]
        return _render('Pledge offer', lines, style)

    def __str__(self) -> str:
        return self.text()


@dataclass
class PledgeAnswer:
    """The second step: an answer file, and what it tells the lender that made the offer."""

    FORMAT_VERSION: ClassVar[int] = 1

    file: str
    state: str
    offer: str
    kinds: list[str]
    """The kinds of key compared on: yours of the kinds the offer holds too."""
    assets: int
    """Assets sent, before padding."""
    padded: int
    pad: int
    min_overlap: int
    sum: bool
    """Whether your amounts advanced were sent, encrypted for you."""
    reveal_matches: bool
    """Whether you consented to the other lender learning which of its assets you hold."""
    offer_reveal: bool
    offer_size: int
    borrower: str | None
    their_facility: str | None
    facility: str | None
    expires: str
    commitment: str
    opening: str
    starter_key: str
    """The public key the offer names, which must have signed the receipt this lender
    countersigns."""
    schedule: ScheduleCheck

    def reveals(self) -> list[str]:
        lines = [
            f'The answer holds your {_number(self.padded)} assets as groups of blinded points, one per kind '
            f'of key ({", ".join(self.kinds)}), and their {_number(self.offer_size)} points blinded again. '
            'None can be read or tested against a guess.',
            f'It tells them: you hold between {_number(max(self.padded - self.pad + 1, 1))} and '
            f'{_number(self.padded)} assets, and, once they finish, how many of them share a key with '
            'their schedule and of which kinds.',
        ]
        if self.sum:
            lines.append(
                'Each asset carries its amount advanced, encrypted under a key only you hold. They add the '
                'shared ones and cannot open any; you read the total from their receipt. Do not tell them '
                'the total if they could have chosen a subset of one asset.'
            )
        if self.reveal_matches:
            lines.append(
                "You returned their points in their offer's order, so they learn which of their own "
                'assets you hold. You learn nothing more about theirs.'
            )
        elif self.offer_reveal:
            lines.append(
                'They asked to learn which of their assets you hold, and you did not consent '
                '(--reveal-matches): they learn only the count.'
            )
        return lines

    def to_dict(self) -> dict[str, Any]:
        return {
            'step': 'answer',
            'file': self.file,
            'state': self.state,
            'offer': self.offer,
            'kinds': self.kinds,
            'assets': self.assets,
            'padded': self.padded,
            'pad': self.pad,
            'min_overlap': self.min_overlap,
            'sum': self.sum,
            'reveal_matches': self.reveal_matches,
            'offer_reveal': self.offer_reveal,
            'offer_size': self.offer_size,
            'borrower': self.borrower,
            'their_facility': self.their_facility,
            'facility': self.facility,
            'expires': self.expires,
            'commitment': self.commitment,
            'opening': self.opening,
            'starter_key': self.starter_key,
            'schedule': self.schedule.to_dict(),
            'reveals': self.reveals(),
        }

    def text(self, style: Style | None = None) -> str:
        """The result as the CLI prints it: plain text, as ``str()`` gives, or drawn for a
        terminal with ``style``."""
        lines = [
            f'Answer written to {self.file}: {_number(self.assets)} assets, padded to {_number(self.padded)}.',
            *self.schedule.lines(),
            f'You learned: they offered {_number(self.offer_size)} keys or fewer'
            + (f' for {self.borrower}' if self.borrower else '')
            + (f' from {self.their_facility}' if self.their_facility else '')
            + '.',
            f'Your secret is in {self.state} (mode 0600). Keep it: finishing with their receipt needs it.',
            f'The offer names key {self.starter_key} for their signature: a receipt signed by any other '
            'key is refused. Check that it is theirs.',
            f'Your schedule is committed to as {self.commitment}. Keep the opening {self.opening} '
            'with the schedule file; do not send it.',
            f'Send {self.file} back. The offer was valid until {self.expires}.',
            '',
            'What this reveals:',
            *(f'  {line}' for line in self.reveals()),
        ]
        return _render('Pledge answer', lines, style)

    def __str__(self) -> str:
        return self.text()


@dataclass
class PledgeResult:
    """The last step: what one lender learned."""

    FORMAT_VERSION: ClassVar[int] = 1

    role: str
    """``starter`` after an answer, ``answerer`` after a receipt."""
    count: int | None
    """The answerer's assets that share at least one key with the starter's schedule, or None
    when fewer than ``threshold`` and so withheld."""
    threshold: int
    by_kind: dict[str, int | None] = field(default_factory=dict)
    """Of the shared assets, how many share a key of each kind; an asset can count under several.
    A kind whose count is below ``threshold`` is None: withheld, as the total is."""
    exposure: str | None = None
    """What this lender advanced against its shared assets, as a decimal: for the answerer from the
    receipt's encrypted sum, for the starter from its own rows when both consented to reveal
    matches."""
    shared_rows: list[dict[str, Any]] | None = None
    """With both lenders' consent, the starter's own shared rows, each with its ``row`` and the
    ``kinds`` of key it shares."""
    reveal_matches: bool = False
    """Whether both lenders consented to the starter learning which of its own assets are shared."""
    starter_count: int | None = None
    """With that consent, how many of the starter's assets are shared."""
    receipt: str | None = None
    """The receipt written: signed by the starter, or countersigned by the answerer."""
    receipt_id: str | None = None
    public_key: str | None = None
    """The key this lender signed the receipt with."""
    starter_key: str | None = None
    """The key the starter signed the receipt with, as the answerer read it."""
    their_assets: int | None = None
    my_points: int | None = None
    kinds: list[str] = field(default_factory=list)
    sum_sent: bool = False
    reveal_asked: bool = False
    counterparty: str | None = None

    def reveals(self) -> list[str]:
        if self.role == 'starter':
            if self.receipt is None:
                return ['Nothing was sent: the other lender learns nothing from this step.']
            if self.count is None:
                return ['The receipt says only that the overlap was below the minimum.']
            return [
                'The receipt tells them how many of their assets are shared and of which kinds'
                + (
                    ', and carries the total they advanced against them, encrypted for them'
                    if self.sum_sent
                    else ''
                )
                + (', and how many of your assets are shared' if self.reveal_matches else '')
                + '. It holds no VIN, invoice or serial.'
            ]
        if self.receipt:
            return [
                'The countersigned receipt holds the same facts as theirs, with your signature added. '
                'It does not hold your total.'
            ]
        return ['Nothing is sent: this step only reads.']

    def to_dict(self) -> dict[str, Any]:
        return {
            'step': 'finish',
            'role': self.role,
            'counterparty': self.counterparty,
            'count': self.count,
            'withheld': self.count is None,
            'threshold': self.threshold,
            'by_kind': self.by_kind,
            'kinds': self.kinds,
            'exposure': self.exposure,
            'reveal_matches': self.reveal_matches,
            'reveal_asked': self.reveal_asked,
            'starter_count': self.starter_count,
            'shared_rows': self.shared_rows,
            'their_assets': self.their_assets,
            'my_points': self.my_points,
            'receipt': self.receipt,
            'receipt_id': self.receipt_id,
            'public_key': self.public_key,
            'starter_key': self.starter_key,
            'reveals': self.reveals(),
        }

    def lines(self) -> list[str]:
        whose = 'their' if self.role == 'starter' else 'your'
        other = 'your' if self.role == 'starter' else 'their'
        out: list[str] = []
        if self.count is None:
            out.append(f'Fewer than {self.threshold} shared assets: the count is withheld.')
        else:
            kinds = ', '.join(f'{k} {_by_kind(v)}' for k, v in self.by_kind.items())
            out.append(
                f'{_number(self.count)} of {whose} assets share a key with {other} schedule'
                + (f' (by kind of key: {kinds})' if kinds else '')
                + '.'
            )
        if self.role == 'answerer' and self.exposure is not None:
            out.append(f'You advanced {self.exposure} against them.')
        if self.shared_rows is not None:
            rows = ', '.join(str(r['row']) for r in self.shared_rows[:SHOWN_ROWS])
            more = len(self.shared_rows) - SHOWN_ROWS
            out.append(
                f'{_number(len(self.shared_rows))} of your rows are shared'
                + (f', and you advanced {self.exposure} against them' if self.exposure is not None else '')
                + (f': rows {rows}' if rows else '')
                + (f' and {_number(more)} more (--json lists every one)' if more > 0 else '')
                + '.'
            )
        elif self.role == 'starter' and self.reveal_asked and self.count is not None:
            out.append('They did not consent to reveal matches: you learn only the count.')
        if self.role == 'answerer' and self.starter_count is not None:
            out.append(f'{_number(self.starter_count)} of their assets are shared, as they count them.')
        if self.role == 'answerer' and self.starter_key:
            out.append(
                f'The receipt is signed by key {self.starter_key}. Check that it is theirs before relying '
                'on it.'
            )
        if self.receipt:
            signer = f', signed by key {self.public_key}' if self.public_key else ''
            out.append(f'Receipt written to {self.receipt}{signer}.')
        return out

    def text(self, style: Style | None = None) -> str:
        """The result as the CLI prints it: plain text, as ``str()`` gives, or drawn for a
        terminal with ``style``."""
        lines = [*self.lines(), '', 'What this reveals:', *(f'  {line}' for line in self.reveals())]
        return _render('Pledge result', lines, style)

    def __str__(self) -> str:
        return self.text()


@dataclass
class PledgeVerification:
    """A receipt checked without either schedule."""

    FORMAT_VERSION: ClassVar[int] = 1

    file: str
    ok: bool
    """Whether every check holds."""
    checks: list[dict[str, Any]]
    """Each check with its ``name``, ``ok`` and ``message``."""
    receipt: dict[str, Any] | None
    """What the receipt says: its id, the borrower and facilities, the count and the counts by kind
    of key, the consent to reveal matches, the commitments and the signers."""

    def to_dict(self) -> dict[str, Any]:
        return {'file': self.file, 'ok': self.ok, 'checks': self.checks, 'receipt': self.receipt}

    def text(self, style: Style | None = None) -> str:
        """The result as the CLI prints it: plain text, as ``str()`` gives, or drawn for a
        terminal with ``style``."""
        lines = [f'{self.file}: ' + ('the receipt holds.' if self.ok else 'the receipt does not hold.')]
        lines += [f'  {"ok  " if c["ok"] else "FAIL"} {c["name"]}: {c["message"]}' for c in self.checks]
        r = self.receipt
        if r:
            count = 'withheld' if r['withheld'] else _number(r['count'])
            lines += [
                '',
                f'Borrower: {r["borrower"] or "not named"}; facilities: {r["starter_facility"] or "not named"} '
                f'(starter) and {r["answerer_facility"] or "not named"} (answerer).',
                f'Made {_iso(r["created"])}. Shared assets of the answerer: {count}'
                + (
                    ' (' + ', '.join(f'{k} {_by_kind(v)}' for k, v in r['by_kind'].items()) + ')'
                    if r['by_kind']
                    else ''
                )
                + '.',
            ]
            if r['reveal_matches']:
                lines.append(
                    f'Both consented to reveal matches; shared assets of the starter: {_number(r["starter_count"])}.'
                )
        return _render('Pledge receipt', lines, style)

    def __str__(self) -> str:
        return self.text()


# The steps


def _write(path: str, text: str) -> None:
    try:
        _core.write_text(Path(path), text)
    except OSError as error:
        raise PledgeError(f'cannot write {path}: {error.strerror or error}', 'io') from error


def _discard(state: str) -> None:
    with contextlib.suppress(Exception):
        _core.handshake_discard(state)


def _sizes(pad: int | None, min_overlap: int, deadline: int, valid_for: int | None = None) -> None:
    try:
        _check_sizes(pad, min_overlap, deadline, valid_for)
    except HandshakeError as error:
        raise PledgeError(str(error), 'input') from None


def _seed(key: str | Path | None) -> bytes | None:
    if key is None:
        return None
    from konstruct.analysis.proofs import ProofError, read_key

    try:
        return read_key(Path(key))
    except ProofError as error:
        raise PledgeError(str(error), 'input') from None


def check(schedule: Schedule) -> ScheduleCheck:
    """Read a schedule as a pledge check would, and report its assets, the keys refused with the
    reason (a VIN of the wrong length or with I, O or Q, an invoice date written day first) and the
    keys it names on more than one row. Nothing is written or sent.

    Raises:
        PledgeError: The file or a column cannot be read.
    """
    found = _read(schedule)
    for name in ('digest', 'binding'):
        found.pop(name)
    result = _core_call(
        _core.pledge_check, found.pop('specs'), found.pop('fields'), found.pop('rows'), **found
    )
    return _check(schedule.file, result, schedule.scale)


def offer(
    schedule: Schedule,
    *,
    sign_key: str | Path,
    output: str | Path = 'offer.kp',
    state: str | Path = DEFAULT_STATE,
    borrower: str | None = None,
    facility: str | None = None,
    sum: bool = True,
    reveal_matches: bool = False,
    pad: int = DEFAULT_PAD,
    min_overlap: int = DEFAULT_MIN_OVERLAP,
    valid_for: int = DEFAULT_VALID_FOR,
    deadline: int = DEFAULT_DEADLINE,
    counterparty: str | None = None,
) -> PledgeOffer:
    """Make an offer: every key of the schedule, blinded by a secret, in a file to send to the
    other lender, and the state file that keeps the secret.

    Args:
        schedule: The collateral schedule and its key columns.
        sign_key: The file of the ed25519 key the receipt will be signed with. The offer names its
            public key, and the other lender countersigns only a receipt that key signed; finish
            with the same key.
        output: The offer file to write.
        state: The file that keeps the secret until the check finishes (created new, mode 0600).
        borrower: The borrower's name as both lenders know it; it is written into the receipt.
        facility: This lender's facility, written into the receipt.
        sum: Ask the other lender for its amounts advanced, encrypted so that only it reads the total.
        reveal_matches: Ask to learn which of this lender's own assets the other holds; the other
            lender must consent with the same option.
        pad: Round the number of keys up to a multiple of this, so the exact size is not shown.
        min_overlap: The fewest shared assets shown; fewer are withheld. One is allowed.
        valid_for: Seconds the offer can be answered for.
        deadline: Seconds a step may take.
        counterparty: Who the offer is for, recorded in the result.

    Raises:
        PledgeError: The schedule cannot be read, or the core refused the request.
    """
    _sizes(pad, min_overlap, deadline, valid_for)
    seed = _seed(sign_key)
    if seed is None:
        raise PledgeError('an offer names the key its receipt is signed with: --sign-key KEY', 'input')
    found = _read(schedule, deadline)
    state_path = str(state)
    result = _core_call(
        _core.pledge_offer,
        found.pop('digest'),
        found.pop('binding'),
        found.pop('specs'),
        found.pop('fields'),
        found.pop('rows'),
        state_path=state_path,
        seed=seed,
        borrower=borrower,
        facility=facility,
        sum=sum,
        reveal=reveal_matches,
        scale=schedule.scale,
        pad=pad,
        min_overlap=min_overlap,
        valid_for=valid_for,
        deadline=deadline,
        **found,
    )
    try:
        _write(str(output), result['offer'])
    except PledgeError:
        _discard(state_path)
        raise
    return PledgeOffer(
        file=str(output),
        state=state_path,
        id=result['id'],
        kinds=[parse_key(k)[0] for k in schedule.keys],
        keys=result['keys'],
        points=result['points'],
        pad=pad,
        min_overlap=min_overlap,
        sum=sum,
        reveal_matches=reveal_matches,
        borrower=borrower,
        facility=facility,
        expires=_iso(result['expires']),
        commitment=result['commitment'],
        opening=result['opening'],
        starter_key=result['starter_key'],
        schedule=_check(schedule.file, result['schedule'], schedule.scale),
        counterparty=counterparty,
    )


def answer(
    offer: str | Path,
    schedule: Schedule,
    *,
    output: str | Path = 'answer.kp',
    state: str | Path = DEFAULT_STATE,
    facility: str | None = None,
    no_sum: bool = False,
    reveal_matches: bool = False,
    pad: int | None = None,
    min_overlap: int = DEFAULT_MIN_OVERLAP,
    deadline: int = DEFAULT_DEADLINE,
) -> PledgeAnswer:
    """Answer an offer: this lender's assets, each a group of blinded keys with its amount advanced
    encrypted for this lender, and the offer's points blinded again.

    Args:
        offer: The offer file received.
        schedule: This lender's schedule; its keys of the kinds the offer holds are compared.
        output: The answer file to write.
        state: The file that keeps the secret until the receipt comes (created new, mode 0600).
        facility: This lender's facility, written into the receipt.
        no_sum: Send no amounts, even if the offer asks for them.
        reveal_matches: Consent to the other lender learning which of its own assets this lender
            holds. Refused when the offer does not ask.
        pad: Round the number of assets up to a multiple of this (default: the offer's, but never
            below this lender's own default or above ``MAX_DEFAULT_PAD``, so an offer cannot set a
            bucket that shows the size exactly or one too large to send).
        min_overlap: The fewest shared assets this lender lets be shown.
        deadline: Seconds a step may take.

    Raises:
        PledgeError: The offer is expired, too small, hostile or disagrees with the request, or the
            schedule cannot be read.
    """
    _sizes(pad, min_overlap, deadline)
    header = _core_call(_core.pledge_peek, str(offer), deadline=deadline)
    pad = pad or max(DEFAULT_PAD, min(header['pad'], MAX_DEFAULT_PAD))
    found = _read(schedule, deadline)
    state_path = str(state)
    send = not no_sum and schedule.advanced is not None
    result = _core_call(
        _core.pledge_answer,
        str(offer),
        found.pop('digest'),
        found.pop('binding'),
        found.pop('specs'),
        found.pop('fields'),
        found.pop('rows'),
        state_path=state_path,
        facility=facility,
        reveal=reveal_matches,
        scale=schedule.scale if send else None,
        pad=pad,
        min_overlap=min_overlap,
        deadline=deadline,
        **found,
    )
    try:
        _write(str(output), result['answer'])
    except PledgeError:
        _discard(state_path)
        raise
    return PledgeAnswer(
        file=str(output),
        state=state_path,
        offer=result['offer_id'],
        kinds=list(result['kinds']),
        assets=result['assets'],
        padded=result['padded'],
        pad=pad,
        min_overlap=min_overlap,
        sum=result['sum'],
        reveal_matches=result['reveal_matches'],
        offer_reveal=result['offer_reveal'],
        offer_size=result['offer_size'],
        borrower=result['borrower'],
        their_facility=result['starter_facility'],
        facility=facility,
        expires=_iso(result['expires']),
        commitment=result['commitment'],
        opening=result['opening'],
        starter_key=header['starter_key'],
        schedule=_check(schedule.file, result['schedule'], schedule.scale),
    )


def finish(
    file: str | Path,
    *,
    state: str | Path = DEFAULT_STATE,
    receipt: str | Path | None = None,
    sign_key: str | Path | None = None,
    deadline: int = DEFAULT_DEADLINE,
) -> PledgeResult:
    """Finish with an answer (the lender that made the offer) or a receipt (the lender that
    answered), and delete the state file.

    With an answer, ``receipt`` names the receipt to write and ``sign_key`` the file of the ed25519
    key to sign it with; both are needed for a receipt. With a receipt, the starter's signature and
    every fact it states are checked against what this lender sent, its encrypted total is read, and
    with ``receipt`` and ``sign_key`` it is written again countersigned.

    Raises:
        PledgeError: The file is hostile, altered, expired or for another check, or the state is
            missing.
    """
    try:
        _within('--deadline', deadline, 1, MAX_DEADLINE)
    except HandshakeError as error:
        raise PledgeError(str(error), 'input') from None
    if receipt is not None and sign_key is None:
        raise PledgeError('a receipt is signed: name your signing key with --sign-key', 'input')
    seed = _seed(sign_key) if receipt is not None else None
    found = _core_call(_core.pledge_finish, str(file), str(state), seed=seed, deadline=deadline)
    written = None
    if receipt is not None and found['receipt'] is not None:
        # The receipt is written before the state is destroyed, so a failed write loses nothing.
        _write(str(receipt), found['receipt'])
        written = str(receipt)
    _core_call(_core.handshake_discard, str(state))
    exposure = None if found['exposure'] is None else _decimal(found['exposure'], found['scale'])
    if found['role'] == 'starter':
        return PledgeResult(
            role='starter',
            count=found['count'],
            threshold=found['threshold'],
            by_kind=dict(found['by_kind']),
            exposure=exposure,
            shared_rows=found['shared'],
            reveal_matches=found['reveal_given'],
            reveal_asked=found['reveal_asked'],
            starter_count=None if found['shared'] is None else len(found['shared']),
            receipt=written,
            receipt_id=found['receipt_id'],
            public_key=found['public_key'] if written else None,
            their_assets=found['their_assets'],
            my_points=found['my_points'],
            kinds=list(found['kinds']),
            sum_sent=found['sum_sent'],
        )
    public = None
    if written and seed is not None:
        public = _core_call(_core.pledge_verify, written)['receipt']['signatures'][-1]['public_key']
    return PledgeResult(
        role='answerer',
        count=found['count'],
        threshold=found['threshold'],
        by_kind=dict(found['by_kind']),
        exposure=exposure,
        reveal_matches=found['reveal_given'],
        starter_count=found['starter_count'],
        receipt=written,
        receipt_id=found['receipt_id'],
        public_key=public,
        starter_key=found['starter_key'],
        sum_sent=found['sum_sent'],
    )


def discard(state: str | Path = DEFAULT_STATE) -> None:
    """Erase a state file without finishing: the answerer's, when no receipt will come.

    Raises:
        PledgeError: The state cannot be erased.
    """
    _core_call(_core.handshake_discard, str(state))


def verify(
    receipt: str | Path,
    *,
    starter_key: str | None = None,
    answerer_key: str | None = None,
    schedule: Schedule | None = None,
    opening: str | None = None,
    allow_key_file: bool = False,
) -> PledgeVerification:
    """Check a receipt without either schedule: that its id is the digest of what it says, that
    the starter signed it with the key its offer named (and, when countersigned, that the answerer
    signed it), that the two commitments differ, and that ``starter_key`` and ``answerer_key`` each
    signed as that role. With ``schedule`` and its ``opening``, also check that the schedule file,
    read with the same keys, columns, kind and scale, is the one a lender committed to.

    Raises:
        PledgeError: A public key, the schedule or the opening cannot be read.
    """
    from konstruct.analysis.proofs import ProofError, public_key_text

    try:
        starter, answerer = (
            None if key is None else public_key_text(key, allow_file=allow_key_file)
            for key in (starter_key, answerer_key)
        )
    except ProofError as error:
        raise PledgeError(str(error), 'input') from None
    if (schedule is None) != (opening is None):
        raise PledgeError('--schedule and --opening go together', 'input')
    found = _core_call(_core.pledge_verify, str(receipt), starter_key=starter, answerer_key=answerer)
    checks = list(found['checks'])
    if schedule is not None and opening is not None and found['receipt'] is not None:
        r = found['receipt']
        binding = _binding(schedule)
        _, digest = _source(schedule)
        sides = [
            role
            for role in ('starter', 'answerer')
            if _core_call(
                _core.pledge_opens, r[f'{role}_commitment'], opening, role, r['offer'], digest, binding
            )
        ]
        checks.append(
            {
                'name': 'schedule',
                'ok': bool(sides),
                'message': f'{schedule.file}, read as given, is the schedule the {" and the ".join(sides)} '
                'committed to'
                if sides
                else f'{schedule.file} with this opening, read with these keys, columns, kind and scale, '
                'is not the schedule either lender committed to',
            }
        )
    return PledgeVerification(
        file=str(receipt),
        ok=all(c['ok'] for c in checks),
        checks=checks,
        receipt=found['receipt'],
    )


# Several lenders


SLUG = re.compile(r'[a-z0-9-]+')
"""What a lender's name becomes in the round's file names."""


def _slug(name: str) -> str:
    slug = re.sub(r'[^a-z0-9]+', '-', name.lower()).strip('-')
    if not slug:
        raise PledgeError(f'{name!r} is not a name a file can be called by', 'input')
    return slug


def _private_json(path: Path, data: dict[str, Any]) -> None:
    """Writes a file of a round readable by its owner alone (the index holds the openings): to a
    new file created without following a link, then put in place whole, so a link at ``path`` is
    replaced, not written through."""
    temporary = path.with_name(f'.{path.name}.{os.getpid()}.{os.urandom(6).hex()}.tmp')
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(descriptor, 'w', encoding='utf-8') as out:
            out.write(json.dumps(data, indent=2) + '\n')
            out.flush()
            os.fsync(out.fileno())
        temporary.replace(path)
    except BaseException:
        with contextlib.suppress(OSError):
            temporary.unlink()
        raise


def _round_folder(folder: Path) -> None:
    """Refuses a round's directory that is a link or that others can write to: they could put a
    link where a state, a receipt or the index is written."""
    try:
        found = os.lstat(folder)
    except OSError as error:
        raise PledgeError(f'cannot use {folder}: {error.strerror or error}', 'io') from None
    if not stat.S_ISDIR(found.st_mode):
        raise PledgeError(f'{folder} is not a directory (a link is not followed)', 'state')
    if found.st_mode & 0o022:
        raise PledgeError(
            f'{folder} can be written by others; run chmod go-w on it, or name another directory',
            'state',
        )


@dataclass
class PledgeRound:
    """Offers to several lenders at once, one pair at a time, in one directory."""

    FORMAT_VERSION: ClassVar[int] = 1

    directory: str
    offers: list[PledgeOffer]

    def to_dict(self) -> dict[str, Any]:
        return {'directory': self.directory, 'offers': [o.to_dict() for o in self.offers]}

    def text(self, style: Style | None = None) -> str:
        """The result as the CLI prints it: plain text, as ``str()`` gives, or drawn for a
        terminal with ``style``."""
        lines = [
            f'{len(self.offers)} offers written to {self.directory}, each with its own secret:',
            *(
                f'  {o.counterparty}: send {o.file}; their answer goes beside it as '
                f'{Path(o.file).name.replace(".offer.kp", ".answer.kp")}'
                for o in self.offers
            ),
            *self.offers[0].schedule.lines(),
            'Then run `konstruct pledge finish --round '
            + self.directory
            + ' --sign-key KEY` for every answer '
            'that has come back.',
        ]
        return _render('Pledge round', lines, style)

    def __str__(self) -> str:
        return self.text()


def round_offer(
    schedule: Schedule,
    counterparties: list[str],
    *,
    sign_key: str | Path,
    directory: str | Path = DEFAULT_ROUND,
    **options: Any,
) -> PledgeRound:
    """Make one offer for each of several lenders, each with its own secret, in ``directory``:
    ``NAME.offer.kp`` to send, ``NAME.state`` to keep, and ``round.json``, the index (mode 0600).
    Each lender's answer is expected beside its offer as ``NAME.answer.kp``. Every offer names the
    public key of ``sign_key``, which ``round_finish`` signs the receipts with. The directory is
    created readable by its owner alone, and one that others can write to is refused.

    Raises:
        PledgeError: A round is pending in the directory, two names are alike, or an offer fails.
    """
    if not counterparties:
        raise PledgeError('name each lender to check with: --counterparty NAME', 'input')
    slugs = [_slug(n) for n in counterparties]
    if len(set(slugs)) != len(slugs):
        raise PledgeError('two counterparties have the same name once written as a file name', 'input')
    folder = Path(directory)
    if not folder.exists():
        folder.mkdir(mode=0o700, parents=True)
    _round_folder(folder)
    index = folder / ROUND_INDEX
    if index.exists():
        raise PledgeError(
            f'{index} exists: a round is pending there; finish it, or name another directory', 'state'
        )
    made: list[PledgeOffer] = []
    try:
        for name, slug in zip(counterparties, slugs, strict=True):
            made.append(
                offer(
                    schedule,
                    sign_key=sign_key,
                    output=folder / f'{slug}.offer.kp',
                    state=folder / f'{slug}.state',
                    counterparty=name,
                    **options,
                )
            )
    except PledgeError:
        for done in made:
            _discard(done.state)
        raise
    _private_json(
        index,
        {
            'format': 'konstruct-pledge-round',
            'format_version': 1,
            'schedule': schedule.file,
            'counterparties': [
                {
                    'name': o.counterparty,
                    'slug': slug,
                    'offer': o.id,
                    'commitment': o.commitment,
                    'opening': o.opening,
                    'expires': o.expires,
                    'result': None,
                }
                for o, slug in zip(made, slugs, strict=True)
            ],
        },
    )
    return PledgeRound(directory=str(folder), offers=made)


@dataclass
class PledgeSummary:
    """A round with several lenders: what each pair found, and the starter's rows across them."""

    FORMAT_VERSION: ClassVar[int] = 1

    directory: str
    results: list[dict[str, Any]]
    """Each lender with its ``status`` (``finished``, ``pending`` or ``failed``) and, once
    finished, its result as :class:`PledgeResult` gives it."""
    shared_rows: dict[int, list[str]] | None
    """With every finished lender's consent, each of the starter's shared rows and the lenders it
    is shared with."""
    largest: int
    """The largest count any one lender reported. With a single kind of key each shared asset of a
    lender matches one of the starter's, so the starter has at least this many assets pledged
    elsewhere; ``shared_rows`` gives the exact number when every lender consented."""

    def to_dict(self) -> dict[str, Any]:
        return {
            'directory': self.directory,
            'results': self.results,
            'shared_rows': None
            if self.shared_rows is None
            else [{'row': r, 'lenders': ls} for r, ls in sorted(self.shared_rows.items())],
            'largest': self.largest,
        }

    def text(self, style: Style | None = None) -> str:
        """The result as the CLI prints it: plain text, as ``str()`` gives, or drawn for a
        terminal with ``style``."""
        lines: list[str] = []
        for r in self.results:
            if r['status'] != 'finished':
                lines.append(
                    f'{r["name"]}: {r["status"]}' + (f' ({r["message"]})' if r.get('message') else '')
                )
                continue
            result = r['result']
            count = 'withheld' if result['count'] is None else f'{result["count"]:,} of their assets shared'
            mine = (
                f', {result["starter_count"]:,} of your rows'
                if result.get('starter_count') is not None
                else ''
            )
            lines.append(
                f'{r["name"]}: {count}{mine}' + (f'; receipt {r["receipt"]}' if r.get('receipt') else '')
            )
        if self.shared_rows is not None:
            many = sorted(row for row, lenders in self.shared_rows.items() if len(lenders) > 1)
            lines.append(
                f'{len(self.shared_rows):,} of your rows are pledged to at least one of these lenders'
                + (
                    f', {len(many):,} to more than one (rows {", ".join(map(str, many[:SHOWN_ROWS]))})'
                    if many
                    else ''
                )
                + '.'
            )
        else:
            lines.append(
                f'The largest overlap with one lender is {self.largest:,} assets. Without every '
                "lender's consent to reveal matches, the rows cannot be joined across lenders."
            )
        return _render('Pledge round summary', lines, style)

    def __str__(self) -> str:
        return self.text()


def round_finish(
    directory: str | Path = DEFAULT_ROUND,
    *,
    sign_key: str | Path,
    deadline: int = DEFAULT_DEADLINE,
) -> PledgeSummary:
    """Finish every answer that has come back in a round's directory, writing and signing each
    receipt (``NAME.receipt.kp``) with ``sign_key``, and summarise the round across lenders in
    ``summary.json``. A lender whose answer has not come is left pending, to finish later.

    Raises:
        PledgeError: The directory holds no round.
    """
    folder = Path(directory)
    _round_folder(folder)
    index = folder / ROUND_INDEX
    try:
        descriptor = os.open(index, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(descriptor, encoding='utf-8') as source:
            data = json.loads(source.read())
    except (OSError, ValueError) as error:
        raise PledgeError(f'{index} is not a round to finish: {error}', 'state') from None
    entries = data.get('counterparties') if isinstance(data, dict) else None
    if (
        not isinstance(data, dict)
        or data.get('format') != 'konstruct-pledge-round'
        or not isinstance(entries, list)
        or not all(
            isinstance(e, dict)
            and isinstance(e.get('slug'), str)
            and SLUG.fullmatch(e['slug'])
            and isinstance(e.get('name'), str)
            for e in entries
        )
    ):
        raise PledgeError(
            f'{index} is not a pledge round: each lender needs a name and a slug of a-z, 0-9 and -',
            'state',
        )
    results: list[dict[str, Any]] = []
    for entry in entries:
        slug = entry['slug']
        answer_path = folder / f'{slug}.answer.kp'
        if entry.get('result') is None and answer_path.exists():
            receipt_path = folder / f'{slug}.receipt.kp'
            try:
                done = finish(
                    answer_path,
                    state=folder / f'{slug}.state',
                    receipt=receipt_path,
                    sign_key=sign_key,
                    deadline=deadline,
                )
            except PledgeError as error:
                results.append({'name': entry['name'], 'status': 'failed', 'message': str(error)})
                continue
            done.counterparty = entry['name']
            entry['result'] = done.to_dict()
            entry['receipt'] = str(receipt_path)
        if entry.get('result') is None:
            results.append(
                {'name': entry['name'], 'status': 'pending', 'message': f'no {answer_path.name} yet'}
            )
        else:
            results.append(
                {
                    'name': entry['name'],
                    'status': 'finished',
                    'result': entry['result'],
                    'receipt': entry.get('receipt'),
                }
            )
    _private_json(index, data)
    finished = [r['result'] for r in results if r['status'] == 'finished']
    revealed = finished and all(r['shared_rows'] is not None for r in finished)
    shared: dict[int, list[str]] | None = None
    if revealed:
        shared = {}
        for r in finished:
            for row in r['shared_rows']:
                shared.setdefault(row['row'], []).append(r['counterparty'])
    largest = max((r['count'] or 0 for r in finished), default=0)
    summary = PledgeSummary(directory=str(folder), results=results, shared_rows=shared, largest=largest)
    _private_json(folder / 'summary.json', summary.to_dict())
    return summary


def document(result: Any) -> str:
    """``result`` as JSON text."""
    return jsonio.dumps(result.to_dict())

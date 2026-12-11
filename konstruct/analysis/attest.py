"""A period of Konstruct's agent runs gathered into one signed ledger that anyone can verify, and
sample without the rows, SQL, questions or patches of the runs.

Every run of ``konstruct ask``, ``konstruct crew`` and ``konstruct agent`` writes a run record to
``konstruct-out/runs/`` (:func:`record_run`): its receipt with secrets taken out, the kind of run,
when it was issued, the part of the receipt its measures are computed from, and a digest of those.
``konstruct attest build`` reads the records of a period and writes a ledger: each run's measures
(the numbers it stated, those traced to a query Konstruct computed, those the answer guard refused,
the claims the Auditor passed and struck, the definitions it cited with their digests then, and the
money at stake), a Merkle sum tree over the runs, the period's totals and rates, every file found
and every file left out with its reason, and the definitions that changed since a run relied on
them. The ledger is signed with ed25519 by a key the user supplies.

``konstruct attest verify`` checks a ledger without the records (its form, counts, totals, root,
time of making, drift, id and signature) or, with them, every leaf and measure again and every
file found. ``konstruct attest sample`` draws runs by money at stake or uniformly, from the root and
a seed the sampler chooses after it receives the signed ledger, and writes each with its record's
measured part (the numbers it stated and the cells they were computed from) and its path to the
root, so a third party checks the sampled runs against the signed ledger with nothing else.

The work is the Rust core's (``src/attest/``); this module finds the files, computes the project's
definitions' digests now, writes what the core returns and describes it.
"""

from __future__ import annotations

import datetime as dt
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

from konstruct import _core
from konstruct.core import jsonio

if TYPE_CHECKING:
    from konstruct.interfaces.layout import Style
    from konstruct.interfaces.project import Project

__all__ = [
    'KINDS',
    'RUNS',
    'AttestError',
    'AttestLedger',
    'AttestSample',
    'AttestVerification',
    'build',
    'facts_now',
    'record_run',
    'sample',
    'verify',
]

RUNS = 'runs'
"""The folder of ``konstruct-out`` that holds the run records."""
KINDS = ('ask', 'crew', 'agent')
"""The commands that write a run record."""
DEFAULT_DEADLINE = 3600
MCP_DEADLINE = 120
"""How long a call of the MCP server may read for, in seconds."""
SELECTIONS = ('value', 'uniform')
REASONS = {
    'unreadable': 'could not be read',
    'link': 'a link, or a file another name leads to, which is not followed',
    'not_regular': 'not a regular file',
    'too_large': 'larger than a run record may be',
    'malformed': 'not a run record Konstruct wrote, or changed since it was written',
    'duplicate': 'the same record as another file found',
    'late': 'issued after the ledger was made, while its files were read',
}
"""What each code a ledger gives for a file it left out means."""
SHOWN = 10
"""The most files left out, drifted definitions or sampled runs the text lists; ``--json`` lists
every one."""


class AttestError(Exception):
    """A ledger or sample that could not be built, read or written. ``code`` names the kind
    (``malformed``, ``too_large``, ``deadline``, ``mismatch``, ``io``, ``input``) and the message
    says what to do."""

    def __init__(self, message: str, code: str = 'input') -> None:
        super().__init__(message)
        self.code = code


def _core_call(function: Any, *args: Any, **kwargs: Any) -> Any:
    try:
        return function(*args, **kwargs)
    except _core.HandshakeFailure as failure:
        code, message = failure.args
        if code == 'deadline':
            message = 'reading the files ran past the deadline; give a longer --deadline'
        raise AttestError(message, code) from None


# Run records


def _scrubbed(value: Any, scrub: Callable[[str], str]) -> Any:
    """``value`` with ``scrub`` applied to each text and key of it, so what it takes out can never
    cut through the JSON around it."""
    if isinstance(value, str):
        return scrub(value)
    if isinstance(value, Mapping):
        return {scrub(str(k)): _scrubbed(v, scrub) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_scrubbed(v, scrub) for v in value]
    return value


def record_run(
    out_dir: Path, kind: str, data: Mapping[str, Any], scrub: Callable[[str], str] | None = None
) -> Path | None:
    """Seal ``data``, the receipt of a run of ``kind``, into a new run record in ``out_dir/runs/``,
    readable by its owner alone, and return its path. Every secret is taken out of its text first,
    and ``scrub`` is applied to each text too. Each run writes a new file, named by its time of
    issue, so a period's runs stay.

    Nothing is written when ``out_dir`` is not a directory. A record that cannot be written does not
    stop the run, whose outputs are written already: the reason goes to standard error and None is
    returned."""
    if not out_dir.is_dir():
        return None
    try:
        body = jsonio.dumps(_scrubbed(data, scrub) if scrub else dict(data))
        return Path(_core.attest_record(str(out_dir), kind, body))
    except (_core.HandshakeFailure, OSError, TypeError, ValueError) as error:
        args = error.args
        message = args[1] if isinstance(error, _core.HandshakeFailure) and len(args) == 2 else str(error)
        print(f'konstruct: no run record was written: {message}', file=sys.stderr)
        return None


def facts_now(project: Project) -> dict[str, str] | None:
    """The digest of each governed definition of the project now, by the fact that pins it
    (``term:<node id>``), as the crew's memory computes it; None without a graph."""
    from konstruct.analysis.memory import _term_digest

    if not project.has_graph():
        return None
    return {f'term:{n.id}': _term_digest(n) for n in project.graph.nodes.values() if n.kind == 'term'}


# Results


def _render(title: str, lines: list[str], style: Style | None) -> str:
    from konstruct.analysis.handshake import _render as render

    return render(title, lines, style)


def _rate(value: str | None) -> str:
    return 'none stated' if value is None else f'{float(value) * 100:.2f}%'


def _head_lines(head: Mapping[str, Any]) -> list[str]:
    t, r = head['totals'], head['rates']
    lines = [
        f'Period {head["from"]} to {head["to"]}, made {head["created"]}.',
        f'Run records found: {head["found"]}; in the ledger: {head["included"]} '
        f'({t["ask"]} ask, {t["crew"]} crew, {t["agent"]} agent); outside the period: '
        f'{head["outside"]}; left out: {len(head["excluded"])}.',
        f'Numbers stated: {t["stated"]:,}; traced to a computed query: {t["traced"]:,} '
        f'({_rate(r["traced"])}); refused by the answer guard: {t["refused"]:,} ({_rate(r["refused"])}).',
        f'Claims the Auditor passed: {t["accepted"]:,}; struck: {t["rejected"]:,} ({_rate(r["rejected"])}).',
        f'Money at stake in the numbers stated: {t["stake"]}.',
    ]
    if t.get('capped'):
        lines.append(f'Amounts counted at the most one number may put at stake: {t["capped"]:,}.')
    for item in head['excluded'][:SHOWN]:
        lines.append(f'  left out {item["file"]}: {REASONS.get(item["reason"], item["reason"])}')
    if len(head['excluded']) > SHOWN:
        lines.append(f'  and {len(head["excluded"]) - SHOWN} more left out (--json lists every one)')
    if not head['drift_checked']:
        lines.append('Drift of definitions: not checked (no graph).')
    else:
        runs = len({d['run'] for d in head['drift']})
        lines.append(f'Runs resting on a definition changed since: {runs}.')
        lines += _drift_lines(head['drift'])
    if head['unpinned']:
        lines.append(f'Definitions cited without a digest to compare: {head["unpinned"]}.')
    return lines


def _drift_lines(drift: Sequence[Mapping[str, Any]]) -> list[str]:
    lines = [
        f'  run {d["run"]}: {d["definition"]} ' + ('was removed' if d['now'] is None else 'has changed')
        for d in drift[:SHOWN]
    ]
    if len(drift) > SHOWN:
        lines.append(f'  and {len(drift) - SHOWN} more (--json lists every one)')
    return lines


@dataclass
class AttestLedger:
    """A ledger built: its head, its runs and, when signed, the file it was written to."""

    FORMAT_VERSION: ClassVar[int] = 1

    head: dict[str, Any]
    """The period, the files found, outside it and left out with the reason, the totals, the
    rates, the drift of the definitions cited, the number of runs and the root."""
    runs: list[dict[str, Any]]
    """Each run's measures, in the ledger's order."""
    file: str | None = None
    """Where the signed ledger was written; None when it was not signed, and so not written."""
    id: str | None = None
    public_key: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            'file': self.file,
            'signed': self.file is not None,
            'id': self.id,
            'public_key': self.public_key,
            **self.head,
            'runs': self.runs,
        }

    def text(self, style: Style | None = None) -> str:
        """The result as the CLI prints it: plain text, as ``str()`` gives, or drawn for a
        terminal with ``style``."""
        lines = _head_lines(self.head)
        if self.file:
            lines += ['', f'Signed ledger written to {self.file} (id {self.id}).']
        else:
            lines += ['', 'Not written: a ledger is written only when it is signed (--sign-key).']
        return _render('Attest ledger', lines, style)

    def __str__(self) -> str:
        return self.text()


@dataclass
class AttestVerification:
    """A ledger or sample checked."""

    FORMAT_VERSION: ClassVar[int] = 1

    file: str
    kind: str
    """``ledger`` or ``sample``."""
    ok: bool
    """Whether every check holds."""
    pinned: bool
    """Whether a public key was given and checked against the signer."""
    checks: list[dict[str, Any]]
    """Each check with its ``name``, ``ok`` and ``message``."""
    head: dict[str, Any] | None = None
    id: str | None = None
    public_key: str | None = None
    runs: list[dict[str, Any]] = field(default_factory=list)
    """The runs the file holds: every run of a ledger, or the runs a sample opened."""
    drift_now: list[dict[str, Any]] | None = None
    """With a graph: the definitions the runs cited that have changed since, now."""

    @property
    def trusted(self) -> bool:
        """Whether every check holds and the signer is the key pinned. With receipts, the check
        named ``complete`` is one of them: whether every record of the period in the folders given is
        in the ledger."""
        return self.ok and self.pinned

    def to_dict(self) -> dict[str, Any]:
        return {
            'file': self.file,
            'kind': self.kind,
            'ok': self.ok,
            'pinned': self.pinned,
            'trusted': self.trusted,
            'checks': self.checks,
            'id': self.id,
            'public_key': self.public_key,
            'head': self.head,
            'runs': self.runs,
            'drift_now': self.drift_now,
        }

    def text(self, style: Style | None = None) -> str:
        """The result as the CLI prints it: plain text, as ``str()`` gives, or drawn for a
        terminal with ``style``."""
        verdict = f'the {self.kind} holds' if self.ok else f'the {self.kind} does not hold'
        if self.ok and not self.pinned:
            verdict += ', but no --public-key pins who signed it'
        lines = [f'{self.file}: {verdict}.']
        lines += [f'  {"ok  " if c["ok"] else "FAIL"} {c["name"]}: {c["message"]}' for c in self.checks]
        if self.head:
            lines += ['', *_head_lines(self.head)]
        if self.kind == 'sample' and self.runs:
            lines.append(f'Runs opened: {", ".join(str(r["index"]) for r in self.runs[:SHOWN])}.')
        if self.drift_now is not None:
            runs = len({d['run'] for d in self.drift_now})
            lines.append(f'Now, runs resting on a definition changed since: {runs}.')
            lines += _drift_lines(self.drift_now)
        return _render(f'Attest {self.kind}', lines, style)

    def __str__(self) -> str:
        return self.text()


@dataclass
class AttestSample:
    """A sample drawn from a ledger and written with each run's record and path."""

    FORMAT_VERSION: ClassVar[int] = 1

    file: str
    id: str
    """The id of the ledger it was drawn from."""
    selection: str
    seed: str
    """The sampler's own bytes, in hexadecimal."""
    size: int
    items: list[dict[str, Any]]
    """Each run drawn, with its measures and, by value, the points of the total that landed on it."""
    full: bool = False
    """Whether each run's whole record was written with it, and not only its measured part."""

    def to_dict(self) -> dict[str, Any]:
        return {
            'file': self.file,
            'id': self.id,
            'selection': self.selection,
            'seed': self.seed,
            'size': self.size,
            'full': self.full,
            'items': self.items,
        }

    def text(self, style: Style | None = None) -> str:
        """The result as the CLI prints it: plain text, as ``str()`` gives, or drawn for a
        terminal with ``style``."""
        how = 'by money at stake' if self.selection == 'value' else 'uniformly'
        lines = [f'{len(self.items)} runs drawn {how} ({self.size} asked) from ledger {self.id}.']
        for item in self.items[:SHOWN]:
            lines.append(
                f'  run {item["index"]}: {item["kind"]} {item["issued"]}, {item["status"]}; '
                f'{item["traced"]} of {item["stated"]} numbers traced, {item["refused"]} refused; '
                f'stake {item["stake"]}'
            )
        if len(self.items) > SHOWN:
            lines.append(f'  and {len(self.items) - SHOWN} more (--json lists every one)')
        held = 'record' if self.full else 'measured part (the numbers it stated and the cells they read)'
        lines += ['', f"Written to {self.file}, with each run's {held} and its path to the signed root."]
        return _render('Attest sample', lines, style)

    def __str__(self) -> str:
        return self.text()


# The steps


def _seed(key: str | Path | None) -> bytes | None:
    if key is None:
        return None
    from konstruct.analysis.proofs import ProofError, read_key

    try:
        return read_key(Path(key))
    except ProofError as error:
        raise AttestError(str(error), 'input') from None


def _write(path: Path, text: str) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        _core.write_text(path, text)
    except OSError as error:
        raise AttestError(f'cannot write {path}: {error.strerror or error}', 'io') from error


def _receipts(project: Project | None, receipts: Sequence[str | Path] | None) -> list[str]:
    if receipts:
        return [str(p) for p in receipts]
    if project is None:
        raise AttestError('name the directory of run records with --receipts', 'input')
    folder = project.out_dir / RUNS
    if not folder.is_dir():
        raise AttestError(
            f'no run records at {folder}: ask, crew and agent write them there; '
            'name another directory with --receipts',
            'input',
        )
    return [str(folder)]


def _day(value: str, what: str) -> str:
    try:
        dt.date.fromisoformat(value)
    except ValueError:
        raise AttestError(f'{what} is a day written YYYY-MM-DD, as 2026-10-01', 'input') from None
    return value


def build(
    project: Project,
    start: str,
    end: str,
    *,
    receipts: Sequence[str | Path] | None = None,
    sign_key: str | Path | None = None,
    output: str | Path | None = None,
    deadline: int = DEFAULT_DEADLINE,
) -> AttestLedger:
    """The ledger of the runs issued from ``start`` to ``end`` (days, inclusive) whose records are
    in ``receipts`` (the project's ``konstruct-out/runs/`` by default). With ``sign_key`` it is
    signed and written to ``output`` (``konstruct-out/attest/ledger.json`` by default); without,
    it is measured and nothing is written.

    Raises:
        AttestError: The period, the key or a directory cannot be read, or the ledger cannot be
            written.
    """
    seed = _seed(sign_key)
    found = _core_call(
        _core.attest_build,
        _receipts(project, receipts),
        _day(start, '--from'),
        _day(end, '--to'),
        seed=seed,
        facts=facts_now(project),
        deadline=deadline,
    )
    result = AttestLedger(head=found['head'], runs=found['runs'])
    if found['text'] is not None:
        target = Path(output) if output else project.out_dir / 'attest' / 'ledger.json'
        _write(target, found['text'])
        result.file, result.id, result.public_key = str(target), found['id'], found['public_key']
    return result


def verify(
    path: str | Path,
    *,
    public_key: str | None = None,
    receipts: Sequence[str | Path] | None = None,
    project: Project | None = None,
    allow_key_file: bool = False,
    seed: str | None = None,
    ledger: str | Path | None = None,
    deadline: int = DEFAULT_DEADLINE,
) -> AttestVerification:
    """Check a ledger or a sample: its form; for a ledger, that the counts add up, that the totals
    and rates are the sums of the runs' measures, that the root is the tree's over the runs, that
    every run was issued before the ledger was made, that the drift and the definitions cited
    without a digest are the runs', the id and the signature, and with ``receipts`` every run's
    record and measures again, that every file found is accounted for and no record of the period
    is missing whatever the ledger says it left out, and that each file left out is what the ledger
    says; for a sample, the head's id and signature, the draw from the root and the seed, and each
    run's measured part, measures and path to the root, and with ``seed`` and ``ledger`` (the
    ledger the sampler received) that it was drawn with that seed from that ledger. ``public_key``
    pins the signer. With a ``project`` that has a graph, also the definitions changed since the
    runs.

    Raises:
        AttestError: The public key, ``ledger`` or a directory of records cannot be read.
    """
    from konstruct.analysis.proofs import ProofError, public_key_text

    try:
        pinned = None if public_key is None else public_key_text(public_key, allow_file=allow_key_file)
    except ProofError as error:
        raise AttestError(str(error), 'input') from None
    found = _core_call(
        _core.attest_verify,
        str(path),
        public_key=pinned,
        receipts=[str(p) for p in receipts] if receipts else None,
        facts=facts_now(project) if project is not None else None,
        seed=None if seed is None else seed.encode(),
        ledger=None if ledger is None else str(ledger),
        deadline=deadline,
    )
    return AttestVerification(
        file=str(path),
        kind=found['kind'],
        ok=found['ok'],
        pinned=found['pinned'],
        checks=list(found['checks']),
        head=found['head'],
        id=found['id'],
        public_key=found['public_key'],
        runs=list(found['runs'] or []),
        drift_now=found['drift_now'],
    )


def sample(
    ledger: str | Path,
    *,
    size: int,
    seed: str,
    selection: str = 'value',
    full: bool = False,
    receipts: Sequence[str | Path] | None = None,
    project: Project | None = None,
    output: str | Path | None = None,
    deadline: int = DEFAULT_DEADLINE,
) -> AttestSample:
    """Draw ``size`` points of the money at stake (``selection`` ``value``) or ``size`` runs
    (``uniform``) from the ledger's root and ``seed``, and write each run drawn with its path to
    the root and its record's measured part from ``receipts`` (the numbers it stated, the cells
    they were computed from, its definitions and verdicts) to ``output``
    (``konstruct-out/attest/sample.json`` by default); with ``full``, its whole record too.

    ``seed`` is the sampler's own text, at least 16 bytes, chosen after it received the signed
    ledger, or taken from a public beacon published after the ledger was signed, so that the
    ledger's maker cannot have chosen the runs drawn. A draw by value never lands on a run with no
    money at stake: an agent run, or one whose numbers were all refused.

    Raises:
        AttestError: The seed is too short, the ledger does not hold, a drawn run's record is not
            among the records, or the sample cannot be written.
    """
    if selection not in SELECTIONS:
        raise AttestError('a selection is value or uniform', 'input')
    if len(seed.encode()) < _core.ATTEST_MIN_SEED:
        raise AttestError(
            f'a seed is at least {_core.ATTEST_MIN_SEED} bytes of your own text, chosen after you '
            'received the signed ledger, or a public beacon published after it was signed',
            'input',
        )
    found = _core_call(
        _core.attest_sample,
        str(ledger),
        _receipts(project, receipts),
        selection=selection,
        size=size,
        seed=seed.encode(),
        full=full,
        deadline=deadline,
    )
    if output:
        target = Path(output)
    elif project is not None:
        target = project.out_dir / 'attest' / 'sample.json'
    else:
        target = Path('sample.json')
    _write(target, found['text'])
    return AttestSample(
        file=str(target),
        id=found['id'],
        selection=found['selection'],
        seed=found['seed'],
        size=found['size'],
        items=list(found['items']),
        full=found['full'],
    )

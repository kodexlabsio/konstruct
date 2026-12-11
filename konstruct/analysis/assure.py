"""An audit of a company's financial statement lines that anyone can check for themselves: every
conclusion computed and proved, none judged by a model.

:func:`run` maps each statement line (revenue, receivables, deferred revenue, cash receipts and
cost of sales, or those a request names) to the company's governed definition and proves it for
the period with :func:`konstruct.analysis.proofs.prove`. Then it runs the procedures:

- **monetary unit sampling** of revenue on its proof's Merkle sum tree: the sample size from the
  population, materiality and confidence, the points drawn from the commitment's root, each
  sampled line opened and vouched to the committed customer master, and the misstatements found
  projected to an upper limit at the confidence;
- **journal entry tests** over the committed journal, each flagged line opened from it;
- **reconciliations** of cash receipts and receivables to an independent total, through the private
  data handshake (:mod:`konstruct.analysis.handshake`): the counterparty confirms what it holds,
  and the auditor learns the matched count and total, never the other side's list.

It writes ``assure.json`` (signed, with ``format_version``), the proofs, openings and receipts it
names, and the report as Markdown and as one offline page, whose first line is the opinion.

:func:`verify` is the third party's side: every proof, signature, sample draw, projection,
reconciliation receipt and journal test result checked again, and each conclusion said to hold or
not. The arithmetic, the files and the checks are the Rust core's (``src/assure/``).
"""

from __future__ import annotations

import datetime as dt
import shutil
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import TYPE_CHECKING, Any

from konstruct import _core
from konstruct.analysis import proofs
from konstruct.analysis.query import QueryError
from konstruct.core import jsonio

if TYPE_CHECKING:
    from konstruct.interfaces.layout import Style
    from konstruct.interfaces.project import Project

__all__ = [
    'AUDIT_FILE',
    'FORMAT_VERSION',
    'AssureError',
    'Assured',
    'Confirmation',
    'LineMapping',
    'Verified',
    'answer_confirmation',
    'catalogue',
    'map_lines',
    'read_request',
    'run',
    'verify',
]

FORMAT_VERSION = 1
"""The version of ``assure.json`` and of the ``--json`` documents of ``konstruct assure``."""
AUDIT_FILE = 'assure.json'
REQUEST_MAX = 1 << 20
RECONCILED = {'cash_receipts': 'Cash receipts', 'receivables': 'Trade receivables'}


class AssureError(QueryError):
    """An audit that cannot be run or read: a request, an amount, a confirmation or a file."""


# The request and the lines


def read_request(path: str | Path) -> dict[str, Any]:
    """A request file: JSON or YAML with ``lines``, each a statement line's name (``revenue``,
    ``debtors``) or ``{name, names}``, and optionally ``journal``, the journal tests'
    configuration."""
    from konstruct.core import yamlio

    file = Path(path)
    try:
        if file.stat().st_size > REQUEST_MAX:
            raise AssureError(f'{file} is larger than a request may be ({REQUEST_MAX >> 10} KiB)')
        text = file.read_text(encoding='utf-8')
        data = jsonio.loads(text) if file.suffix.lower() == '.json' else yamlio.load(text)
    except AssureError:
        raise
    except Exception as error:
        raise AssureError(f'cannot read the request {file}: {error}') from error
    if not isinstance(data, dict):
        raise AssureError(f'the request {file} is a mapping with `lines`')
    return data


def catalogue(request: Mapping[str, Any] | None = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The statement lines a request asks for (the standard ones without one), and the evidence
    populations the procedures rest on: the customer master and the journal."""
    asked = {'lines': request['lines']} if request and 'lines' in request else None
    try:
        found = jsonio.loads(_core.assure_lines(jsonio.dumps(asked) if asked else None))
    except ValueError as error:
        raise AssureError(f'the request is refused: {error}') from error
    return list(found['lines']), list(found['evidence'])


@dataclass
class LineMapping:
    """Where a statement line is in the company's project."""

    key: str
    column: str | None = None
    """The column that holds it, as ``model.column``; None when nothing does."""
    period: str | None = None
    """The column of its model that names the fiscal period; None for a model of one row."""
    reason: str | None = None
    metric: str | None = None
    governed: bool = False
    note: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {k: v for k, v in self.__dict__.items() if v is not None}


def map_lines(project: Project, lines: Sequence[Mapping[str, Any]]) -> list[LineMapping]:
    """Each line's column by its names alone: the first governed definition that names it, else a
    column named for it; missing when there is neither."""
    from konstruct.analysis.diligence import candidates

    mapped = []
    for line in lines:
        found = candidates(project, {'names': line['names'], 'title': line['title']})
        if not found:
            mapped.append(
                LineMapping(
                    str(line['key']),
                    reason=f'no governed definition or column of the project is {line["title"]}',
                )
            )
            continue
        best = found[0]
        mapped.append(
            LineMapping(
                str(line['key']), best['column'], best['period'], None, best['metric'], best['governed']
            )
        )
    return mapped


# Reading the warehouse


def _plain(value: Any) -> str:
    """An amount as the audit file holds it: a decimal with two places."""
    if isinstance(value, dict):
        value = value.get('v')
    try:
        return f'{float(str(value)):.2f}'
    except (TypeError, ValueError):
        return '0.00'


def _text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, dict):
        return str(value.get('v'))
    return str(value)


def _rows(target: Any, sql: str) -> tuple[list[tuple[Any, ...]] | None, str | None]:
    """The rows of one read-only query, or None and the reason it could not be run.

    Only the errors a warehouse raises for a query it refuses (a missing relation, a type it cannot
    cast, a connection it cannot open) are caught; anything else is a fault and propagates."""
    if isinstance(target, str) and not target.startswith(('postgres://', 'postgresql://')):
        import duckdb

        try:
            connection = duckdb.connect(target, read_only=True)
            try:
                return [tuple(r) for r in connection.execute(sql).fetchall()], None
            finally:
                connection.close()
        except (duckdb.Error, OSError) as error:
            return None, str(error).splitlines()[0] if str(error) else type(error).__name__
    if isinstance(target, str):
        import psycopg

        from konstruct.inputs.warehouse import PostgresConnector, query

        try:
            return [tuple(r) for r in (query(PostgresConnector(target), sql) or [])], None
        except (psycopg.Error, OSError) as error:
            return None, str(error).splitlines()[0] if str(error) else type(error).__name__
    return None, 'the warehouse is not one the journal tests can read'


def _known(flagged: Mapping[str, Any] | None, row: Mapping[str, Any], book: str, amount: str) -> bool:
    """Whether a sampled row is the journal line a misstatement test flagged: the same values, by
    the canonical equality ``assure verify`` uses (so ``true`` is not ``1``), at the same amount
    as its book value."""
    if flagged is None or flagged.get(amount) is None:
        return False
    same = _core.assure_canonical(jsonio.dumps(flagged)) == _core.assure_canonical(jsonio.dumps(row))
    return same and _plain(flagged.get(amount)) == book


def _quoted(relation: str, column: str) -> tuple[str, str]:
    import re

    part = re.compile(r'^[A-Za-z_][A-Za-z0-9_$]*$')
    if not all(part.fullmatch(p) for p in [*relation.split('.'), column]):
        raise AssureError(f'{relation}.{column} is not a plain relation and column name')
    return '.'.join(f'"{p}"' for p in relation.split('.')), f'"{column}"'


def _support(target: Any, sources: Sequence[Sequence[str]]) -> tuple[list[str] | None, str | None]:
    """The references that have a cash receipt or a receivable, or None and why they could not be read."""
    found: set[str] = set()
    for relation, column in sources:
        table, name = _quoted(relation, column)
        rows, reason = _rows(
            target, f'select distinct cast({name} as varchar) from {table} where {name} is not null'
        )
        if rows is None:
            return None, f'{relation}.{column} could not be read: {reason}'
        found.update(str(r[0]) for r in rows)
    return sorted(found), None


# The results


@dataclass
class Confirmation:
    """A counterparty's confirmation of a statement line: the handshake receipt it sent back,
    the state that holds the auditor's secret, and the total it states, when it states one."""

    receipt: Path
    state: Path
    total: str | None = None


@dataclass
class Assured:
    """An audit that was run."""

    directory: str
    """The audit's directory, to give to whoever checks it."""
    private: str
    """The directory of the committed rows, which the company keeps."""
    id: str
    signed: bool
    public_key: str | None
    period: str
    period_end: str
    opinion: dict[str, Any]
    """The opinion: its kind (``unmodified`` or ``qualified``), the line a board reads, its total,
    the components it adds and its reasons."""
    lines: list[dict[str, Any]] = field(default_factory=list)
    findings: list[dict[str, Any]] = field(default_factory=list)
    sampling: dict[str, Any] | None = None
    journal: dict[str, Any] | None = None
    reconciliations: list[dict[str, Any]] = field(default_factory=list)
    narrative: dict[str, Any] | None = None
    """What the crew wrote, every number rendered by the answer guard, each claim the Auditor
    passed; None without a model."""
    agent: dict[str, Any] | None = None
    seconds: float = 0.0
    timings: dict[str, float] = field(default_factory=dict)
    _out: Path = field(default=Path(), repr=False)
    _manifest: dict[str, Any] = field(default_factory=dict, repr=False)
    _files: dict[str, str] = field(default_factory=dict, repr=False)
    _key: Path | None = field(default=None, repr=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            'format_version': FORMAT_VERSION,
            'directory': self.directory,
            'private': self.private,
            'id': self.id,
            'signed': self.signed,
            'public_key': self.public_key,
            'period': self.period,
            'period_end': self.period_end,
            'opinion': self.opinion,
            'lines': self.lines,
            'findings': self.findings,
            'sampling': self.sampling,
            'journal': self.journal,
            'reconciliations': self.reconciliations,
            'narrative': self.narrative,
            'agent': self.agent,
            'seconds': round(self.seconds, 3),
            'timings': {k: round(v, 3) for k, v in self.timings.items()},
        }

    def text(self, style: Style | None = None) -> str:
        lines = [str(self.opinion.get('line', '')), '']
        lines.append(f'Audit {self.directory}, {self.period} to {self.period_end}; id {self.id}')
        lines.append('  ' + ('signed.' if self.signed else 'not signed.'))
        lines.append('')
        for line in self.lines:
            figure = line.get('figure') or {}
            if line['status'] == 'proved':
                lines.append(
                    f'  {line["title"]}: {figure.get("value")}, proved over {figure.get("leaves")} rows'
                )
            else:
                lines.append(f'  {line["title"]}: not proved ({line.get("reason")})')
        if self.sampling:
            plan, evaluation = self.sampling['plan'], self.sampling['evaluation']
            lines += [
                '',
                f'Sample of {self.sampling["line"]}: {plan["size"]} items, interval {plan["interval"]}',
            ]
            lines += [f'  {a}' for a in plan['arithmetic'][2:]]
            lines += [f'  {a}' for a in evaluation['arithmetic']]
        if self.reconciliations:
            lines.append('')
            for rec in self.reconciliations:
                lines.append(
                    f'Reconciliation of {rec["title"].lower()}: {rec["matched_count"]} matched, '
                    f'{rec["result"]["unreconciled"]} unreconciled'
                )
        lines += ['', f'Findings ({len(self.findings)}):']
        for finding in self.findings:
            lines.append(f'  {finding["id"]}. {finding["title"]}')
            if finding.get('detail'):
                lines.append(f'      {finding["detail"]}')
        if self.narrative:
            for role in ('lead', 'substantive', 'controls'):
                text = self.narrative.get(role)
                if text:
                    lines += ['', text]
        lines += [
            '',
            f'Give {self.directory} to whoever checks the audit (konstruct assure verify); keep '
            f'{self.private}: it holds the committed rows.',
        ]
        return '\n'.join(lines)

    def __str__(self) -> str:
        return self.text()


# Running the audit


def _shown(path: Path, base: Path) -> str:
    resolved = path.resolve()
    return str(resolved.relative_to(base.resolve())) if resolved.is_relative_to(base.resolve()) else str(path)


def _amount(value: str | float | int | None, what: str) -> str:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError) as error:
        raise AssureError(f'{what} is an amount, as 100000') from error
    if not number.is_finite():
        raise AssureError(f'{what} is an amount, as 100000')
    return f'{number:.2f}'


def _period_end(period: str, period_end: str | None) -> str:
    if period_end:
        try:
            return dt.date.fromisoformat(period_end).isoformat()
        except ValueError as error:
            raise AssureError(f'--period-end is a date, as 2026-12-31: {error}') from error
    digits = ''.join(c for c in period if c.isdigit())
    if len(digits) == 4:
        return f'{digits}-12-31'
    raise AssureError('name the last day of the period with --period-end, as 2026-12-31')


def run(
    project: Project,
    *,
    period: str,
    materiality: str | float,
    period_end: str | None = None,
    confidence: float = 0.95,
    expected: str | float = 0,
    request: Mapping[str, Any] | None = None,
    request_name: str | None = None,
    journal_config: Mapping[str, Any] | None = None,
    confirmations: Mapping[str, Confirmation] | None = None,
    auditor_seed: bytes = b'',
    sign_key: Path | None = None,
    out: Path | None = None,
    private: Path | None = None,
    warehouse: str | Path | None = None,
    mappings: Sequence[LineMapping] | None = None,
    procedures: Mapping[str, Any] | None = None,
    narrative: Mapping[str, Any] | None = None,
    agent: dict[str, Any] | None = None,
) -> Assured:
    """Run the audit and write its directory.

    ``mappings`` and ``procedures`` are the crew's; without them each line is mapped by its names
    and every procedure is run. ``narrative`` is what the crew wrote, already checked by the answer
    guard and the Auditor.

    Raises:
        AssureError: The request, an amount, a confirmation or the output directory is refused.
    """
    started = time.perf_counter()
    end = _period_end(period, period_end)
    material = _amount(materiality, '--materiality')
    expect = _amount(expected, '--expected')
    if float(material) <= 0:
        raise AssureError('--materiality is an amount above 0')
    if not 0.5 <= confidence < 1:
        raise AssureError('--confidence is from 0.5 to below 1, as 0.95')
    lines, evidence = catalogue(request)
    out = out or project.out_dir / 'assure' / 'audit'
    private = private or out.parent / f'{out.name}-private'
    if private.resolve().is_relative_to(out.resolve()):
        raise AssureError('the private directory must not be inside the audit: it holds the rows')
    if (out / AUDIT_FILE).is_file():
        for sub in ('proofs', 'samples', 'confirmations'):
            shutil.rmtree(out / sub, ignore_errors=True)
    elif out.exists() and any(p.name not in ('proofs', 'samples', 'confirmations') for p in out.iterdir()):
        # A run that failed before writing assure.json leaves only these, and may be run again.
        raise AssureError(f'{out} is not an earlier audit: write the audit to another directory')
    for sub in ('proofs', 'samples', 'confirmations'):
        (out / sub).mkdir(parents=True, exist_ok=True)
    private.mkdir(parents=True, exist_ok=True)
    chosen = dict(procedures or {})
    by_key = {m.key: m for m in (mappings if mappings is not None else map_lines(project, lines))}
    for item, mapping in zip(evidence, map_lines(project, evidence), strict=True):
        by_key.setdefault(str(item['key']), mapping)
    target = project._seeded(warehouse)
    plain = project._target(warehouse) if not isinstance(target, str) else target
    files: dict[str, str] = {}
    data: dict[str, bytes] = {}
    timings = {'prove': 0.0, 'journal': 0.0, 'sample': 0.0, 'reconcile': 0.0, 'assemble': 0.0}

    def prove(key: str, mapping: LineMapping) -> tuple[str | None, str | None]:
        """The proof of a line for the period, written; its path in the audit, or the reason not."""
        if mapping.column is None:
            return None, mapping.reason or 'nothing in the project computes it'
        where = {mapping.period: period} if mapping.period else {}
        began = time.perf_counter()
        try:
            proved = proofs.prove(
                project.graph,
                project.root,
                target,
                project._metric_column(mapping.column),
                where,
                as_of=end,
                sign_key=sign_key,
                settings=project._sensitivity_settings(),
            )
        except QueryError as error:
            return None, str(error)
        finally:
            timings['prove'] += time.perf_counter() - began
        proofs.write(proved, private / f'{key}{proofs.PROOF_SUFFIX}', project.path)
        name = f'proofs/{key}{proofs.PROOF_SUFFIX}'
        jsonio.write_text(out / name, proved.proof)
        files[name], data[key] = proved.proof, proved.data
        return name, None

    entries: list[dict[str, Any]] = []
    for line in lines:
        mapping = by_key.get(str(line['key'])) or LineMapping(str(line['key']), reason='it was not mapped')
        entry: dict[str, Any] = {k: line[k] for k in ('key', 'title', 'kind')}
        name, reason = prove(str(line['key']), mapping)
        if name is None:
            entry.update(status='missing', reason=reason, column=mapping.column)
        else:
            entry.update(
                status='proved',
                column=mapping.column,
                period_column=mapping.period,
                metric=mapping.metric,
                governed=mapping.governed,
                mapped_by='agent' if mappings is not None else 'names',
                proof=name,
            )
            if mapping.note:
                entry['note'] = mapping.note
        entries.append(entry)
    proved_lines = {e['key']: e for e in entries if e['status'] == 'proved'}
    support_proofs: dict[str, str] = {}
    for item in evidence:
        key = str(item['key'])
        name, reason = prove(key, by_key[key])
        if name is not None:
            support_proofs[key] = name

    # The journal entry tests, over the committed journal.
    manifest_journal: dict[str, Any] | None = None
    # Each known misstatement, by entry and line, with the journal row it was flagged on: a sampled
    # line counts as known only when it is that same row.
    known: dict[tuple[str, str], Mapping[str, Any]] = {}
    config = dict(journal_config or (request or {}).get('journal') or {})
    if 'journal' in support_proofs and chosen.get('journal', True) is not False:
        began = time.perf_counter()
        if isinstance(chosen.get('journal'), Mapping):
            for name, settings in chosen['journal'].items():
                config[name] = {**(config.get(name) or {}), **settings}
        try:
            # The relations that support revenue are a setting like the others, so the audit file
            # records them and a checker sees any that are not the standard ones.
            merged = jsonio.loads(_core.assure_journal(None, end, jsonio.dumps(config) if config else None))
        except ValueError as error:
            raise AssureError(f'the journal tests are refused: {error}') from error
        support, unread = _support(plain, merged['config']['support'])
        try:
            found = jsonio.loads(
                _core.assure_journal(data['journal'], end, jsonio.dumps(config) if config else None, support)
            )
        except ValueError as error:
            raise AssureError(f'the journal tests are refused: {error}') from error
        if found['result'].get('ambiguous'):
            shown = ', '.join(f'entry {e} line {ln}' for e, ln in found['result']['ambiguous'])
            raise AssureError(
                f'the journal holds more than one line for {shown}: the tests and the sample tell lines '
                'apart by entry and line number, so make them unique'
            )
        for test in found['result']['tests']:
            if unread and test.get('note'):
                test['note'] = f'not run: {unread}'
        columns_of = found['config']['columns']
        column = columns_of['entry']
        wanted = {f['entry'] for t in found['result']['tests'] for f in t['flagged']}
        wanted |= {
            f['duplicate_of'] for t in found['result']['tests'] for f in t['flagged'] if 'duplicate_of' in f
        }
        opened, _ = _core.assure_open_where(data['journal'], column, sorted(wanted))
        jsonio.write_text(out / 'samples' / 'journal.kopen', opened)
        files['samples/journal.kopen'] = opened
        flagged_rows = {
            (
                _text(r['values'].get(columns_of['entry'])) or '',
                _text(r['values'].get(columns_of['line'])) or '',
            ): r['values']
            # A leaf's first row is its journal line, as the tests and the checker read it.
            for o in jsonio.loads(opened)['openings']
            for r in o['leaf']['rows'][:1]
        }
        known = {
            (str(e), str(ln)): flagged_rows[(str(e), str(ln))]
            for e, ln in found['result']['known_lines']
            if (str(e), str(ln)) in flagged_rows
        }
        manifest_journal = {
            'proof': support_proofs['journal'],
            'openings': 'samples/journal.kopen',
            'config': found['config'],
            'result': found['result'],
        }
        timings['journal'] = time.perf_counter() - began

    # Monetary unit sampling of revenue, vouched to the committed customer master.
    manifest_sampling: dict[str, Any] | None = None
    sampling_reason = None
    columns = (manifest_journal or {}).get('config', {}).get('columns') or jsonio.loads(
        _core.assure_journal(None, end, None, None)
    )['config']['columns']
    sampled = next((e for e in entries if e['key'] == 'revenue' and e['status'] == 'proved'), None)
    if chosen.get('sample', True) is False:
        sampling_reason = 'the lead left the sample out'
    elif sampled is None:
        sampling_reason = 'revenue is not proved'
    elif 'customer_master' not in support_proofs:
        sampling_reason = 'the customer master is not proved, so nothing can vouch a sampled line'
    else:
        began = time.perf_counter()
        proof_text = files[sampled['proof']]
        population = _core.assure_population(proof_text)
        plan = jsonio.loads(_core.assure_plan(population, float(material), float(expect), confidence))
        request_text = _core.assure_request(proof_text, int(plan['size']), auditor_seed)
        jsonio.write_text(out / 'samples' / 'revenue.krequest', request_text)
        openings_text, _ = _core.proof_open(request_text, data['revenue'])
        jsonio.write_text(out / 'samples' / 'revenue.kopen', openings_text)
        files['samples/revenue.kopen'] = openings_text
        units = jsonio.loads(openings_text)['units']
        rows = [(u, u['leaf']['rows'][0]['values']) for u in units]
        customers = sorted({c for _, r in rows if (c := _text(r.get(columns['customer'])))})
        evidence_column = 'customer_id'
        opened, _ = _core.assure_open_where(data['customer_master'], evidence_column, customers)
        jsonio.write_text(out / 'samples' / 'customers.kopen', opened)
        files['samples/customers.kopen'] = opened
        at: dict[str, int] = {}
        for opening in jsonio.loads(opened)['openings']:
            for row in opening['leaf']['rows']:
                value = _text(row['values'].get(evidence_column))
                if value is not None:
                    at.setdefault(value, int(opening['index']))
        items = []
        for unit, row in rows:
            book = _plain(unit['leaf']['shares'][0])
            customer = _text(row.get(columns['customer']))
            reference = _text(row.get(columns['reference']))
            entry_id, line_no = _text(row.get(columns['entry'])) or '', _text(row.get(columns['line'])) or ''
            supported = bool(reference) and customer in at
            if supported:
                reason = f'invoice {reference} to customer {customer}, who is in the customer master'
            elif not reference:
                reason = 'no invoice is referenced'
            else:
                reason = f'customer {customer} is not in the customer master'
            items.append(
                {
                    'slot': unit['slot'],
                    'index': unit['index'],
                    'entry': entry_id,
                    'line': line_no,
                    'book': book,
                    'audited': book if supported else '0.00',
                    'supported': supported,
                    'customer': customer,
                    'reference': reference,
                    'evidence_index': at.get(customer) if supported and customer else None,
                    'known': _known(known.get((entry_id, line_no)), row, book, columns['amount']),
                    'reason': reason,
                }
            )
        manifest_sampling = {
            'line': 'revenue',
            'proof': sampled['proof'],
            'openings': 'samples/revenue.kopen',
            'auditor_seed': auditor_seed.hex(),
            'evidence': {
                'proof': support_proofs['customer_master'],
                'openings': 'samples/customers.kopen',
                'column': evidence_column,
                'rule': 'a sampled line is supported when it references an invoice and its customer is in '
                'the committed customer master; otherwise its audited value is 0',
            },
            'items': items,
        }
        timings['sample'] = time.perf_counter() - began

    # The reconciliations to what the counterparties confirmed.
    began = time.perf_counter()
    reconciliations = []
    for key, confirmation in (confirmations or {}).items():
        if key not in RECONCILED:
            raise AssureError(f'a confirmation is of {" or ".join(RECONCILED)}, not {key}')
        if key not in proved_lines:
            raise AssureError(f'{RECONCILED[key]} is not proved, so there is no ledger total to reconcile')
        from konstruct.analysis import handshake

        try:
            # The state is kept until the audit is written: a run that fails later can be run again.
            result = handshake.finish(confirmation.receipt, state=confirmation.state, keep_state=True)
        except handshake.HandshakeError as error:
            raise AssureError(f'the confirmation of {key} cannot be read: {error}') from error
        if result.role != 'answerer':
            raise AssureError(f"{confirmation.receipt} is not a receipt to the auditor's answer")
        name = f'confirmations/{key}.kh'
        shutil.copyfile(confirmation.receipt, out / name)
        files[name] = (out / name).read_text(encoding='utf-8')
        figure = jsonio.loads(files[proved_lines[key]['proof']])['result']['text']
        reconciliations.append(
            {
                'name': key,
                'line': key,
                'title': RECONCILED[key],
                'ledger_total': _plain(figure),
                'matched_count': result.count,
                'matched_total': _plain(result.sum or '0'),
                'counterparty_total': _amount(confirmation.total, f'the total of {key}')
                if confirmation.total is not None
                else None,
                'receipt': name,
            }
        )
    timings['reconcile'] = time.perf_counter() - began
    state = proofs.code_state(project.root)
    manifest = {
        'period': period,
        'period_end': end,
        'materiality': material,
        'expected': expect,
        'confidence': confidence,
        'request': {
            'source': request_name or ('a request' if request else _core.ASSURE_STANDARD_REQUEST),
            'lines': [e['key'] for e in entries],
        },
        'code': {**state, 'konstruct': project.graph.meta.get('konstruct_version')},
        'created': dt.datetime.now(dt.UTC).replace(microsecond=0).isoformat(),
        'lines': entries,
        'evidence': [{'key': k, 'proof': v} for k, v in sorted(support_proofs.items())],
        'procedures': dict(chosen) or None,
        'journal': manifest_journal,
        'sampling': manifest_sampling,
        'sampling_reason': sampling_reason,
        'reconciliations': reconciliations,
        'narrative': dict(narrative) if narrative else None,
    }
    assured = Assured(
        directory=_shown(out, project.path),
        private=_shown(private, project.path),
        id='',
        signed=False,
        public_key=None,
        period=period,
        period_end=end,
        opinion={},
        agent=agent,
        timings=timings,
    )
    assured._out, assured._manifest, assured._files, assured._key = out, manifest, files, sign_key
    assemble(assured, narrative)
    if confirmations:
        from konstruct.analysis import handshake

        for confirmation in confirmations.values():
            # Erased only now the audit holds what the states confirmed; each secret is used once.
            try:
                handshake.discard(confirmation.state)
            except handshake.HandshakeError as error:
                raise AssureError(
                    f'the audit is written, but {confirmation.state} cannot be erased: {error}'
                ) from error
    assured.seconds = time.perf_counter() - started
    return assured


def assemble(assured: Assured, narrative: Mapping[str, Any] | None = None) -> Assured:
    """Write ``assure.json``, ``report.md`` and ``report.html`` of what :func:`run` gathered, with
    ``narrative`` (the crew's, checked) when there is one."""
    from konstruct.outputs.assure import html, markdown

    began = time.perf_counter()
    manifest = {**assured._manifest, 'narrative': dict(narrative) if narrative else None}
    key = assured._key
    seed = proofs.read_key(key) if key is not None else None
    try:
        text = _core.assure_assemble(jsonio.dumps(manifest), jsonio.dumps(assured._files), seed)
    except ValueError as error:
        raise AssureError(f'the audit cannot be assembled: {error}') from error
    out = assured._out
    jsonio.write_text(out / AUDIT_FILE, text)
    document = jsonio.loads(text)
    (out / 'report.md').write_text(markdown(document), encoding='utf-8')
    (out / 'report.html').write_text(html(document), encoding='utf-8')
    assured.id = document['id']
    assured.signed = 'signature' in document
    assured.public_key = document.get('signature', {}).get('public_key')
    assured.opinion = document['opinion']
    assured.lines = document['lines']
    assured.findings = document['findings']
    assured.sampling = document.get('sampling')
    if assured.sampling:
        assured.sampling = {k: v for k, v in assured.sampling.items() if k != 'request'}
    assured.journal = (
        {
            'tests': [
                {k: t[k] for k in ('name', 'title', 'kind', 'count', 'revenue_amount')}
                for t in document['journal']['result']['tests']
            ],
            'known_misstatement': document['journal']['result']['known_misstatement'],
        }
        if document.get('journal')
        else None
    )
    assured.reconciliations = document.get('reconciliations') or []
    assured.narrative = document.get('narrative')
    assured.timings['assemble'] = assured.timings.get('assemble', 0.0) + time.perf_counter() - began
    return assured


# The auditor's answer to a confirmation


def answer_confirmation(
    project: Project,
    offer: str | Path,
    *,
    table: str,
    key: str,
    amount: str,
    output: str | Path,
    state: str | Path,
    warehouse: str | Path | None = None,
    min_overlap: int = 10,
) -> Any:
    """Answer a counterparty's offer (a bank's receipts, a customer ledger's balances) with the
    ledger's own: each ``key`` of ``table`` with its total ``amount``, written as ``KEY:AMOUNT`` so
    that an item matches only where both sides agree on its amount, and the amount encrypted for
    the total over the match. The counterparty writes its own items alike.

    Raises:
        AssureError: The rows cannot be read.
    """
    from konstruct.analysis import handshake

    relation, column = _quoted(table, key)
    _, value = _quoted(table, amount)
    target = project._seeded(warehouse)
    plain = project._target(warehouse) if not isinstance(target, str) else target
    rows, reason = _rows(plain, f'select cast({column} as varchar), sum({value}) from {relation} group by 1')
    if rows is None:
        raise AssureError(f'cannot read {table}.{key} and {table}.{amount} from the warehouse: {reason}')
    with tempfile.TemporaryDirectory(prefix='konstruct-assure-') as folder:
        # Parquet, not CSV: a reader that guesses a CSV's delimiter must not split an item.
        file = Path(folder) / 'ledger.parquet'
        import duckdb

        items = [(f'{item}:{_plain(total)}', _plain(total)) for item, total in rows if item is not None]
        connection = duckdb.connect(':memory:')
        try:
            connection.execute(
                'create table ledger as select unnest(?::varchar[]) as key, '
                'unnest(?::decimal(38, 2)[]) as amount',
                [[k for k, _ in items], [a for _, a in items]],
            )
            quoted = str(file).replace("'", "''")
            connection.execute(f"copy ledger to '{quoted}' (format parquet)")
        finally:
            connection.close()
        try:
            header = handshake._core_call(_core.handshake_peek, str(offer))
        except handshake.HandshakeError as error:
            raise AssureError(str(error)) from error
        if not header.get('sum'):
            raise AssureError(
                'the offer asks for no sum, so the matched total cannot be learned: the counterparty '
                'starts again with --sum amount'
            )
        try:
            return handshake.answer(
                offer,
                handshake.Source(file=str(file), column='key', sum_column='amount'),
                output=output,
                key='key',
                state=state,
                min_overlap=min_overlap,
            )
        except handshake.HandshakeError as error:
            raise AssureError(str(error)) from error


# The third party's check


@dataclass
class Verified:
    """What checking an audit file found."""

    audit: str
    ok: bool
    headline: str
    """The first line: whether every conclusion holds, and the opinion."""
    opinion: str | None
    checks: list[dict[str, Any]]
    """Each conclusion checked: its name, status (pass, fail or skip) and message."""
    id: str | None = None
    signed: bool = False
    public_key: str | None = None
    seconds: float = 0.0
    complete: bool = False
    """Every conclusion holds, the file is signed and the signer is the key the reader pinned. A
    result that holds without a pinned key shows only that the file is self-consistent: anyone with
    a key could have made and signed it."""

    @property
    def passed(self) -> bool:
        return self.ok

    def to_dict(self) -> dict[str, Any]:
        return {
            'format_version': FORMAT_VERSION,
            'audit': self.audit,
            'ok': self.ok,
            'complete': self.complete,
            'headline': self.headline,
            'opinion': self.opinion,
            'id': self.id,
            'signed': self.signed,
            'public_key': self.public_key,
            'checks': self.checks,
            'seconds': round(self.seconds, 3),
        }

    def text(self, style: Style | None = None) -> str:
        shown = {'pass': 'holds', 'fail': 'FAILS', 'skip': 'skip'}
        lines = [self.headline, '']
        for check in self.checks:
            lines.append(
                f'  {shown.get(check["status"], check["status"]):<6} {check["name"]:<16} {check["message"]}'
            )
        return '\n'.join(lines)

    def __str__(self) -> str:
        return self.text()


def _inside(base: Path, name: Any) -> Path | None:
    if not isinstance(name, str) or not name or '\\' in name or name.startswith('/'):
        return None
    path = (base / name).resolve()
    return path if path.is_relative_to(base.resolve()) else None


def _named(document: Mapping[str, Any]) -> list[str]:
    """Every file an audit file names."""
    names: list[Any] = [line.get('proof') for line in document.get('lines') or [] if isinstance(line, dict)]
    names += [e.get('proof') for e in document.get('evidence') or [] if isinstance(e, dict)]
    sampling = document.get('sampling')
    if isinstance(sampling, dict):
        evidence = sampling.get('evidence') or {}
        names += [
            sampling.get('proof'),
            sampling.get('openings'),
            evidence.get('proof'),
            evidence.get('openings'),
        ]
    journal = document.get('journal')
    if isinstance(journal, dict):
        names += [journal.get('proof'), journal.get('openings')]
    names += [r.get('receipt') for r in document.get('reconciliations') or [] if isinstance(r, dict)]
    return list(dict.fromkeys(n for n in names if isinstance(n, str)))


VERIFY_MAX_BYTES = 256 << 20
"""The most an audit's named files may hold together: a file that names more is refused before
it costs more memory than an honest audit needs."""


def _seed(seed: str | bytes | None) -> bytes | None:
    if seed is None or isinstance(seed, bytes):
        return seed
    try:
        return bytes.fromhex(seed)
    except ValueError as error:
        raise AssureError('--seed is the seed you gave the audit, in hex') from error


def verify(
    directory: str | Path,
    *,
    public_key: str | None = None,
    accept: Sequence[str] = (),
    allow_unsigned: bool = False,
    allow_key_file: bool = False,
    seed: str | bytes | None = None,
) -> Verified:
    """Check an audit file without the company's data: every proof's audit, the file's id and
    signature, the sample's size and draw (reproduced from the commitment's root), its openings,
    evidence and projection, every journal test flag against the row it opens, each
    reconciliation's receipt and arithmetic, and the opinion.

    Without ``public_key`` the result shows only that the file is self-consistent, and is never
    ``complete``. With ``seed`` (the auditor's, in hex) the draw is checked to have used it.

    Raises:
        AssureError: The directory holds no ``assure.json``, or the files it names hold more than
            :data:`VERIFY_MAX_BYTES` together.
    """
    started = time.perf_counter()
    base = Path(directory)
    if base.is_file():
        base = base.parent
    try:
        text = proofs._read_text(base / AUDIT_FILE, 64 << 20, 'an audit file')
    except QueryError as error:
        raise AssureError(f'{base} holds no assure.json: {error}') from error
    key = proofs.public_key_text(public_key, allow_file=allow_key_file) if public_key else None
    held = _seed(seed)

    def verified(report: Mapping[str, Any]) -> Verified:
        return Verified(
            audit=str(base),
            ok=bool(report['ok']),
            headline=report['headline'],
            opinion=report.get('opinion'),
            checks=report['checks'],
            id=report.get('id'),
            signed=bool(report.get('signed')),
            public_key=report.get('public_key'),
            complete=bool(report.get('complete')),
            seconds=time.perf_counter() - started,
        )

    # The structure, id and signature first: a file that fails them is refused before anything it
    # names is read.
    identity = jsonio.loads(_core.assure_identity(text, key, allow_unsigned))
    if not identity['ok']:
        return verified(identity)
    document = jsonio.loads(text)
    files: dict[str, str] = {}
    audits: dict[str, Any] = {}
    seen: set[Path] = set()
    remaining = VERIFY_MAX_BYTES
    too_much = (
        f'the files {AUDIT_FILE} names hold more than {VERIFY_MAX_BYTES >> 20} MiB together, '
        'more than an audit needs'
    )
    for name in _named(document):
        path = _inside(base, name)
        if path is None or not path.is_file() or path in seen:
            continue
        seen.add(path)
        size = path.stat().st_size
        if size > remaining:
            raise AssureError(too_much)
        files[name] = proofs._read_text(path, min(proofs.OPENINGS_MAX, remaining), 'a file the audit names')
        remaining -= len(files[name].encode('utf-8'))
        if name.endswith(proofs.PROOF_SUFFIX):
            # A proof's audit reads it again, and that read counts too.
            if path.stat().st_size > remaining:
                raise AssureError(too_much)
            remaining -= path.stat().st_size
            try:
                audits[name] = proofs.audit(path, public_key=key, accept=accept).to_dict()
            except QueryError as error:
                audits[name] = {
                    'ok': False,
                    'checks': [{'name': 'audit', 'status': 'fail', 'message': str(error)}],
                }
    report = jsonio.loads(
        _core.assure_verify(text, jsonio.dumps(files), jsonio.dumps(audits), key, allow_unsigned, held)
    )
    return verified(report)

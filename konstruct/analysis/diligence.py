"""Diligence packs: a company's KPIs, each computed by its own code, proven over the rows behind
it and set against the standard definition, in one directory a counterparty can check without
the company's data.

The company runs :func:`pack`: each requested KPI (the standard list, or a request file the
counterparty supplies) is mapped to the company's governed definition, or reported missing;
computed for each period in verify's read-only sandbox; proven and signed with
:func:`konstruct.analysis.proofs.prove`; and set against the standard definition by running the
standard's scenarios (a one-off charge, a downgrade, a new customer) through the formula the proof
states. The pack holds ``pack.json``, the proofs, ``pack.md`` and ``pack.html``; the rows the proofs
commit to stay in a private directory beside it.

The counterparty runs :func:`verify`: every proof is audited, the pack's id and signature are
checked, each figure is held to its proof, the deviations are run again against the
counterparty's own standard definitions, and each KPI gets a verdict. With ``sample`` it writes
the sample requests the company answers with :func:`open_requests`; with ``data`` it checks the
answers.

Assembling a pack and checking one are the Rust core's (``src/diligence/``); this module computes
the proofs, reads the files and gives the results.
"""

from __future__ import annotations

import datetime as dt
import re
import shutil
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from konstruct import _core
from konstruct.analysis import proofs
from konstruct.analysis.query import QueryError
from konstruct.core import jsonio

if TYPE_CHECKING:
    from konstruct.core.graph import Graph, Node
    from konstruct.interfaces.layout import Style
    from konstruct.interfaces.project import Project

__all__ = [
    'FORMAT_VERSION',
    'PERIODS',
    'DiligenceError',
    'KpiMapping',
    'Matched',
    'Packed',
    'Verified',
    'assemble',
    'catalogue',
    'compare_match',
    'map_kpis',
    'open_requests',
    'pack',
    'periods',
    'read_request',
    'verify',
]

FORMAT_VERSION = 1
"""The version of ``pack.json`` and of the ``--json`` documents of ``konstruct diligence``."""
PERIODS = ('monthly', 'quarterly')
DEFAULT_COUNT = {'monthly': 12, 'quarterly': 4}
MAX_PERIODS = 60
REQUEST_MAX = 1 << 20
PACK_FILE = 'pack.json'
PERIOD_NAMES = ('period', 'month', 'quarter', 'date', 'day', 'week', 'as_of')
_NAME = re.compile(r'[A-Za-z_][A-Za-z0-9_$]*')


class DiligenceError(QueryError):
    """A pack that cannot be made or read: a request, a period or a file that is wrong."""


# The request


def read_request(path: str | Path) -> dict[str, Any]:
    """A counterparty's request file: JSON or YAML with ``kpis``, each a KPI's name (``ARR``,
    ``net revenue retention``) or ``{name, question}``."""
    from konstruct.core import yamlio

    file = Path(path)
    try:
        if file.stat().st_size > REQUEST_MAX:
            raise DiligenceError(f'{file} is larger than a request may be ({REQUEST_MAX >> 10} KiB)')
        text = file.read_text(encoding='utf-8')
    except (OSError, UnicodeDecodeError) as error:
        raise DiligenceError(f'cannot read the request {file}: {error}') from error
    try:
        data = jsonio.loads(text) if file.suffix.lower() == '.json' else yamlio.load(text)
    except Exception as error:
        raise DiligenceError(f'the request {file} is not JSON or YAML: {error}') from error
    if not isinstance(data, dict):
        raise DiligenceError(f'the request {file} is a mapping with `kpis`')
    return data


def catalogue(request: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
    """The KPIs a request asks for, each with its standard definition, roles and scenarios; the
    standard list when there is no request."""
    try:
        found = jsonio.loads(_core.diligence_requested(jsonio.dumps(request) if request else None))
    except ValueError as error:
        raise DiligenceError(f'the request is refused: {error}') from error
    return list(found)


# The periods


def _month(day: dt.date, back: int) -> dt.date:
    index = day.year * 12 + day.month - 1 - back
    return dt.date(index // 12, index % 12 + 1, 1)


def periods(as_of: str | None, kind: str = 'monthly', count: int | None = None) -> list[str]:
    """The periods of a pack, oldest first, each as the first day of its month: the ``count``
    months up to ``as_of``, or for ``quarterly`` the last month of each of the ``count`` quarters
    up to it."""
    if kind not in PERIODS:
        raise DiligenceError(f'--periods is one of {", ".join(PERIODS)}')
    count = DEFAULT_COUNT[kind] if count is None else count
    if not 1 <= count <= MAX_PERIODS:
        raise DiligenceError(f'--count is between 1 and {MAX_PERIODS}')
    try:
        day = dt.date.fromisoformat(as_of) if as_of else dt.date.today()
    except ValueError as error:
        raise DiligenceError(f'--as-of is a date, as 2026-09-30: {error}') from error
    if kind == 'monthly':
        return [_month(day, back).isoformat() for back in range(count - 1, -1, -1)]
    # The quarter's last month that has ended by the date, or is the date's own.
    last = day.month - (day.month - 1) % 3 + 2
    end = dt.date(day.year, last, 1)
    if end > day:
        end = _month(end, 3)
    return [_month(end, 3 * back).isoformat() for back in range(count - 1, -1, -1)]


# Mapping each KPI to the company's definition


@dataclass
class KpiMapping:
    """Where a requested KPI is in the company's project."""

    key: str
    column: str | None = None
    """The column that holds it, as ``model.column``; None when nothing does."""
    period: str | None = None
    """The column of its model that names the period of a row."""
    reason: str | None = None
    """Why it is missing, when it is."""
    metric: str | None = None
    """The governed definition's name."""
    governed: bool = False
    """Whether a governed definition (a business term) states it, rather than a column's name."""
    note: str | None = None
    """What the agent said of the mapping, when an agent made it."""

    def to_dict(self) -> dict[str, Any]:
        return {k: v for k, v in self.__dict__.items() if v is not None}


def _words(text: str) -> str:
    return ' '.join(re.sub(r'[^0-9a-z]+', ' ', text.lower()).split())


def _period_column(graph: Graph, node: Node) -> str | None:
    owner = graph.parent_of(node)
    if owner is None:
        return None
    names = [c.name for c in graph.columns_of(owner.id)]
    for wanted in PERIOD_NAMES:
        for name in names:
            if name.lower() == wanted:
                return name
    for wanted in PERIOD_NAMES:
        for name in names:
            if wanted in name.lower().split('_'):
                return name
    return None


def _column_label(graph: Graph, node: Node) -> str:
    owner = graph.parent_of(node)
    return f'{owner.name}.{node.name}' if owner is not None else node.name


def candidates(project: Project, kpi: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The project's columns that may hold ``kpi``: the governed definitions whose name or synonym
    is one of the KPI's names first, then the columns named for it."""
    graph = project.graph
    names = {_words(n) for n in kpi.get('names') or []} | {_words(str(kpi.get('title') or ''))}
    names.discard('')
    found: list[dict[str, Any]] = []
    seen: set[str] = set()
    for metric in project.metric().metrics:
        said = {_words(metric.name), *(_words(s) for s in metric.synonyms)}
        if not said & names:
            continue
        for column in metric.columns:
            if not column.id or column.id not in graph.nodes or column.id in seen:
                continue
            seen.add(column.id)
            node = graph.nodes[column.id]
            found.append(
                {
                    'column': _column_label(graph, node),
                    'metric': metric.name,
                    'governed': metric.source == 'definitions' and not metric.proposed,
                    'status': metric.status,
                    'definition': metric.definition,
                    'owner': metric.owner,
                    'period': _period_column(graph, node),
                }
            )
    for node in graph.nodes.values():
        if node.kind != 'column' or node.id in seen:
            continue
        if _words(node.name) in names:
            seen.add(node.id)
            found.append(
                {
                    'column': _column_label(graph, node),
                    'metric': None,
                    'governed': False,
                    'status': None,
                    'definition': node.description if hasattr(node, 'description') else None,
                    'owner': None,
                    'period': _period_column(graph, node),
                }
            )
    return found


def map_kpis(project: Project, kpis: Sequence[Mapping[str, Any]]) -> list[KpiMapping]:
    """Each KPI's column by its names alone: the first governed definition that names it, else a
    column named for it; missing when there is neither, or no column names the period."""
    mapped: list[KpiMapping] = []
    for kpi in kpis:
        key = str(kpi['key'])
        found = candidates(project, kpi)
        if not found:
            mapped.append(
                KpiMapping(key, reason=f'no governed definition or column of the project is {kpi["title"]}')
            )
            continue
        best = found[0]
        if best['period'] is None:
            mapped.append(
                KpiMapping(
                    key,
                    reason=f'{best["column"]} has no column that names the period of a row',
                    metric=best['metric'],
                    governed=best['governed'],
                )
            )
            continue
        mapped.append(KpiMapping(key, best['column'], best['period'], None, best['metric'], best['governed']))
    return mapped


# Making a pack


@dataclass
class Packed:
    """A diligence pack that was written."""

    directory: str
    """The pack's directory, to send to the counterparty."""
    private: str
    """The directory of the committed rows, which the company keeps."""
    id: str
    signed: bool
    public_key: str | None
    as_of: str | None
    periods: str
    kpis: list[dict[str, Any]] = field(default_factory=list)
    """Each KPI: its key, title, status, column, figures, gaps and deviations."""
    summary: str | None = None
    """The agent's summary, with every number rendered by the answer guard from a computed value."""
    agent: dict[str, Any] | None = None
    """How the agent's run went: its status, usage and the tool calls it made."""
    seconds: float = 0.0
    timings: dict[str, float] = field(default_factory=dict)
    _out: Path = field(default=Path(), repr=False)
    _manifest: dict[str, Any] = field(default_factory=dict, repr=False)
    _texts: dict[str, str] = field(default_factory=dict, repr=False)
    _key: Path | None = field(default=None, repr=False)

    @property
    def mapped(self) -> int:
        return sum(1 for k in self.kpis if k['status'] == 'mapped')

    def to_dict(self) -> dict[str, Any]:
        return {
            'format_version': FORMAT_VERSION,
            'directory': self.directory,
            'private': self.private,
            'id': self.id,
            'signed': self.signed,
            'public_key': self.public_key,
            'as_of': self.as_of,
            'periods': self.periods,
            'mapped': self.mapped,
            'kpis': self.kpis,
            'summary': self.summary,
            'agent': self.agent,
            'seconds': round(self.seconds, 3),
            'timings': {k: round(v, 3) for k, v in self.timings.items()},
        }

    def text(self, style: Style | None = None) -> str:
        lines = [
            f'Diligence pack {self.directory}',
            f'  {self.mapped} of {len(self.kpis)} requested KPIs computed and proven, as of '
            f'{self.as_of}, {self.periods}; ' + ('signed.' if self.signed else 'not signed.'),
            f'  id {self.id}',
            '',
        ]
        for kpi in self.kpis:
            if kpi['status'] != 'mapped':
                lines.append(f'  {kpi["title"]}: missing ({kpi.get("reason")})')
                continue
            figures = kpi.get('figures') or []
            last = figures[-1] if figures else None
            shown = f'{last["value"]} for {last["period"]}' if last else 'no figure'
            differs = (kpi.get('deviations') or {}).get('differs', 0)
            note = f'; departs from the standard in {differs} case(s)' if differs else ''
            gaps = f'; {len(kpi.get("gaps") or [])} period(s) without a figure' if kpi.get('gaps') else ''
            lines.append(f'  {kpi["title"]}: {kpi["column"]}, {len(figures)} proven, {shown}{note}{gaps}')
        if self.summary:
            lines += ['', self.summary]
        lines += [
            '',
            f'Send {self.directory} to the counterparty; keep {self.private}: it holds the committed rows.',
        ]
        return '\n'.join(lines)

    def __str__(self) -> str:
        return self.text()


def _stem(key: str, period: str) -> str:
    return f'{key}-{period}'


def _source_columns(graph: Graph, proof: Mapping[str, Any]) -> list[dict[str, str]]:
    """Every column of the relations the proof's sources are columns of, by full name."""
    from konstruct.analysis.query import resolve_one

    relations: list[Any] = []
    for source in proof['lineage'].get('sources') or []:
        try:
            node = resolve_one(graph, str(source))
        except QueryError:
            continue
        owner = graph.parent_of(node)
        if owner is not None and owner not in relations:
            relations.append(owner)
    prefixes = {str(s).rsplit('.', 1)[0] for s in proof['lineage'].get('sources') or []}
    columns: list[dict[str, str]] = []
    for relation in relations:
        prefix = next((p for p in prefixes if p.lower().endswith(relation.name.lower())), relation.name)
        columns += [{'column': f'{prefix}.{c.name}', 'name': c.name} for c in graph.columns_of(relation.id)]
    return columns


def _distinct(target: Any, column: str, limit: int = 50) -> list[str]:
    """The distinct values of a column, read-only, as text; none when they cannot be read."""
    relation, _, name = column.rpartition('.')
    parts = relation.split('.')
    if not all(_NAME.fullmatch(p) for p in [*parts, name]):
        return []
    sql = f'select distinct cast("{name}" as varchar) from {".".join(parts)} limit {limit}'
    try:
        if isinstance(target, str) and not target.startswith(('postgres://', 'postgresql://')):
            import duckdb

            connection = duckdb.connect(target, read_only=True)
            try:
                return [str(r[0]) for r in connection.execute(sql).fetchall() if r[0] is not None]
            finally:
                connection.close()
        if isinstance(target, str):
            from konstruct.inputs.warehouse import PostgresConnector, query

            # Postgres names a relation by schema and table.
            short = f'select distinct cast("{name}" as varchar) from {".".join(parts[-2:])} limit {limit}'
            rows = query(PostgresConnector(target), short) or []
            return [str(r[0]) for r in rows if r[0] is not None]
    except Exception:
        return []
    return []


def _atlas(project: Project, metric: str | None) -> dict[str, Any] | None:
    """How the public projects of the definition atlas define the metric, when it holds it."""
    if not metric:
        return None
    from konstruct.analysis.atlas import AtlasError, benchmark

    try:
        found = benchmark(project, metric)
    except (AtlasError, QueryError, ValueError):
        return None
    if not found.metrics:
        return None
    match = found.metrics[0]
    return {
        'concept': match.concept,
        'projects': match.projects,
        'common': None if match.no_common else match.common.summary,
        'yours': match.yours.summary,
        'differences': [d.detail for d in match.differences],
    }


def pack(
    project: Project,
    *,
    request: Mapping[str, Any] | None = None,
    request_name: str | None = None,
    as_of: str | None = None,
    period_kind: str = 'monthly',
    count: int | None = None,
    sign_key: Path | None = None,
    out: Path | None = None,
    private: Path | None = None,
    warehouse: str | Path | None = None,
    mappings: Sequence[KpiMapping] | None = None,
    summary: str | None = None,
    agent: dict[str, Any] | None = None,
) -> Packed:
    """Compute, prove and assemble a diligence pack.

    ``mappings`` are the agent's; without them each KPI is mapped by its names (:func:`map_kpis`).
    ``summary`` is the agent's summary, already rendered by the answer guard.

    Raises:
        DiligenceError: The request, a period or the output directory is refused.
    """
    started = time.perf_counter()
    kpis = catalogue(request)
    dates = periods(as_of, period_kind, count)
    as_of = as_of or dt.date.today().isoformat()
    out = out or project.out_dir / 'diligence' / 'pack'
    private = private or out.parent / f'{out.name}-private'
    if private.resolve().is_relative_to(out.resolve()):
        raise DiligenceError('the private directory must not be inside the pack: it holds the rows')
    # Only an earlier pack's proofs are replaced: a proofs folder that no pack.json claims is not ours.
    if (out / PACK_FILE).is_file():
        shutil.rmtree(out / 'proofs', ignore_errors=True)
    elif (out / 'proofs').exists() and any((out / 'proofs').iterdir()):
        raise DiligenceError(
            f"{out / 'proofs'} is not an earlier pack's: write the pack to another directory"
        )
    (out / 'proofs').mkdir(parents=True, exist_ok=True)
    private.mkdir(parents=True, exist_ok=True)
    by_key = {m.key: m for m in (mappings if mappings is not None else map_kpis(project, kpis))}
    target = project._seeded(warehouse)
    plain = project._target(warehouse) if not isinstance(target, str) else target
    texts: dict[str, str] = {}
    entries: list[dict[str, Any]] = []
    timings = {'prove': 0.0, 'bind': 0.0, 'assemble': 0.0}
    for kpi in kpis:
        entry: dict[str, Any] = {k: kpi[k] for k in ('key', 'title', 'question', 'unit', 'kind', 'standard')}
        entry['roles'], entry['scenarios'] = kpi['roles'], kpi['scenarios']
        mapping = by_key.get(kpi['key']) or KpiMapping(kpi['key'], reason='the KPI was not mapped')
        entries.append(entry)
        if mapping.column is None or mapping.period is None:
            entry.update(status='missing', reason=mapping.reason or 'nothing in the project computes it')
            continue
        entry.update(
            status='mapped',
            column=mapping.column,
            period_column=mapping.period,
            metric=_governed(project, mapping),
            mapped_by='agent' if mappings is not None else 'names',
        )
        if mapping.note:
            entry['note'] = mapping.note
        grain = 'quarterly' if 'quarter' in mapping.period.lower() else 'monthly'
        if grain != period_kind and not (period_kind == 'quarterly' and kpi['kind'] == 'stock'):
            entry.update(
                status='missing',
                reason=f'{mapping.column} is computed per {grain[:-2]}, and the pack is {period_kind}: '
                f'a {kpi["kind"]} of the period needs a model at that grain',
            )
            continue
        figures, gaps = [], []
        for period in dates:
            began = time.perf_counter()
            try:
                proved = proofs.prove(
                    project.graph,
                    project.root,
                    target,
                    project._metric_column(mapping.column),
                    {mapping.period: period},
                    as_of=as_of,
                    sign_key=sign_key,
                    settings=project._sensitivity_settings(),
                )
            except QueryError as error:
                gaps.append({'period': period, 'reason': str(error)})
                continue
            finally:
                timings['prove'] += time.perf_counter() - began
            stem = _stem(kpi['key'], period)
            proofs.write(proved, private / f'{stem}{proofs.PROOF_SUFFIX}', project.path)
            name = f'proofs/{stem}{proofs.PROOF_SUFFIX}'
            jsonio.write_text(out / name, proved.proof)
            texts[name] = proved.proof
            figures.append({'period': period, 'proof': name})
        entry['figures'], entry['gaps'] = figures, gaps
        if not figures:
            entry.update(status='missing', reason='no period could be proven: ' + gaps[0]['reason'])
            continue
        began = time.perf_counter()
        first = jsonio.loads(texts[figures[0]['proof']])
        columns = _source_columns(project.graph, first)
        values = {
            c['column']: _distinct(plain, c['column'])
            for c in columns
            if any(r.get('kind') == 'category' and _role_may_bind(r, c['name']) for r in kpi['roles'])
        }
        entry['binding'] = jsonio.loads(
            _core.diligence_bind(jsonio.dumps(kpi), jsonio.dumps(columns), jsonio.dumps(values))
        )
        entry['atlas'] = _atlas(project, entry['metric'].get('name'))
        timings['bind'] += time.perf_counter() - began
    state = proofs.code_state(project.root)
    manifest = {
        'as_of': as_of,
        'periods': period_kind,
        'period_list': dates,
        'request': {'source': request_name or 'the standard KPI list', 'kpis': [k['key'] for k in kpis]},
        'code': {**state, 'konstruct': project.graph.meta.get('konstruct_version')},
        'created': dt.datetime.now(dt.UTC).replace(microsecond=0).isoformat(),
        'kpis': entries,
        'summary': summary,
    }
    packed = Packed(
        directory=_shown(out, project.path),
        private=_shown(private, project.path),
        id='',
        signed=False,
        public_key=None,
        as_of=as_of,
        periods=period_kind,
        agent=agent,
        timings=timings,
    )
    packed._out, packed._manifest, packed._texts, packed._key = out, manifest, texts, sign_key
    assemble(packed, summary)
    packed.seconds = time.perf_counter() - started
    return packed


def assemble(packed: Packed, summary: str | None = None) -> Packed:
    """Write ``pack.json``, ``pack.md`` and ``pack.html`` of the proofs ``pack`` made, with
    ``summary`` (the agent's, rendered by the answer guard) when there is one."""
    from konstruct.outputs.diligence import html, markdown

    began = time.perf_counter()
    manifest = {**packed._manifest, 'summary': summary}
    seed = proofs.read_key(packed._key) if packed._key is not None else None
    try:
        text = _core.diligence_assemble(jsonio.dumps(manifest), jsonio.dumps(packed._texts), seed)
    except ValueError as error:
        raise DiligenceError(f'the pack cannot be assembled: {error}') from error
    out = packed._out
    jsonio.write_text(out / PACK_FILE, text)
    document = jsonio.loads(text)
    (out / 'pack.md').write_text(markdown(document), encoding='utf-8')
    (out / 'pack.html').write_text(html(document), encoding='utf-8')
    packed.id = document['id']
    packed.signed = 'signature' in document
    packed.public_key = document.get('signature', {}).get('public_key')
    packed.kpis = [_kpi_summary(k) for k in document['kpis']]
    packed.summary = summary
    packed.timings['assemble'] = packed.timings.get('assemble', 0.0) + time.perf_counter() - began
    return packed


def _role_may_bind(role: Mapping[str, Any], name: str) -> bool:
    return any(_words(str(w)) in _words(name) for w in role.get('words') or [])


def _governed(project: Project, mapping: KpiMapping) -> dict[str, Any]:
    """The governed definition of the mapped column, as the pack states it."""
    if mapping.metric:
        try:
            for metric in project.metric(mapping.metric).metrics:
                if metric.name == mapping.metric:
                    return {
                        'name': metric.name,
                        'governed': metric.source == 'definitions' and not metric.proposed,
                        'definition': metric.definition,
                        'owner': metric.owner,
                        'status': metric.status,
                        'unit': metric.unit,
                        'currency': metric.currency,
                    }
        except QueryError:
            pass
    return {'name': mapping.metric, 'governed': False, 'definition': None}


def _kpi_summary(kpi: Mapping[str, Any]) -> dict[str, Any]:
    keep = ('key', 'title', 'status', 'reason', 'column', 'figures', 'gaps', 'deviations', 'metric', 'atlas')
    found = {k: kpi[k] for k in keep if k in kpi}
    if 'figures' in found:
        found['figures'] = [
            {k: f[k] for k in ('period', 'value', 'proof', 'id', 'leaves') if k in f}
            for f in found['figures']
        ]
    return found


def _shown(path: Path, base: Path) -> str:
    resolved = path.resolve()
    return str(resolved.relative_to(base.resolve())) if resolved.is_relative_to(base.resolve()) else str(path)


# The company's answer to sample requests


def open_requests(requests: Path, private: Path) -> list[proofs.Opened]:
    """The company's side of the sampling: each ``.krequest`` the counterparty sent in
    ``requests`` answered from the committed rows in ``private``, written beside it as
    ``.kopen``."""
    found = sorted(requests.glob(f'*{proofs.REQUEST_SUFFIX}'))
    if not found:
        raise DiligenceError(f'{requests} holds no sample request ({proofs.REQUEST_SUFFIX} file)')
    opened = []
    for request in found:
        data = private / request.with_suffix(proofs.DATA_SUFFIX).name
        opened.append(proofs.open_sample(request, data, request.with_suffix(proofs.OPENINGS_SUFFIX)))
    return opened


# The counterparty's check


@dataclass
class Verified:
    """What checking a diligence pack found."""

    pack: str
    ok: bool
    headline: str
    """The first line a board member reads: how many requested KPIs are proved, and which not."""
    checks: list[dict[str, Any]]
    """The pack's own checks: structure, id and signature."""
    kpis: list[dict[str, Any]]
    """Each KPI's verdict (``verified``, ``verified_with_deviation``, ``failed`` or ``missing``),
    its figures, its problems and its deviations from the standard definition."""
    id: str | None = None
    signed: bool = False
    public_key: str | None = None
    as_of: str | None = None
    requests: list[str] = field(default_factory=list)
    """The sample requests written, to send to the company."""
    sampled: bool = False
    """Whether the company's answers to sample requests were checked."""
    accepted_unchecked: list[str] = field(default_factory=list)
    seconds: float = 0.0

    @property
    def passed(self) -> bool:
        return self.ok

    def to_dict(self) -> dict[str, Any]:
        return {
            'format_version': FORMAT_VERSION,
            'pack': self.pack,
            'ok': self.ok,
            'headline': self.headline,
            'id': self.id,
            'signed': self.signed,
            'public_key': self.public_key,
            'as_of': self.as_of,
            'checks': self.checks,
            'kpis': self.kpis,
            'requests': self.requests,
            'sampled': self.sampled,
            'accepted_unchecked': self.accepted_unchecked,
            'seconds': round(self.seconds, 3),
        }

    def text(self, style: Style | None = None) -> str:
        names = {
            'verified': 'verified',
            'verified_with_deviation': 'verified, with deviation',
            'failed': 'FAILED',
            'missing': 'missing',
        }
        lines = [self.headline, '']
        for check in self.checks:
            lines.append(f'  {check["name"]:<10} {check["status"]:<5} {check["message"]}')
        lines.append('')
        for kpi in self.kpis:
            figures = kpi.get('figures') or []
            last = figures[-1] if figures else None
            value = f'  {last["value"]} for {last["period"]}, {len(figures)} period(s)' if last else ''
            lines.append(f'{kpi["title"]}: {names.get(kpi["verdict"], kpi["verdict"])}{value}')
            if kpi['verdict'] == 'missing':
                lines.append(f'    {kpi.get("reason")}')
            for problem in (kpi.get('problems') or [])[:6]:
                lines.append(f'    {problem}')
            for scenario in (kpi.get('deviations') or {}).get('scenarios', []):
                if scenario['status'] == 'differs':
                    lines.append(f'    differs from the standard: {scenario["detail"]}')
        if self.accepted_unchecked:
            lines += ['', 'Accepted without checking:', *(f'  {item}' for item in self.accepted_unchecked)]
        if self.requests:
            lines += [
                '',
                f'Wrote {len(self.requests)} sample request(s) beside the proofs: send them to the company, '
                'which answers with `konstruct diligence open`, then run this again with --data.',
            ]
        elif not self.sampled:
            lines += [
                '',
                'No rows were sampled: --sample N asks the company to open rows of each proof.',
            ]
        return '\n'.join(lines)

    def __str__(self) -> str:
        return self.text()


def _inside(base: Path, name: str) -> Path | None:
    """``name`` under ``base``, or None when it would leave it: a pack names its own files."""
    if not isinstance(name, str) or not name or '\\' in name or name.startswith('/'):
        return None
    path = (base / name).resolve()
    return path if path.is_relative_to(base.resolve()) else None


def verify(
    directory: str | Path,
    *,
    public_key: str | None = None,
    sample: int | None = None,
    method: str = 'both',
    seed: str | None = None,
    data: str | Path | None = None,
    accept: Sequence[str] = (),
    allow_unsigned: bool = False,
    allow_key_file: bool = False,
) -> Verified:
    """Check a diligence pack without the company's data: every proof's audit, the pack's id and
    signature, each figure against its proof, the deviations against this Konstruct's standard
    definitions, and a verdict per KPI.

    Raises:
        DiligenceError: The directory holds no ``pack.json``.
    """
    started = time.perf_counter()
    base = Path(directory)
    if base.is_file():
        base = base.parent
    pack_path = base / PACK_FILE
    try:
        text = proofs._read_text(pack_path, 16 << 20, 'a diligence pack')
    except QueryError as error:
        raise DiligenceError(f'{base} holds no pack.json: {error}') from error
    key = proofs.public_key_text(public_key, allow_file=allow_key_file) if public_key else None
    try:
        document = jsonio.loads(text)
    except ValueError:
        document = {}
    texts: dict[str, str] = {}
    audits: dict[str, Any] = {}
    requests: list[str] = []
    accepted: list[str] = []
    kpis = document.get('kpis') if isinstance(document, dict) else None
    for kpi in kpis if isinstance(kpis, list) else []:
        for figure in (kpi.get('figures') or []) if isinstance(kpi, dict) else []:
            name = figure.get('proof') if isinstance(figure, dict) else None
            if not isinstance(name, str):
                continue
            path = _inside(base, name)
            if path is None or not path.is_file() or name in texts:
                continue
            texts[name] = proofs._read_text(path, proofs.PROOF_MAX, 'a proof')
            try:
                audited = proofs.audit(
                    path,
                    public_key=key,
                    sample=sample if data is None else None,
                    method=method,
                    seed=seed,
                    data=Path(data) if data is not None else None,
                    accept=accept,
                )
            except QueryError as error:
                audits[name] = {
                    'ok': False,
                    'checks': [{'name': 'audit', 'status': 'fail', 'message': str(error)}],
                }
                continue
            audits[name] = audited.to_dict()
            if audited.request:
                requests.append(audited.request)
            accepted += [f'{name}: {a}' for a in audited.accepted_unchecked]
    report = jsonio.loads(
        _core.diligence_verify(text, jsonio.dumps(texts), jsonio.dumps(audits), key, allow_unsigned)
    )
    return Verified(
        pack=str(base),
        ok=bool(report['ok']),
        headline=report['headline'],
        checks=report['checks'],
        kpis=report['kpis'],
        id=report.get('id'),
        signed=bool(report.get('signed')),
        public_key=report.get('public_key'),
        as_of=report.get('as_of'),
        requests=requests,
        sampled=data is not None,
        accepted_unchecked=accepted,
        seconds=time.perf_counter() - started,
    )


# The handshake against the counterparty's own records


@dataclass
class Matched:
    """What a counterparty learned from a handshake of the company's customers against its own
    records, set beside the revenue the pack proves."""

    count: int | None
    """How many of the customers the company offered are in the counterparty's records; None when
    fewer than the minimum overlap."""
    total: str | None
    """The counterparty's own total over those customers, in its records' unit."""
    revenue: str | None = None
    """The revenue the pack proves for its latest period."""
    period: str | None = None
    share: float | None = None
    """``total`` over ``revenue``: how much of the proven revenue the counterparty's records
    account for in the customers both hold."""
    pack: str | None = None
    pack_id: str | None = None
    handshake: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            'format_version': FORMAT_VERSION,
            'count': self.count,
            'total': self.total,
            'revenue': self.revenue,
            'period': self.period,
            'share': self.share,
            'pack': self.pack,
            'pack_id': self.pack_id,
            'handshake': self.handshake,
        }

    def text(self, style: Style | None = None) -> str:
        if self.count is None:
            return 'The overlap is below the minimum, so neither side learns its size.'
        lines = [f'Your records hold {self.count} of the customers the company offered.']
        if self.total is not None:
            lines.append(f'Your own total for them is {self.total}.')
        if self.share is not None:
            lines.append(
                f'That is {self.share:.1%} of the revenue the pack proves for {self.period} ({self.revenue}); '
                'check the pack itself with `konstruct diligence verify`.'
            )
        return '\n'.join(lines)

    def __str__(self) -> str:
        return self.text()


def compare_match(result: Any, directory: str | Path | None = None) -> Matched:
    """A handshake's result (:class:`konstruct.analysis.handshake.HandshakeResult`) beside the
    revenue the pack in ``directory`` proves for its latest period, when there is a pack."""
    matched = Matched(result.count, result.sum, handshake=result.to_dict())
    if directory is None:
        return matched
    base = Path(directory)
    base = base.parent if base.is_file() else base
    try:
        document = jsonio.loads(proofs._read_text(base / PACK_FILE, 16 << 20, 'a diligence pack'))
    except (QueryError, ValueError) as error:
        raise DiligenceError(f'{base} holds no readable pack.json: {error}') from error
    matched.pack, matched.pack_id = str(base), document.get('id')
    for kpi in document.get('kpis') or []:
        if kpi.get('key') == 'revenue' and kpi.get('figures'):
            latest = kpi['figures'][-1]
            matched.revenue, matched.period = str(latest['value']), str(latest['period'])
    if matched.total is not None and matched.revenue:
        from decimal import Decimal, InvalidOperation

        try:
            proven = Decimal(matched.revenue)
            if proven:
                matched.share = float(Decimal(matched.total) / proven)
        except InvalidOperation:
            pass
    return matched

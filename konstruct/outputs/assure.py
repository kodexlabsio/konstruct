"""An audit, from assure.json: as Markdown, and as one offline HTML page in the house style of
Konstruct's views.

The first line is the opinion a board reads. Each statement line links to its proof, and each
finding to the proof, openings, sample or receipt that shows it; the sample's and the
reconciliations' arithmetic is written out.
"""

from __future__ import annotations

from collections.abc import Mapping
from html import escape
from typing import Any

from konstruct.outputs.briefing import _THEME, _house
from konstruct.outputs.diligence import _STYLE, shown

__all__ = ['html', 'markdown']

LIMITS = (
    "This audit proves that each statement line is what the company's stated definition gives over "
    'the rows it committed to, samples and vouches those rows, tests the journal and reconciles two '
    'lines to totals a counterparty confirmed. It is not a statutory audit opinion given by a licensed '
    'firm, and it does not show that rows left out of the warehouse would have been found, or that the '
    'evidence it vouches to is genuine.'
)


def _links(finding: Mapping[str, Any]) -> list[tuple[str, str]]:
    return [(k, str(v)) for k, v in (finding.get('links') or {}).items() if isinstance(v, str)]


def _narrative(data: Mapping[str, Any]) -> list[tuple[str, str]]:
    narrative = data.get('narrative') or {}
    titles = {'lead': 'The lead', 'substantive': 'Substantive testing', 'controls': 'Controls testing'}
    return [(titles[k], str(narrative[k])) for k in titles if narrative.get(k)]


def markdown(data: Mapping[str, Any]) -> str:
    """The audit as Markdown, every figure and finding linked to what shows it."""
    opinion = data.get('opinion') or {}
    lines = [
        str(opinion.get('line', '')),
        '',
        '# Audit',
        '',
        f'Period {data.get("period")} to {data.get("period_end")}; materiality {shown(data.get("materiality"), None)} '
        f'at {float(data.get("confidence") or 0) * 100:.0f}% confidence. Audit id `{data.get("id")}`; '
        + ('signed.' if data.get('signature') else 'not signed.'),
        'Check it with `konstruct assure verify`.',
        '',
    ]
    for title, text in _narrative(data):
        lines += [f'## {title}', '', text, '']
    lines += ['## Statement lines', '', '| Line | Figure | Rows | Proof |', '|---|---|---|---|']
    for line in data.get('lines') or []:
        if line.get('status') == 'proved':
            figure = line.get('figure') or {}
            lines.append(
                f'| {line["title"]} | {shown(figure.get("value"), None)} | {figure.get("leaves")} | '
                f'[{line["proof"]}]({line["proof"]}) |'
            )
        else:
            lines.append(f'| {line["title"]} | not proved: {line.get("reason")} | | |')
    lines += ['', '## Findings', '']
    for finding in data.get('findings') or []:
        links = ', '.join(f'[{k}]({v})' for k, v in _links(finding))
        lines.append(f'- **{finding["id"]}. {finding["title"]}** <a id="{finding["id"]}"></a>')
        if finding.get('detail'):
            lines.append(f'  {finding["detail"]}')
        if links:
            lines.append(f'  Shown by: {links}.')
    if not data.get('findings'):
        lines.append('No finding.')
    sampling = data.get('sampling')
    if sampling:
        lines += [
            '',
            '## The sample',
            '',
            '```text',
            *sampling['plan']['arithmetic'],
            *sampling['evaluation']['arithmetic'],
            '```',
        ]
        lines.append(f'Openings: [{sampling["openings"]}]({sampling["openings"]}).')
    for rec in data.get('reconciliations') or []:
        lines += [
            '',
            f'## Reconciliation of {str(rec["title"]).lower()}',
            '',
            '```text',
            *rec['result']['arithmetic'],
            '```',
        ]
        lines.append(
            f'{rec["matched_count"]} item(s) confirmed. Receipt: [{rec["receipt"]}]({rec["receipt"]}).'
        )
    lines += ['', '## Opinion', '', str(opinion.get('line', '')), '']
    lines += ['## What this audit does not establish', '', LIMITS, '']
    return '\n'.join(lines)


def _a(path: str) -> str:
    return f'<a href="{escape(path)}">{escape(path)}</a>'


def html(data: Mapping[str, Any]) -> str:
    """The audit as one HTML page that needs no network."""
    opinion = data.get('opinion') or {}
    kind = 'ok' if opinion.get('kind') == 'unmodified' else 'differs'
    parts = [
        '<!doctype html><html lang="en"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        '<title>Audit</title>',
        _THEME,
        f'<style>{_house()}{_STYLE}</style></head><body><main>',
        f'<p class="kpi {kind}" id="opinion"><strong>{escape(str(opinion.get("line", "")))}</strong></p>',
        '<h1>Audit</h1>',
        f'<p class="meta">Period {escape(str(data.get("period")))} to {escape(str(data.get("period_end")))}; '
        f'materiality {escape(shown(data.get("materiality"), None))}. Audit id <code>{escape(str(data.get("id")))}</code>; '
        + ('signed' if data.get('signature') else 'not signed')
        + '. Check it with <code>konstruct assure verify</code>.</p>',
    ]
    for title, text in _narrative(data):
        parts.append(f'<h2>{escape(title)}</h2><p>{escape(text)}</p>')
    parts.append(
        '<h2>Statement lines</h2><div class="scroll"><table><tr><th>Line</th><th>Figure</th><th>Rows</th><th>Proof</th></tr>'
    )
    for line in data.get('lines') or []:
        if line.get('status') == 'proved':
            figure = line.get('figure') or {}
            parts.append(
                f'<tr><td>{escape(str(line["title"]))}</td><td><a class="num" href="{escape(line["proof"])}">'
                f'{escape(shown(figure.get("value"), None))}</a></td><td>{escape(str(figure.get("leaves")))}</td>'
                f'<td>{_a(line["proof"])}</td></tr>'
            )
        else:
            parts.append(
                f'<tr><td>{escape(str(line["title"]))}</td><td class="missing" colspan="3">not proved: '
                f'{escape(str(line.get("reason")))}</td></tr>'
            )
    parts.append('</table></div><h2>Findings</h2>')
    for finding in data.get('findings') or []:
        links = ', '.join(f'{escape(k)} {_a(v)}' for k, v in _links(finding))
        parts.append(
            f'<section class="kpi" id="{escape(finding["id"])}"><h3>{escape(finding["id"])}. '
            f'{escape(str(finding["title"]))}</h3><p>{escape(str(finding.get("detail") or ""))}</p>'
            + (f'<p class="meta">Shown by: {links}.</p>' if links else '')
            + '</section>'
        )
    if not data.get('findings'):
        parts.append('<p>No finding.</p>')
    sampling = data.get('sampling')
    if sampling:
        arithmetic = [*sampling['plan']['arithmetic'], *sampling['evaluation']['arithmetic']]
        parts.append(
            f'<h2 id="sample">The sample</h2><pre>{escape(chr(10).join(arithmetic))}</pre>'
            f'<p class="meta">Openings: {_a(sampling["openings"])}.</p>'
        )
    for rec in data.get('reconciliations') or []:
        parts.append(
            f'<h2 id="reconciliation-{escape(rec["name"])}">Reconciliation of {escape(str(rec["title"]).lower())}</h2>'
            f'<pre>{escape(chr(10).join(rec["result"]["arithmetic"]))}</pre>'
            f'<p class="meta">{escape(str(rec["matched_count"]))} item(s) confirmed. Receipt: {_a(rec["receipt"])}.</p>'
        )
    parts.append(f'<footer>{escape(LIMITS)}</footer></main></body></html>')
    return ''.join(parts)

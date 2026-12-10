"""A diligence pack, from pack.json: as Markdown, and as one offline HTML page in the house style
of Konstruct's views.

Every figure links to its proof file, and each KPI has anchors for its definition, its deviation
from the standard definition and its lineage, which the figure's row links to. The figures are the
proofs' results as they state them; a ratio is also shown as a percentage of the same value.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from html import escape
from typing import Any

from konstruct.outputs.briefing import _THEME, _house

__all__ = ['html', 'markdown', 'shown']


def shown(value: Any, unit: Any) -> str:
    """A proven value as a reader expects it: a ratio as a percentage, an amount with separators.
    The digits are the proof's; only their presentation changes."""
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return str(value)
    if unit == 'ratio':
        return f'{number * 100:.2f}%'
    if number == number.to_integral_value():
        return f'{number:,.0f}'
    return f'{number:,.2f}'


def _intro(data: Mapping[str, Any]) -> list[str]:
    kpis = data.get('kpis') or []
    mapped = sum(1 for k in kpis if k.get('status') == 'mapped')
    signed = 'signed' if data.get('signature') else 'not signed'
    return [
        f'As of {data.get("as_of")}, {data.get("periods")}. {mapped} of {len(kpis)} requested KPIs are '
        f"computed from the company's own code and proven; the pack is {signed}.",
        f'Pack id `{data.get("id")}`. Check it with `konstruct diligence verify`.',
    ]


def _deviations(kpi: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return list((kpi.get('deviations') or {}).get('scenarios') or [])


# Markdown


def markdown(data: Mapping[str, Any]) -> str:
    """The pack as Markdown, every figure a link to its proof."""
    lines = ['# Diligence pack', '', *_intro(data), '']
    if data.get('summary'):
        lines += ['## Summary', '', str(data['summary']), '']
    lines += ['## KPIs', '', '| KPI | Latest figure | Status |', '|---|---|---|']
    for kpi in data.get('kpis') or []:
        key = kpi['key']
        if kpi.get('status') != 'mapped':
            lines.append(f'| {kpi["title"]} | none | missing: {kpi.get("reason")} |')
            continue
        figure = (kpi.get('figures') or [{}])[-1]
        differs = (kpi.get('deviations') or {}).get('differs', 0)
        status = f'[departs from the standard](#{key}-deviation)' if differs else 'as the standard'
        lines.append(
            f'| [{kpi["title"]}](#{key}) | [{shown(figure.get("value"), kpi.get("unit"))}]({figure.get("proof")}) '
            f'({figure.get("period")}) | {status} |'
        )
    for kpi in data.get('kpis') or []:
        lines += ['', f'## {kpi["title"]}', '', f'<a id="{kpi["key"]}"></a>', '']
        if kpi.get('question'):
            lines += [f'*{kpi["question"]}*', '']
        if kpi.get('status') != 'mapped':
            lines += [f'Missing: {kpi.get("reason")}', '']
            continue
        key = kpi['key']
        lines += ['| Period | Figure | Proof | Rows committed |', '|---|---|---|---|']
        for figure in kpi.get('figures') or []:
            lines.append(
                f'| {figure["period"]} | [{shown(figure["value"], kpi.get("unit"))}]({figure["proof"]}) '
                f'([definition](#{key}-definition), [deviation](#{key}-deviation), [lineage](#{key}-lineage)) '
                f'| `{str(figure["id"])[:16]}` | {figure.get("leaves")} |'
            )
        for gap in kpi.get('gaps') or []:
            lines.append(f'| {gap["period"]} | none | {gap["reason"]} | |')
        metric = kpi.get('metric') or {}
        definition = kpi.get('definition') or {}
        lines += ['', f'<a id="{key}-definition"></a>', '', '### Definition', '']
        governed = 'a governed definition' if metric.get('governed') else 'no governed definition'
        lines.append(
            f"The company's column `{kpi.get('column')}`, {governed}"
            + (
                f' ({metric.get("name")}, {metric.get("status")}, owned by {metric.get("owner")}): '
                f'{metric.get("definition")}'
                if metric.get('governed')
                else '.'
            )
        )
        lines += ['', f'Formula, down to source columns: `{definition.get("composed")}`']
        if definition.get('filters'):
            lines.append(f'Rows kept only where: `{" AND ".join(definition["filters"])}`')
        lines += [
            '',
            f'Standard definition: {kpi.get("standard") or "none: the request names it, the standard list does not"}',
        ]
        lines += ['', f'<a id="{key}-deviation"></a>', '', '### Deviation from the standard definition', '']
        scenarios = _deviations(kpi)
        if not scenarios:
            lines.append('No scenario of the standard can be run through this formula.')
        for scenario in scenarios:
            lines.append(f'- {scenario["status"].replace("_", " ")}: {scenario["detail"]}')
        atlas = kpi.get('atlas')
        if atlas:
            lines += [
                '',
                f'In the definition atlas, {atlas["projects"]} public projects define {atlas["concept"]}; '
                f'the most common definition is {atlas.get("common") or "none"}.',
            ]
        lines += ['', f'<a id="{key}-lineage"></a>', '', '### Lineage', '']
        lines.append('Source columns: ' + ', '.join(f'`{s}`' for s in definition.get('sources') or []))
        if definition.get('joins'):
            lines.append('Joins: ' + ', '.join(f'`{j}`' for j in definition['joins']))
    lines += [
        '',
        '## What this pack does not show',
        '',
        'A proof binds the company to the rows it committed to; it does not show that no row that '
        "should have counted was left out, that the rows are the warehouse's, or that the formula is "
        'the one the business meant. Run `konstruct diligence verify --sample N` to have rows opened, '
        'and `konstruct diligence match` to check customers against your own records.',
        '',
    ]
    return '\n'.join(lines)


# HTML

_STYLE = """
*{box-sizing:border-box}
body{margin:0;background:var(--ground);color:var(--text);font:500 15px/1.6 var(--font-sans);
-webkit-font-smoothing:antialiased}
main{max-width:920px;margin:0 auto;padding:40px 20px 80px}
h1{font-size:28px;margin:0 0 8px}h2{font-size:19px;margin:36px 0 12px}h3{font-size:15px;margin:20px 0 8px}
a{color:var(--accent);text-underline-offset:3px}a:hover{color:var(--accent-hover)}
.meta{color:var(--text-3)}
.kpi{background:var(--card);border:1px solid var(--card-border);border-radius:var(--radius-card);
padding:14px 18px;margin:14px 0}
.kpi:target,section:target{outline:2px solid var(--accent);border-radius:var(--radius-card)}
.badge{display:inline-block;border-radius:var(--radius-pill);padding:1px 9px;font-size:12px;
border:1px solid var(--card-border);margin-right:6px}
.ok{color:var(--ok)}.differs{color:var(--warning)}.missing{color:var(--t-window)}
a.num{font-family:var(--font-mono);font-weight:600;text-decoration:none;border-bottom:1px dotted var(--accent)}
pre,code{font-family:var(--font-mono);font-size:13px}
pre{background:var(--code);border:1px solid var(--card-border);border-radius:8px;padding:10px;overflow:auto;
white-space:pre-wrap}
.scroll{overflow-x:auto}
table{border-collapse:collapse;font-size:13px;margin:8px 0}
th,td{border-bottom:1px solid var(--rule);padding:4px 10px;text-align:left;vertical-align:top}
footer{margin-top:40px;color:var(--text-3);font-size:13px}
@media (max-width:600px){main{padding:24px 16px 60px}}
"""


def _code(text: Any) -> str:
    return f'<code>{escape(str(text))}</code>'


def _html_kpi(kpi: Mapping[str, Any]) -> str:
    key = escape(str(kpi['key']))
    title = escape(str(kpi['title']))
    parts = [f'<section class="kpi" id="{key}"><h2>{title}</h2>']
    if kpi.get('question'):
        parts.append(f'<p class="meta">{escape(str(kpi["question"]))}</p>')
    if kpi.get('status') != 'mapped':
        parts.append(
            f'<p><span class="badge missing">missing</span>{escape(str(kpi.get("reason")))}</p></section>'
        )
        return ''.join(parts)
    unit = kpi.get('unit')
    rows = [
        f'<tr><td>{escape(f["period"])}</td><td><a class="num" href="{escape(f["proof"])}">'
        f'{escape(shown(f["value"], unit))}</a></td><td><a href="#{key}-definition">definition</a>, '
        f'<a href="#{key}-deviation">deviation</a>, <a href="#{key}-lineage">lineage</a></td>'
        f'<td>{_code(str(f["id"])[:16])}</td><td>{escape(str(f.get("leaves")))}</td></tr>'
        for f in kpi.get('figures') or []
    ]
    rows += [
        f'<tr><td>{escape(g["period"])}</td><td colspan="4" class="meta">no figure: {escape(g["reason"])}</td></tr>'
        for g in kpi.get('gaps') or []
    ]
    parts.append(
        '<div class="scroll"><table><tr><th>Period</th><th>Figure</th><th>See</th><th>Proof id</th>'
        f'<th>Rows committed</th></tr>{"".join(rows)}</table></div>'
    )
    metric = kpi.get('metric') or {}
    definition = kpi.get('definition') or {}
    parts.append(f'<section id="{key}-definition"><h3>Definition</h3>')
    parts.append(f"<p>The company's column {_code(kpi.get('column'))}")
    if metric.get('governed'):
        parts.append(
            f', the governed definition <strong>{escape(str(metric.get("name")))}</strong> '
            f'({escape(str(metric.get("status")))}, owned by {escape(str(metric.get("owner")))}): '
            f'{escape(str(metric.get("definition")))}</p>'
        )
    else:
        parts.append(', with no governed definition.</p>')
    parts.append(f'<pre>{escape(str(definition.get("composed")))}</pre>')
    if definition.get('filters'):
        parts.append(f'<p>Rows kept only where {_code(" AND ".join(definition["filters"]))}</p>')
    parts.append(
        f'<p><strong>Standard definition.</strong> {escape(str(kpi.get("standard") or "none"))}</p></section>'
    )
    parts.append(f'<section id="{key}-deviation"><h3>Deviation from the standard definition</h3><ul>')
    for scenario in _deviations(kpi):
        status = scenario['status']
        css = 'ok' if status == 'agrees' else 'differs' if status == 'differs' else 'meta'
        parts.append(
            f'<li><span class="badge {css}">{escape(status.replace("_", " "))}</span>'
            f'{escape(scenario["detail"])}</li>'
        )
    parts.append('</ul>')
    atlas = kpi.get('atlas')
    if atlas:
        parts.append(
            f'<p class="meta">In the definition atlas, {escape(str(atlas["projects"]))} public projects define '
            f'{escape(str(atlas["concept"]))}; the most common definition is {escape(str(atlas.get("common")))}.</p>'
        )
    parts.append(f'</section><section id="{key}-lineage"><h3>Lineage</h3><p>Source columns: ')
    parts.append(', '.join(_code(s) for s in definition.get('sources') or []) + '</p>')
    if definition.get('joins'):
        parts.append('<p>Joins: ' + ', '.join(_code(j) for j in definition['joins']) + '</p>')
    parts.append('</section></section>')
    return ''.join(parts)


def html(data: Mapping[str, Any]) -> str:
    """The pack as one HTML page that needs no network."""
    intro = _intro(data)
    parts = [
        '<!doctype html><html lang="en"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        '<title>Diligence pack</title>',
        _THEME,
        f'<style>{_house()}{_STYLE}</style></head><body><main>',
        '<h1>Diligence pack</h1>',
        f'<p>{escape(intro[0])}</p>',
        f'<p class="meta">Pack id {_code(data.get("id"))}. Check it with {_code("konstruct diligence verify")}.</p>',
    ]
    if data.get('summary'):
        parts.append(f'<h2>Summary</h2><p>{escape(str(data["summary"]))}</p>')
    parts += [_html_kpi(k) for k in data.get('kpis') or []]
    parts.append(
        '<footer>A proof binds the company to the rows it committed to. It does not show that no row '
        "that should have counted was left out, that the rows are the warehouse's, or that the formula "
        'is the one the business meant.</footer></main></body></html>'
    )
    return ''.join(parts)

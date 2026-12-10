"""The crew's briefing, from crew.json: as Markdown, and as one offline HTML page in the house style
of Konstruct's views (their fonts and colour tokens, taken from the built view).

Every number links to its receipt, the result that computed it; every claim shows the agent that
made it and the Auditor's verdict; struck claims are listed apart with the reason, their numbers
marked as not verified.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from functools import cache
from html import escape
from importlib import resources
from typing import Any

__all__ = ['html', 'markdown']

ROWS = 10
"""The rows of each result a receipt shows."""


def _title(role: str) -> str:
    return str(role).capitalize()


def _linked(claim: Mapping[str, Any], link: Any) -> str:
    """The claim's text with each number replaced by ``link(text, result)``, the rest by
    ``plain(text)``."""
    text = str(claim.get('text') or '')
    numbers = sorted(claim.get('numbers') or [], key=lambda n: n['start'])
    out: list[str] = []
    at = 0
    for number in numbers:
        start, end = int(number['start']), int(number['end'])
        if start < at or end > len(text):
            continue
        out.append(link(text[at:start], None))
        results = number.get('results') or []
        out.append(link(text[start:end], results[0] if results else None))
        at = end
    out.append(link(text[at:], None))
    return ''.join(out)


def _counts(data: Mapping[str, Any]) -> str:
    summary = data.get('summary') or {}
    line = (
        f'{summary.get("passed", 0)} of {summary.get("claims", 0)} claim(s) passed by the Auditor, '
        f'{summary.get("struck", 0)} struck; {summary.get("results", 0)} result(s) computed'
    )
    if summary.get('stale_memory'):
        line += f'; {summary["stale_memory"]} memory item(s) caught stale'
    return line + '.'


def _spend(data: Mapping[str, Any]) -> str:
    spend = data.get('spend') or {}
    cost = spend.get('cost_usd')
    shown = 'unknown cost' if cost is None else f'about ${cost:.2f}'
    return (
        f'{spend.get("requests", 0)} request(s), {spend.get("tokens", 0):,} tokens ({shown}), '
        f'{spend.get("tool_calls", 0)} tool call(s), {spend.get("delegations", 0)} delegation(s); '
        f'model {data.get("model")}, effort {data.get("effort")}'
    )


def _claims(data: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return [c for r in data.get('reports') or [] for c in r.get('claims') or []] + list(
        data.get('briefing') or []
    )


def _cell(value: Any) -> str:
    if value is None:
        return ''
    if isinstance(value, float):
        return f'{value:.12g}'
    return str(value)


# Markdown


def _md_escape(text: str) -> str:
    return text.replace('[', '\\[').replace(']', '\\]')


def _md_claim(claim: Mapping[str, Any]) -> str:
    def link(text: str, result: str | None) -> str:
        return f'[{text}](#{result})' if result else text

    by = f'{_title(claim["role"])}, passed by the Auditor ({claim["id"]})'
    return f'- {_linked(claim, link)}  \n  _{by}_'


def markdown(data: Mapping[str, Any]) -> str:
    """The briefing of a crew.json, as Markdown."""
    label = 'Question' if data.get('kind') == 'ask' else 'Event'
    lines = ['# Crew briefing', '', f'**{label}:** {data.get("request", "")}', '']
    status = data.get('status')
    lines.append(f'Status: {status}' + (f' ({data["reason"]})' if data.get('reason') else '') + '.')
    lines += [_counts(data), '']
    passed = [c for c in data.get('briefing') or [] if c.get('status') == 'passed']
    if passed:
        lines += ['## Briefing', '']
        lines += [_md_claim(c) for c in passed]
        lines.append('')
    for report in data.get('reports') or []:
        shown = [c for c in report.get('claims') or [] if c.get('status') == 'passed']
        lines += [f'## {_title(report["role"])}', '', f'Task: {report.get("task", "")}', '']
        if report.get('reason'):
            lines += [f'Ended: {report["status"]} ({report["reason"]}).', '']
        lines += [_md_claim(c) for c in shown] or ['- Nothing passed the Auditor.']
        lines.append('')
    stale = (data.get('memory') or {}).get('stale') or []
    if stale:
        lines += ['## Memory caught stale', '']
        for item in stale:
            lines.append(f'- `{item["item"]}` ({item["kind"]}, {item["settled"]}): {item["about"]}')
            lines += [f'  - {why}' for why in item.get('changed') or []]
        lines.append('')
    struck = [c for c in _claims(data) if c.get('status') == 'struck']
    if struck:
        lines += ['## Struck by the Auditor', '']
        for claim in struck:
            lines.append(f'- ~~{_md_escape(str(claim.get("text") or claim.get("template")))}~~  ')
            lines.append(
                f'  _{_title(claim["role"])} ({claim["id"]}): {"; ".join(claim.get("reasons") or [])}_'
            )
        lines.append('')
    change = data.get('change')
    if change:
        lines += ['## Proposed change', '', f'Status: {change["status"]}.', '']
        if change.get('files'):
            lines.append('Files: ' + ', '.join(f'`{f}`' for f in change['files']))
        if change.get('patch'):
            lines.append('The patch is in `change.patch` and its description in `pr.md`.')
        for problem in change.get('problems') or []:
            lines.append(f'- {problem}')
        lines.append('')
    results = data.get('results') or []
    if results:
        lines += ['## Receipts', '']
        for result in results:
            lines += _md_receipt(result)
    lines += ['---', '', _spend(data), '']
    return '\n'.join(lines)


def _md_receipt(result: Mapping[str, Any]) -> list[str]:
    check = result.get('check') or {}
    lines = [
        f'### {result["id"]}',
        '',
        f'<a id="{result["id"]}"></a>Computed for the {_title(result.get("agent") or "crew")}'
        + (f': {result["purpose"]}' if result.get('purpose') else '')
        + f'. check_sql {"passed" if check.get("passed") else "did not pass"}; read {result.get("how")} '
        f'from {result.get("engine") or "the project"}.',
        '',
        '```sql',
        str(result.get('sql') or '').strip(),
        '```',
        '',
    ]
    columns = list(result.get('columns') or [])
    rows = list(result.get('rows') or [])[:ROWS]
    if columns:
        lines.append('| ' + ' | '.join(columns) + ' |')
        lines.append('|' + '---|' * len(columns))
        lines += ['| ' + ' | '.join(_cell(v) for v in row) + ' |' for row in rows]
        lines.append('')
    if result.get('lineage'):
        lines += ['Reads: ' + ', '.join(f'`{s}`' for s in result['lineage'][:20]), '']
    for name, why in (result.get('uncitable') or {}).items():
        lines += [f'Not citable: {name} {why}.', '']
    return lines


# HTML


@cache
def _house() -> str:
    """The fonts and colour tokens of the built views: the CSS before their own rules."""
    page = resources.files('konstruct.outputs').joinpath('views', 'gate.html').read_text(encoding='utf-8')
    start = page.find('>', page.find('<style')) + 1
    end = page.find('*{box-sizing', start)
    if start <= 0 or end < 0:
        raise RuntimeError('konstruct/outputs/views/gate.html is not a view build; run `pnpm build`')
    return page[start:end]


_STYLE = """
*{box-sizing:border-box}
body{margin:0;background:var(--ground);color:var(--text);font:500 15px/1.6 var(--font-sans);
-webkit-font-smoothing:antialiased}
main{max-width:860px;margin:0 auto;padding:40px 20px 80px}
h1{font-size:28px;margin:0 0 8px}h2{font-size:19px;margin:36px 0 12px}h3{font-size:15px;margin:20px 0 8px}
a{color:var(--accent);text-underline-offset:3px}a:hover{color:var(--accent-hover)}
.meta{color:var(--text-3)}
.claim{background:var(--card);border:1px solid var(--card-border);border-radius:var(--radius-card);
padding:14px 16px;margin:10px 0}
.claim p{margin:0 0 6px}
.by{font-size:13px;color:var(--text-3)}
.badge{display:inline-block;border-radius:var(--radius-pill);padding:1px 9px;font-size:12px;
border:1px solid var(--card-border);margin-right:6px}
.passed{color:var(--ok)}.struck{color:var(--t-window)}.stale{color:var(--warning)}
del{text-decoration-color:var(--t-window)}
a.num{font-family:var(--font-mono);font-weight:600;text-decoration:none;
border-bottom:1px dotted var(--accent)}
pre,code{font-family:var(--font-mono);font-size:13px}
pre{background:var(--code);border:1px solid var(--card-border);border-radius:8px;padding:10px;overflow:auto}
table{border-collapse:collapse;font-size:13px;margin:8px 0}
th,td{border-bottom:1px solid var(--rule);padding:4px 10px;text-align:left}
.receipt:target{outline:2px solid var(--accent);border-radius:var(--radius-card)}
footer{margin-top:40px;color:var(--text-3);font-size:13px}
@media (max-width:600px){main{padding:24px 16px 60px}}
"""

_THEME = (
    "<script>try{if(matchMedia('(prefers-color-scheme: light)').matches)"
    "document.documentElement.dataset.theme='light'}catch(e){}</script>"
)


def _html_claim(claim: Mapping[str, Any], passed: bool) -> str:
    def link(text: str, result: str | None) -> str:
        shown = escape(text)
        return f'<a class="num" href="#receipt-{escape(result)}">{shown}</a>' if result else shown

    body = _linked(claim, link) if passed else escape(str(claim.get('text') or claim.get('template')))
    verdict = (
        '<span class="badge passed">Auditor: passed</span>'
        if passed
        else '<span class="badge struck">Auditor: struck</span>'
    )
    text = f'<p>{body}</p>' if passed else f'<p><del>{body}</del></p>'
    why = '' if passed else f' {escape("; ".join(claim.get("reasons") or []))}'
    return (
        f'<div class="claim" id="claim-{escape(claim["id"])}">{text}<div class="by">{verdict}'
        f'<span class="badge">{escape(_title(claim["role"]))}</span>{escape(claim["id"])}{why}</div></div>'
    )


def _html_receipt(result: Mapping[str, Any]) -> str:
    check = result.get('check') or {}
    columns = list(result.get('columns') or [])
    rows: Sequence[Sequence[Any]] = list(result.get('rows') or [])[:ROWS]
    table = ''
    if columns:
        head = ''.join(f'<th>{escape(str(c))}</th>' for c in columns)
        body = ''.join(
            '<tr>' + ''.join(f'<td>{escape(_cell(v))}</td>' for v in row) + '</tr>' for row in rows
        )
        table = f'<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>'
    reads = ', '.join(f'<code>{escape(s)}</code>' for s in (result.get('lineage') or [])[:20])
    barred = ''.join(
        f'<p class="struck">Not citable: {escape(str(k))} {escape(str(v))}.</p>'
        for k, v in (result.get('uncitable') or {}).items()
    )
    verdict = 'passed' if check.get('passed') else 'did not pass'
    purpose = f': {escape(str(result["purpose"]))}' if result.get('purpose') else ''
    return (
        f'<section class="claim receipt" id="receipt-{escape(str(result["id"]))}">'
        f'<h3>{escape(str(result["id"]))}</h3>'
        f'<p class="meta">Computed for the {escape(_title(result.get("agent") or "crew"))}{purpose}. '
        f'check_sql {verdict}; read {escape(str(result.get("how") or ""))}.</p>'
        f'<pre><code>{escape(str(result.get("sql") or "").strip())}</code></pre>{table}'
        + (f'<p class="meta">Reads: {reads}</p>' if reads else '')
        + barred
        + '</section>'
    )


def html(data: Mapping[str, Any]) -> str:
    """The briefing of a crew.json, as one HTML page that needs no network."""
    label = 'Question' if data.get('kind') == 'ask' else 'Event'
    parts = [
        '<!doctype html><html lang="en"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        '<title>Crew briefing</title>',
        _THEME,
        f'<style>{_house()}{_STYLE}</style></head><body><main>',
        '<h1>Crew briefing</h1>',
        f'<p><strong>{label}:</strong> {escape(str(data.get("request", "")))}</p>',
        f'<p class="meta">Status: {escape(str(data.get("status")))}'
        + (f' ({escape(str(data["reason"]))})' if data.get('reason') else '')
        + f'. {escape(_counts(data))}</p>',
    ]
    passed = [c for c in data.get('briefing') or [] if c.get('status') == 'passed']
    if passed:
        parts.append('<h2>Briefing</h2>')
        parts += [_html_claim(c, True) for c in passed]
    for report in data.get('reports') or []:
        parts.append(f'<h2>{escape(_title(report["role"]))}</h2>')
        parts.append(f'<p class="meta">Task: {escape(str(report.get("task", "")))}</p>')
        shown = [c for c in report.get('claims') or [] if c.get('status') == 'passed']
        parts += [_html_claim(c, True) for c in shown] or ['<p class="meta">Nothing passed the Auditor.</p>']
    stale = (data.get('memory') or {}).get('stale') or []
    if stale:
        parts.append('<h2>Memory caught stale</h2>')
        for item in stale:
            changes = ''.join(f'<li>{escape(w)}</li>' for w in item.get('changed') or [])
            parts.append(
                '<div class="claim"><p><span class="badge stale">stale</span>'
                f'<code>{escape(item["item"])}</code> '
                f'({escape(item["kind"])}, {escape(item["settled"])}): {escape(item["about"])}</p>'
                f'<ul>{changes}</ul></div>'
            )
    struck = [c for c in _claims(data) if c.get('status') == 'struck']
    if struck:
        parts.append('<h2>Struck by the Auditor</h2>')
        parts += [_html_claim(c, False) for c in struck]
    change = data.get('change')
    if change:
        parts.append('<h2>Proposed change</h2>')
        parts.append(f'<p>Status: {escape(str(change["status"]))}.</p>')
        if change.get('files'):
            parts.append(
                '<p>Files: ' + ', '.join(f'<code>{escape(f)}</code>' for f in change['files']) + '</p>'
            )
        problems = ''.join(f'<li>{escape(p)}</li>' for p in change.get('problems') or [])
        if problems:
            parts.append(f'<ul>{problems}</ul>')
        if change.get('patch'):
            parts.append(f'<pre><code>{escape(change["patch"])}</code></pre>')
    results = data.get('results') or []
    if results:
        parts.append('<h2>Receipts</h2>')
        parts += [_html_receipt(r) for r in results]
    parts.append(f'<footer>{escape(_spend(data))}</footer></main></body></html>')
    return ''.join(parts)

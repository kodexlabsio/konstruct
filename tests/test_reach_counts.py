"""Every surface that counts what a change to a column reaches counts it alike: the reach finding
`konstruct build` ends with and REPORT.md opens with, `konstruct impact` as text and as JSON, and
the MCP impact tool."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import anyio
import pytest
from mcp import Client

from konstruct.interfaces.cli import main
from konstruct.interfaces.mcp_server import build_server

pytestmark = pytest.mark.dbt

COUNTED = re.compile(r'(\d+) (column|relation|exposure)s?\b')

# A column with a reference among what it reaches (raw_payments.amount, whose relation
# customer_ltv also filters on a column it reads), join keys whose relations reached only join or
# filter on them (stg_payments.order_id, raw_orders.user_id), and a column of a mart.
COLUMNS = (
    'raw_payments.amount',
    'raw_orders.status',
    'raw_orders.user_id',
    'stg_payments.order_id',
    'customers.customer_lifetime_value',
)


def counts(text: str) -> dict[str, int]:
    """The columns, relations and exposures a sentence counts."""
    return {noun: int(number) for number, noun in COUNTED.findall(text)}


def listed(data: dict[str, Any]) -> dict[str, int]:
    """What an impact's JSON lists, counted as its summary counts it: the relations reached and
    those that join or filter on the column are both relations."""
    found = {
        'column': len(data['columns']),
        'relation': len(data['relations']) + len(data['joins_and_filters']),
        'exposure': len(data['exposures']),
    }
    return {noun: count for noun, count in found.items() if count}


def impact(root: Path, capsys: pytest.CaptureFixture[str], ref: str) -> tuple[str, dict[str, Any]]:
    assert main(['--no-color', '-C', str(root), 'impact', ref]) == 0
    text = capsys.readouterr().out
    assert main(['--no-color', '-C', str(root), 'impact', ref, '--json']) == 0
    return text, json.loads(capsys.readouterr().out)


def tool(root: Path, refs: tuple[str, ...]) -> dict[str, dict[str, Any]]:
    """What the MCP impact tool answers for each column."""
    answers: dict[str, dict[str, Any]] = {}

    async def ask() -> None:
        async with Client(build_server(root)) as client:
            for ref in refs:
                result = await client.call_tool('impact', {'ref': ref})
                assert not result.is_error and isinstance(result.structured_content, dict)
                answers[ref] = result.structured_content

    anyio.run(ask)
    return answers


def test_every_surface_counts_a_columns_reach_alike(
    jaffle_built_graph: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(['--no-color', 'build', str(jaffle_built_graph), '--update']) == 0
    reach = next(line for line in capsys.readouterr().out.splitlines() if line.startswith('  reach '))
    subject = re.search(r'a change to (\S+) reaches', reach)
    assert subject is not None
    report = (jaffle_built_graph / 'konstruct-out' / 'REPORT.md').read_text()
    # REPORT.md puts the names in code spans and escapes the rest: the same line without its markup.
    line = next(line for line in report.splitlines() if line.startswith('- **reach**: '))
    plain = re.sub(r'\\(.)', r'\1', line.replace('`', ''))
    assert plain == f'- **reach**: {reach.split(None, 1)[1]}'.replace('`', '')
    refs = tuple(dict.fromkeys((subject[1], *COLUMNS)))
    answers = tool(jaffle_built_graph, refs)
    for ref in refs:
        text, data = impact(jaffle_built_graph, capsys, ref)
        said = counts(text.splitlines()[1])
        assert said == listed(data), ref
        assert counts(data['summary']) == said, ref
        # The text lists every relation its summary counts.
        section = re.search(r'^Relations \((\d+)\)$', text, re.M)
        assert (int(section[1]) if section else 0) == said.get('relation', 0), ref
        assert {k: v for k, v in answers[ref].items() if k != 'untrusted_content'} == data, ref
        if ref == subject[1]:
            assert counts(reach.split('; ')[0]) == said

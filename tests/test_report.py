from __future__ import annotations

from pathlib import Path

from konstruct.core.graph import Graph, Node
from konstruct.outputs.report import analyse, render, write_report


def graph() -> Graph:
    g = Graph()
    g.meta = {
        'generated_at': '2026-11-06T00:00:00+00:00',
        'root': '/x',
        'konstruct_version': '0.1.0',
        'inputs': {'dbt_projects': 1},
    }
    src = g.add_node(Node('source.p.raw.a', 'source', 'a', relation='db.raw.a'))
    tested = g.add_node(
        Node('model.p.tested', 'model', 'tested', relation='db.main.tested', path='models/tested.sql')
    )
    untested = g.add_node(Node('model.p.untested', 'model', 'untested', relation='db.main.untested'))
    g.add_node(Node('table.db.main.lonely', 'table', 'lonely', relation='db.main.lonely'))
    warehouse_model = g.add_node(
        Node('model.p.wh', 'model', 'wh', relation='db.main.wh', attrs={'in_warehouse': True})
    )
    test = g.add_node(Node('test.p.t', 'test', 'not_null_tested_id'))
    g.add_column(src, 'id')
    g.add_column(tested, 'id')
    g.add_column(tested, 'constant')
    g.add_column(untested, 'id')
    g.add_column(warehouse_model, 'ghost', attrs={'documented_only': True})
    g.add_edge(src.id, tested.id, 'feeds')
    g.add_edge(tested.id, untested.id, 'feeds')
    g.add_edge(untested.id, warehouse_model.id, 'feeds')
    g.add_edge('model.p.tested#id', 'source.p.raw.a#id', 'derived_from')
    g.add_edge('model.p.untested#id', 'model.p.tested#id', 'derived_from')
    g.add_edge(test.id, 'model.p.tested#id', 'tests')
    g.warn('dbt model x: column lineage failed')
    return g


def test_findings() -> None:
    g = graph()
    findings = analyse(g)
    assert [n.name for n in findings.orphans] == ['lonely']
    assert [n.name for n in findings.untested] == ['untested', 'wh']
    assert [g.label(n) for n in findings.no_lineage] == ['tested.constant']
    assert [g.label(n) for n in findings.documented_missing] == ['wh.ghost']
    assert (findings.lineage_covered, findings.lineage_total) == (2, 3)
    assert [(g.label(n), c) for n, c in findings.hubs] == [('tested.id', 1), ('a.id', 1)]


def test_render_and_write(tmp_path: Path) -> None:
    text = render(graph())
    assert text.startswith('# Konstruct report\n')
    assert '| dbt projects | 1 |' in text
    assert 'Column lineage covers 2 of 3 columns' in text
    assert '- `lonely` (table)' in text
    assert '- `untested` (model)' in text
    assert '- `tested.constant`' in text
    assert '- dbt model x: column lineage failed' in text
    assert write_report(graph(), tmp_path / 'REPORT.md').read_text() == text


def test_long_lists_are_cut() -> None:
    g = Graph()
    for i in range(60):
        g.add_node(Node(f'table.t{i:02}', 'table', f't{i:02}', relation=f'db.s.t{i:02}'))
    text = render(g)
    assert '- and 10 more' in text
    assert 'None.' in text


def test_many_warnings_are_counted_by_kind_with_a_few_of_each() -> None:
    """Hundreds of warnings are summarised: a count of each kind, then a few of each."""
    from konstruct.interfaces.layout import Style
    from konstruct.interfaces.render import build_lines

    g = Graph()
    g.warn('dbt: shop: built from files, without a catalog or a warehouse, so the column types are unknown')
    for i in range(300):
        g.warn(f'dbt model m{i:03}: SELECT * over relations with unknown columns: db.raw.r{i:03}')
    for i in range(40):
        g.warn(f'dbt model p{i:02}: could not parse models/p{i:02}.sql at line 3 (dialect bigquery)')
    for i in range(7):
        g.warn(f'dbt model f{i}: column lineage failed: not a query')
    for i in range(2):
        g.warn(
            f'dbt model c{i}: unqualified columns in a subquery taken to be ... (a correlated subquery): id'
        )
    g.warn('ontology: a measure is defined twice')
    text = render(g)
    section = text.split('## Warnings\n', 1)[1]
    assert '351 warnings.' in section
    # What each kind is about in words, the whole projects' first, then the most first.
    rows = [line for line in section.splitlines() if line.startswith('| ') and not line.startswith('| Kind')]
    assert rows == [
        '| How the dbt projects were read | 1 |',
        '| SELECT * over relations with unknown columns | 300 |',
        '| SQL that could not be parsed | 40 |',
        '| Column lineage that could not be traced | 7 |',
        '| Column lineage traced on a guess (correlated subqueries) | 2 |',
        '| Warnings about ontology | 1 |',
    ]
    assert section.index('### How the dbt projects were read') < section.index('### SELECT *')
    assert '- dbt model m000: SELECT * over relations with unknown columns: db.raw.r000' in section
    assert '- dbt model m005:' not in section
    assert '- and 295 more (see graph.json)' in section
    assert len(section.splitlines()) < 60
    # The build's summary counts what REPORT.md does.
    lines = build_lines(Style(), 'shop', [], {}, 0, 0, None, g.warnings, 'x', 'REPORT.md')
    shown = '\n'.join(str(line) for line in lines)
    assert 'and 346 more, counted by kind in REPORT.md and listed in graph.json' in shown


def test_a_few_warnings_are_listed_whole_those_about_a_project_first() -> None:
    g = graph()
    g.warn('dbt model y: SELECT * over relations with unknown columns: db.raw.a')
    g.warn('dbt: shop: target/manifest.json is missing')
    section = render(g).split('## Warnings\n', 1)[1]
    assert section.strip().splitlines() == [
        '- dbt: shop: target/manifest.json is missing',
        '- dbt model x: column lineage failed',
        '- dbt model y: SELECT * over relations with unknown columns: db.raw.a',
    ]

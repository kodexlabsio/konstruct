"""A business glossary of JSON Lines, YAML or CSV, read as definitions."""

from __future__ import annotations

from pathlib import Path

from konstruct import Project
from konstruct.core.graph import Graph
from konstruct.engine.config import discover_glossary_files, load_config
from konstruct.interfaces.status import inspect

JSONL = (
    '{"name": "Net revenue", "description": "Revenue less refunds.", "formula": "gross - refunds",'
    ' "synonyms": ["NR"], "uses": ["Gross revenue", "Refunds"]}\n'
    '{"name": "Gross revenue", "definition": "All sales before refunds.", "acronym": "GR"}\n'
    '{"name": "Refunds", "description": "Money returned to customers."}\n'
)


def build(root: Path) -> Graph:
    return Project(root).build(warehouses=False, run_dbt=False).graph


def uses(graph: Graph, name: str) -> list[str]:
    node = graph.nodes[f'term.{name}']
    return sorted(
        graph.nodes[e.target].name
        for e in graph.out_edges(node.id, 'relates_to')
        if e.attrs.get('role') == 'uses'
    )


def test_a_conventional_file_gives_terms_search_and_define_see(tmp_path: Path) -> None:
    (tmp_path / 'glossary.jsonl').write_text(JSONL)
    project = Project(tmp_path)
    graph = project.build(warehouses=False, run_dbt=False).graph
    net = graph.nodes['term.net_revenue']
    assert net.description == 'Revenue less refunds. Formula: gross - refunds'
    assert net.origins == ['definitions'] and net.path == 'glossary.jsonl'
    assert net.attrs['synonyms'] == ['NR'] and net.attrs['line'] == 1
    assert net.attrs['glossary'] == 'glossary.jsonl'
    assert graph.nodes['term.gross_revenue'].attrs['synonyms'] == ['GR']
    assert project.define('NR').terms[0].name == 'Net revenue'
    source = next(s for s in graph.meta['sources'] if s['input'] == 'glossary')
    assert source == {'input': 'glossary', 'path': 'glossary.jsonl', 'detail': '3 entries, 3 terms'}
    assert not graph.warnings


def test_uses_become_edges_and_what_a_term_is_built_from(tmp_path: Path) -> None:
    (tmp_path / 'glossary.jsonl').write_text(
        JSONL + '{"name": "Margin", "description": "Profit share.", "uses": ["Net revenue"]}\n'
    )
    graph = build(tmp_path)
    assert uses(graph, 'net_revenue') == ['Gross revenue', 'Refunds']
    assert graph.nodes['term.net_revenue'].attrs['uses'] == ['Gross revenue', 'Refunds']
    # What a term is built from, directly or not, is worked out by define, never stored.
    assert 'built_from' not in graph.nodes['term.margin'].attrs
    margin = Project(tmp_path).define('Margin').terms[0]
    assert margin.uses == ['Net revenue']
    assert margin.built_from == ['Gross revenue', 'Net revenue', 'Refunds']
    assert '  built from   Net revenue\n' in str(margin)
    assert '  and so from  Gross revenue, Refunds\n' in str(margin)
    # A use is not a related term: those are the edges with no role.
    assert Project(tmp_path).describe('Net revenue').related == []


def test_yaml_and_csv_files_give_the_same_terms(tmp_path: Path) -> None:
    (tmp_path / 'sales.glossary.yml').write_text(
        'terms:\n  - name: Net revenue\n    description: Revenue less refunds.\n    uses: [Refunds]\n'
        '  - {name: Refunds, description: Money returned.}\n'
    )
    (tmp_path / 'ops.glossary.csv').write_text(
        'name,description,synonyms,uses\n'
        '"Lead time",Days from order to delivery.,LT;Cycle time,\n'
        'Backlog,"Orders waiting,\nacross lines.",,Lead time\n'
    )
    graph = build(tmp_path)
    assert uses(graph, 'net_revenue') == ['Refunds']
    assert graph.nodes['term.lead_time'].attrs['synonyms'] == ['LT', 'Cycle time']
    assert graph.nodes['term.backlog'].description == 'Orders waiting,\nacross lines.'
    assert uses(graph, 'backlog') == ['Lead time']
    assert not graph.warnings


def test_the_configured_paths_pin_the_files(tmp_path: Path) -> None:
    (tmp_path / 'glossary.csv').write_text('name,description\nIgnored,Not read.\n')
    (tmp_path / 'terms').mkdir()
    (tmp_path / 'terms' / 'business.jsonl').write_text('{"name": "Kept", "description": "Read."}\n')
    (tmp_path / 'konstruct.toml').write_text('[glossary]\npaths = ["terms/business.jsonl"]\n')
    graph = build(tmp_path)
    assert 'term.kept' in graph.nodes and 'term.ignored' not in graph.nodes
    assert [p.name for p in discover_glossary_files(load_config(tmp_path))] == ['business.jsonl']
    assert inspect(tmp_path).glossary_files == ['terms/business.jsonl']


def test_definitions_yml_wins_over_the_glossary_and_the_report_says_so(tmp_path: Path) -> None:
    (tmp_path / 'definitions.yml').write_text(
        'terms:\n  - name: Revenue\n    definition: Ours.\n    synonyms: [Turnover]\n'
    )
    (tmp_path / 'glossary.jsonl').write_text(
        '{"name": "revenue", "description": "Theirs."}\n'
        '{"name": "Margin", "description": "Profit share.", "uses": ["Turnover"], "synonyms": ["Turnover"]}\n'
    )
    graph = build(tmp_path)
    assert graph.nodes['term.revenue'].description == 'Ours.'
    assert graph.nodes['term.revenue'].path == 'definitions.yml'
    assert uses(graph, 'margin') == ['Revenue']
    assert any(
        w.startswith('glossary: glossary.jsonl:1: term "revenue" is also defined in definitions.yml:2')
        and 'the definitions.yml term wins' in w
        for w in graph.warnings
    )
    assert graph.nodes['term.margin'].attrs.get('synonyms') is None


def test_unknown_terms_and_cycles_are_warnings_not_failures(tmp_path: Path) -> None:
    (tmp_path / 'glossary.jsonl').write_text(
        '{"name": "A", "description": "a", "uses": ["B", "Nowhere", "A"]}\n'
        '{"name": "B", "description": "b", "uses": ["C"]}\n'
        '{"name": "C", "description": "c", "uses": ["A"]}\n'
        'not json\n'
        '{"name": "Bare"}\n'
    )
    graph = build(tmp_path)
    warnings = '\n'.join(graph.warnings)
    for expected in (
        'glossary: glossary.jsonl:1: term "A" uses "Nowhere", which no term defines',
        'glossary: glossary.jsonl:1: term "A" uses itself',
        'glossary: glossary.jsonl:1: term "A" is in a cycle of uses (A -> B -> C -> A)',
        'glossary: glossary.jsonl:4: not valid JSON',
        'glossary: glossary.jsonl:5: term "Bare" has no description',
    ):
        assert expected in warnings
    assert set(graph.nodes) >= {'term.a', 'term.b', 'term.c'}
    assert uses(graph, 'c') == ['A']


def test_hostile_files_cost_a_problem_each(tmp_path: Path) -> None:
    (tmp_path / 'glossary.yml').write_text('- ' + '[' * 5000 + '\n')
    (tmp_path / 'b.glossary.csv').write_bytes(b'name,description\n\xff\xfe,bad\n')
    (tmp_path / 'c.glossary.jsonl').write_text(('{"name": "' + 'n' * 300 + '", "description": "d"}\n') * 3)
    graph = build(tmp_path)
    assert len([w for w in graph.warnings if w.startswith('glossary: glossary.yml:')]) == 1
    assert any(w.startswith('glossary: b.glossary.csv:2: not UTF-8') for w in graph.warnings)
    assert sum('longer than 200 characters' in w for w in graph.warnings) == 3
    assert not [n for n in graph.nodes if n.startswith('term.n')]


def test_names_with_one_node_id_stay_on_their_own_nodes(tmp_path: Path) -> None:
    (tmp_path / 'definitions.yml').write_text('terms:\n  - name: Net revenue\n    definition: Ours.\n')
    (tmp_path / 'glossary.jsonl').write_text(
        '{"name": "Gross", "description": "g"}\n'
        '{"name": "Net-revenue", "description": "Theirs.", "uses": ["Gross"]}\n'
        '{"name": "A B", "description": "first", "uses": ["Gross"]}\n'
        '{"name": "A-B", "description": "second"}\n'
        '{"name": "C", "description": "c", "uses": ["A-B", "net-revenue"]}\n'
    )
    graph = build(tmp_path)
    ours = graph.nodes['term.net_revenue']
    assert ours.description == 'Ours.' and ours.path == 'definitions.yml'
    assert 'glossary' not in ours.attrs and 'uses' not in ours.attrs
    assert not list(graph.out_edges(ours.id, 'relates_to'))
    assert graph.nodes['term.a_b'].description == 'first'
    assert uses(graph, 'c') == ['A B', 'Net revenue']
    warnings = '\n'.join(graph.warnings)
    assert 'the definitions.yml term wins' in warnings and 'term "A-B" is already defined at' in warnings


def test_every_extension_the_core_reads_is_discovered(tmp_path: Path) -> None:
    from konstruct import _core

    assert set(_core.GLOSSARY_EXTENSIONS) == {'jsonl', 'ndjson', 'yml', 'yaml', 'csv', 'tsv'}
    (tmp_path / 'glossary.tsv').write_text('name\tdescription\nTabbed\tA term.\n')
    (tmp_path / 'more.glossary.ndjson').write_text('{"name": "Lines", "description": "Another."}\n')
    graph = build(tmp_path)
    assert {'term.tabbed', 'term.lines'} <= set(graph.nodes)


def test_a_field_that_ends_inside_a_character_is_a_problem_not_a_panic(tmp_path: Path) -> None:
    from konstruct import _core

    data = b'name,description\nA,' + b'x' * ((1 << 20) - 1) + '\u20ac'.encode() + b'\nB,fine\n'
    read = _core.glossary_read([('g.csv', data)], [])
    assert [t.name for t in read.terms] == ['B'] and 'longer than' in read.problems[0]
    (tmp_path / 'glossary.csv').write_bytes(data)
    assert 'term.b' in build(tmp_path).nodes

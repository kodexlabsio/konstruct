from __future__ import annotations

from pathlib import Path

import pytest

from konstruct.analysis.findings import Finding, TopFindings
from konstruct.core.graph import Graph, Node
from konstruct.outputs.report import LISTED_WARNINGS, analyse, render, write_report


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


def test_a_kind_is_named_only_by_an_input_konstruct_knows(tmp_path: Path) -> None:
    """A warning about a directory of the repository is counted under Other: the kind is never
    the repository's text, which could end the table or start a heading, and the warning listed
    under it is one line."""
    from konstruct.engine.build import build
    from konstruct.engine.config import load_config

    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / 'secret.sql').write_text('create table leaked as select 1 as secret')
    root = tmp_path / 'repo'
    hostile = root / 'x | y\n## Owned *z* <img src=q> \x1b[31m'
    hostile.mkdir(parents=True)
    (hostile / 'leak.sql').symlink_to(outside / 'secret.sql')
    for i in range(LISTED_WARNINGS + 1):
        (root / f'broken{i}.sql').write_text('select (1 as x')
    config = load_config(root)
    config.override(run_dbt=False)
    graph = build(config).graph
    section = render(graph).split('## Warnings\n', 1)[1]
    rows = [line for line in section.splitlines() if line.startswith('| ') and not line.startswith('| Kind')]
    assert rows == ['| SQL that could not be parsed | 11 |', '| Other | 1 |']
    assert [line for line in section.splitlines() if line.startswith('#')] == [
        '### SQL that could not be parsed (11)',
        '### Other (1)',
    ]
    assert '\x1b' not in section
    [listed] = [line for line in section.splitlines() if 'outside the project' in line]
    assert listed.startswith('- x | y ## Owned *z* < img src=q> [31m: did not read leak.sql')


def test_the_kinds_are_the_inputs_and_the_plugins_that_ran_escaped_and_capped() -> None:
    """A warning's kind is the input it came from where Konstruct knows that input, or a plugin
    that ran, its name escaped for Markdown; anything else is Other, and past a dozen kinds the
    fewest are counted together under Other."""
    from konstruct.outputs.report import KINDS, input_names, warning_kind

    g = graph()
    g.meta['sources'] = [{'input': 'my_input', 'path': 'a.mine'}, {'input': 'Bad | name', 'path': 'b'}]
    known = input_names(g)
    assert warning_kind('airflow task d.t: cannot read the DAG', known) == 'Warnings about airflow'
    assert (
        warning_kind('kafka_connect: a connector names no topic', known) == r'Warnings about kafka\_connect'
    )
    assert warning_kind('my_input: a file is empty', known) == r'Warnings about my\_input'
    assert warning_kind('their_input: a file is empty', known) == 'Other'
    assert warning_kind('sql/x | y: did not read a.sql', known) == 'Other'
    names = sorted(known - {'my_input'})[: KINDS + 3]
    for i, name in enumerate(names):
        for _ in range(i + 1):
            g.warn(f'{name}: something')
    g.warn('my_input: a file is empty')
    g.warn('Bad | name: a file is empty')
    section = render(g).split('## Warnings\n', 1)[1]
    rows = [line for line in section.splitlines() if line.startswith('| ') and not line.startswith('| Kind')]
    assert len(rows) == KINDS
    assert rows[-1].startswith('| Other | ')
    assert sum(int(row.rsplit('|', 2)[1]) for row in rows) == len(g.warnings)
    assert not [row for row in rows if 'Bad' in row]


def test_a_listed_warning_is_kept_whole_and_cannot_start_a_block() -> None:
    from konstruct.outputs.report import _listed

    # Breaking markup lengthens the text; the end of the warning, often a path, must survive it.
    assert _listed('dbt model f: cannot parse SQL near where a<b and c<d at models/x.sql') == (
        '- dbt model f: cannot parse SQL near where a< b and c< d at models/x.sql'
    )
    assert _listed('dbt model a: SELECT a<!--b').endswith('b')
    # Repository text at the start of an item is not read as a heading, quote or numbered list.
    for text, item in [
        ('# x: did not read', '- \\# x: did not read'),
        ('> x: did not read', '- \\> x: did not read'),
        ('1. x: did not read', '- 1\\. x: did not read'),
        ('+ x', '- \\+ x'),
        ('- x', '- \\- x'),
    ]:
        assert _listed(text) == item


def test_the_report_opens_with_the_findings_and_shows_only_what_was_read() -> None:
    """REPORT.md leads with what the graph holds, as the build's findings say it, lists only the
    inputs the build found, and has no section on the warehouse when it read none."""
    g = graph()
    g.meta['inputs'] = {'dbt_projects': 1, 'warehouses': 0, 'definitions': 0}
    for node in g.nodes.values():
        node.attrs.pop('in_warehouse', None)
    text = render(g)
    head, rest = text.split('\n## Summary\n')
    assert '\n## Findings\n' in head
    assert (
        '- **read**: `tested.id` is read directly by 1 column, as much as any other column; see what reads '
        'it: `konstruct impact tested.id --depth 1`'
    ) in head
    assert '| dbt projects | 1 |' in rest and '| 0 |' not in rest
    assert 'missing from the warehouse' not in text
    assert '\n## Documented columns missing from the warehouse\n' in render(graph())


def test_a_name_in_the_findings_cannot_start_a_line_of_the_report() -> None:
    g = graph()
    model = g.nodes['model.p.tested']
    planted = g.add_column(model, 'x\n## Planted')
    for name in ('one', 'two'):
        g.add_edge(g.add_column(g.nodes['model.p.untested'], name).id, planted.id, 'derived_from')
    head = render(g).split('\n## Summary\n')[0]
    assert '\n## Planted' not in head and '- **reach**: a change to `tested.x ## Planted` reaches' in head


@pytest.mark.parametrize(
    'name',
    ['[link](https://evil.example)', '<img src=x onerror=alert(1)>', 'a`b', '``', '*bold* _it_ & | #'],
)
def test_a_name_in_the_findings_is_text_in_the_report(name: str) -> None:
    """A name in a finding is in a code span, however many backticks it holds, and the rest of the
    line has its Markdown and HTML escaped: no name makes a link, an image, a tag or emphasis, or
    ends the span around it."""
    from markdown_it import MarkdownIt

    g = graph()
    planted = g.add_column(g.nodes['model.p.tested'], name)
    for reader in ('one', 'two'):
        g.add_edge(g.add_column(g.nodes['model.p.untested'], reader).id, planted.id, 'derived_from')
    leads = TopFindings(
        [
            Finding(
                'reach',
                f'a change to tested.{name} reaches it',
                'see',
                f'konstruct impact tested.{name}',
                [f'tested.{name}'],
            ),
            Finding('claim', f'the exposure {name} is unchecked', 'check', 'konstruct verify', []),
        ]
    )
    head = render(g, leads).split('\n## Summary\n')[0]
    tokens = MarkdownIt('commonmark').parseInline(
        '\n'.join(line for line in head.splitlines() if line.startswith('- **'))
    )
    inline = [t for block in tokens for t in block.children or []]
    assert not {'link_open', 'image', 'html_inline', 'em_open'} & {t.type for t in inline}
    codes = [t.content for t in inline if t.type == 'code_inline']
    assert codes == [f'tested.{name}', f'konstruct impact tested.{name}', 'konstruct verify']
    text = ''.join(t.content for t in inline if t.type == 'text')
    assert f'the exposure {name} is unchecked' in text

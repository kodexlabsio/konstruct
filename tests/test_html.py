from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from konstruct.core.graph import Graph, Node, column_id
from konstruct.outputs.html import VIEWER_SQL_LIMIT, VIEWS, view_html, write_html

HOSTILE = 'Ends here </script><script>alert(1)</script> and\u2028continues & <b>more</b>'
SVG_NAMESPACE = 'http://www.w3.org/2000/svg'


def sample_graph() -> Graph:
    g = Graph()
    g.meta = {'root': '/tmp/project', 'generated_at': '2026-11-06T10:00:00+00:00'}
    raw = g.add_node(Node('source.shop.raw.orders', 'source', 'orders', relation='db.raw.orders'))
    stg = g.add_node(
        Node(
            'model.shop.stg_orders',
            'model',
            'stg_orders',
            relation='db.main.stg_orders',
            description=HOSTILE,
            attrs={'materialized': 'view'},
        )
    )
    final = g.add_node(Node('model.shop.orders', 'model', 'orders', relation='db.main.orders'))
    task = g.add_node(Node('task.nightly.dbt_run', 'task', 'dbt_run', attrs={'operator': 'BashOperator'}))
    dag = g.add_node(Node('dag.nightly', 'dag', 'nightly'))
    test = g.add_node(Node('test.shop.not_null_orders_id', 'test', 'not_null_orders_id'))
    for rel, cols in [
        (raw, ['id', 'amount', 'status']),
        (stg, ['order_id', 'amount']),
        (final, ['order_id', 'amount']),
    ]:
        for col in cols:
            g.add_column(rel, col, data_type='integer')
    g.add_edge(raw.id, stg.id, 'feeds')
    g.add_edge(stg.id, final.id, 'feeds')
    g.add_edge(column_id(stg.id, 'order_id'), column_id(raw.id, 'id'), 'derived_from', transform='direct')
    g.add_edge(
        column_id(stg.id, 'amount'), column_id(raw.id, 'amount'), 'derived_from', transform='transformed'
    )
    g.add_edge(column_id(final.id, 'amount'), column_id(stg.id, 'amount'), 'derived_from')
    g.add_edge(column_id(raw.id, 'status'), stg.id, 'feeds', role='reference')
    g.add_edge(test.id, column_id(final.id, 'order_id'), 'tests')
    g.add_edge(dag.id, task.id, 'runs')
    g.add_edge(task.id, final.id, 'runs')
    g.warn('dbt: model orders: could not parse a statement')
    return g


def embedded_json(page: str) -> str:
    match = re.search(r'<script type="application/json" id="konstruct-data">(.*?)</script>', page, re.S)
    assert match is not None
    return match.group(1)


def inline_script(page: str) -> str:
    match = re.search(r'<script type="module"[^>]*>(.*?)</script>', page, re.S)
    assert match is not None
    return match.group(1)


def test_writes_a_file_with_the_graph_embedded(tmp_path: Path) -> None:
    graph = sample_graph()
    out = write_html(graph, tmp_path / 'out' / 'graph.html')
    assert out == tmp_path / 'out' / 'graph.html'
    assert out.is_file()
    page = out.read_text(encoding='utf-8')
    assert json.loads(embedded_json(page)) == graph.to_dict()


def test_embedded_data_cannot_break_out_of_its_script_tag(tmp_path: Path) -> None:
    page = write_html(sample_graph(), tmp_path / 'graph.html').read_text(encoding='utf-8')
    assert '</script><script>alert' not in page
    assert '<b>more' not in page
    assert '\u2028' not in page
    assert page.count('</script>') == 3
    data = json.loads(embedded_json(page))
    stg = next(n for n in data['nodes'] if n['id'] == 'model.shop.stg_orders')
    assert stg['description'] == HOSTILE


def test_page_references_no_external_resources(tmp_path: Path) -> None:
    """No attribute, stylesheet rule or import points off the page. (The script contains URLs as
    plain strings, such as namespace URIs and links in Svelte's error messages; the browser test
    checks that the page makes no requests at all.)"""
    page = write_html(sample_graph(), tmp_path / 'graph.html').read_text(encoding='utf-8')
    # Links within the page are hash routes (#/glossary); nothing points elsewhere.
    links = re.findall(r"""\b(?:src|href)\s*=\s*["']([^"']*)["']""", page)
    assert links and all(link.startswith('#/') for link in links), links
    assert '@import' not in page
    urls = re.findall(r'url\(([^)]*)\)', page)
    assert len([u for u in urls if u.startswith('data:font/woff2;base64,')]) == 4
    assert all(u.startswith(('data:', '#')) for u in urls), [
        u[:40] for u in urls if not u.startswith('data:')
    ]
    # Only a page a server has marked (<meta name="konstruct-serve">) fetches its graph; the
    # browser tests check that a static page makes no request at all.
    assert 'XMLHttpRequest' not in page and 'konstruct-serve' in page


def test_column_formulas_and_conditions_are_embedded(tmp_path: Path) -> None:
    graph = sample_graph()
    stg = graph.nodes['model.shop.stg_orders']
    stg.attrs['conditions'] = ["WHERE: db.raw.orders.status <> 'void'"]
    graph.nodes[column_id(stg.id, 'amount')].attrs['expression'] = 'db.raw.orders.amount / 100'
    graph.nodes[column_id('model.shop.orders', 'amount')].attrs['expression'] = (
        'SUM(db.main.stg_orders.amount)'
    )
    page = write_html(graph, tmp_path / 'graph.html').read_text(encoding='utf-8')
    match = re.search(r'<script type="application/json" id="konstruct-explain">(.*?)</script>', page, re.S)
    assert match is not None
    data = json.loads(match.group(1))
    assert data['conditions'] == {stg.id: ["WHERE: orders.status <> 'void'"]}
    assert data['columns'][column_id('model.shop.orders', 'amount')] == {
        'e': 'SUM(stg_orders.amount)',
        'c': 'SUM(orders.amount / 100)',
        's': ['orders.amount'],
    }


def test_the_viewer_assets_follow_the_design_rules() -> None:
    """DESIGN.md: Manrope and JetBrains Mono, no text below 14px (13.5px eyebrows), no em dashes."""
    from konstruct.outputs.html import template

    page = template()
    assert re.search(r'font-family:\s*"?Manrope"?', page) and re.search(
        r'font-family:\s*"?JetBrains Mono"?', page
    )
    sizes = [float(size) for size in re.findall(r'font-size:\s*(\d+(?:\.\d+)?)px', page)]
    sizes += [
        float(size)
        for size in re.findall(r"(?<![\w.-])(\d+(?:\.\d+)?)px (?:var\(--font|Manrope|'JetBrains)", page)
    ]
    assert sizes and min(sizes) >= 13.5
    assert '\u2014' not in page and '\u2013' not in page


def test_inline_script_is_valid_javascript(tmp_path: Path) -> None:
    node = shutil.which('node')
    if node is None:
        pytest.skip('node is not installed')
    page = write_html(sample_graph(), tmp_path / 'graph.html').read_text(encoding='utf-8')
    script = tmp_path / 'viewer.mjs'
    script.write_text(inline_script(page), encoding='utf-8')
    result = subprocess.run([node, '--check', str(script)], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


def explain_json(page: str) -> dict[str, Any]:
    match = re.search(r'<script type="application/json" id="konstruct-explain">(.*?)</script>', page, re.S)
    assert match is not None
    data: dict[str, Any] = json.loads(match.group(1))
    return data


def test_the_sql_behind_models_and_tasks_is_embedded(tmp_path: Path) -> None:
    root = tmp_path / 'project'
    (root / 'models').mkdir(parents=True)
    (root / 'models' / 'orders.sql').write_text("select * from {{ ref('stg_orders') }}\n")
    (root / 'models' / 'big.sql').write_text('select 1\n' + '-' * (VIEWER_SQL_LIMIT + 10))
    compiled = root / 'target' / 'compiled' / 'shop' / 'models'
    compiled.mkdir(parents=True)
    (compiled / 'orders.sql').write_text('select * from db.main.stg_orders\n')
    (root / 'dags' / 'sql').mkdir(parents=True)
    (root / 'dags' / 'sql' / 'report.sql').write_text('create table report as select 1\n')
    (tmp_path / 'secret.sql').write_text('outside the project')
    graph = Graph()
    graph.meta = {'root': str(root)}
    graph.add_node(
        Node('model.shop.orders', 'model', 'orders', path='models/orders.sql', attrs={'package': 'shop'})
    )
    graph.add_node(Node('model.shop.big', 'model', 'big', path='models/big.sql'))
    graph.add_node(Node('model.shop.away', 'model', 'away', path='../secret.sql'))
    graph.add_node(Node('model.shop.gone', 'model', 'gone', path='models/gone.sql'))
    graph.add_node(Node('task.nightly.report', 'task', 'report', attrs={'sql_path': 'dags/sql/report.sql'}))
    sql = explain_json(write_html(graph, tmp_path / 'graph.html').read_text(encoding='utf-8'))['sql']
    assert sql['model.shop.orders'] == {
        's': "select * from {{ ref('stg_orders') }}\n",
        'c': 'select * from db.main.stg_orders\n',
    }
    assert sql['task.nightly.report'] == {'s': 'create table report as select 1\n'}
    assert len(sql['model.shop.big']['s']) == VIEWER_SQL_LIMIT and sql['model.shop.big']['t'] == 1
    assert 'model.shop.away' not in sql and 'model.shop.gone' not in sql


def test_the_sql_is_read_again_only_when_a_file_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from konstruct.engine.build import Cache
    from konstruct.outputs import html

    root = tmp_path / 'project'
    (root / 'models').mkdir(parents=True)
    orders = root / 'models' / 'orders.sql'
    orders.write_text('select 1\n')
    (tmp_path / 'secret.sql').write_text('outside the project')
    (root / 'models' / 'link.sql').symlink_to(tmp_path / 'secret.sql')
    graph = Graph()
    graph.meta = {'root': str(root)}
    graph.add_node(
        Node('model.shop.orders', 'model', 'orders', path='models/orders.sql', attrs={'package': 'shop'})
    )
    graph.add_node(Node('model.shop.link', 'model', 'link', path='models/link.sql'))
    first = Cache(tmp_path / 'cache.json', enabled=False)
    assert html.code(graph, first.quiet()) == {'model.shop.orders': {'s': 'select 1\n'}}
    first.save()
    # The next build reads nothing that has not changed.
    cache = Cache(tmp_path / 'cache.json', enabled=True).quiet()
    reads: list[str] = []
    read = html._read

    def counted(root: Path, relative: str) -> str | None:
        reads.append(relative)
        return read(root, relative)

    monkeypatch.setattr(html, '_read', counted)
    assert html.code(graph, cache) == {'model.shop.orders': {'s': 'select 1\n'}}
    assert reads == []
    # A file whose size changes, or a compiled copy that appears, is read again.
    orders.write_text('select 22\n')
    assert html.code(graph, cache)['model.shop.orders'] == {'s': 'select 22\n'}

    # So is a file rewritten in place at the same size with its times put back, as some tools do:
    # its change time still moves.
    def build() -> dict[str, dict[str, Any]]:
        builds = Cache(tmp_path / 'cache.json', enabled=True)
        found = html.code(graph, builds.quiet())
        builds.save()
        return found

    monkeypatch.undo()
    assert build()['model.shop.orders'] == {'s': 'select 22\n'}
    before = orders.stat()
    orders.write_text('select 33\n')
    os.utime(orders, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert build()['model.shop.orders'] == {'s': 'select 33\n'}
    compiled = root / 'target' / 'compiled' / 'shop' / 'models'
    compiled.mkdir(parents=True)
    (compiled / 'orders.sql').write_text('select 22 from compiled\n')
    assert build()['model.shop.orders'] == {'s': 'select 33\n', 'c': 'select 22 from compiled\n'}


def test_a_graph_without_its_project_embeds_no_sql(tmp_path: Path) -> None:
    graph = sample_graph()
    graph.meta['root'] = str(tmp_path / 'missing')
    assert explain_json(write_html(graph, tmp_path / 'graph.html').read_text(encoding='utf-8'))['sql'] == {}


@pytest.mark.dbt
def test_the_ontology_and_conflicts_are_embedded(jaffle_built_graph: Path, tmp_path: Path) -> None:
    from konstruct.interfaces.cli import main

    # konstruct conflicts writes beside the graph, so it runs on a copy: the fixture is shared.
    project = tmp_path / 'jaffle_shop'
    shutil.copytree(jaffle_built_graph, project)
    page = project / 'konstruct-out' / 'graph.html'
    data = explain_json(page.read_text(encoding='utf-8'))
    customer = next(e for e in data['ontology']['entities'] if e['name'] == 'customer')
    assert 'model.jaffle_shop.customers#customer_id' in customer['key_ids']
    measure = next(m for m in data['ontology']['measures'] if m['name'] == 'Order amount')
    assert measure['columns'][0]['id'] == 'model.jaffle_shop.orders#amount'
    assert {r['name'] for r in data['ontology']['rules']} >= {'one-formula-per-measure'}
    assert 'model.jaffle_shop.orders' in data['sql']
    overview = json.loads(embedded_json(page.read_text(encoding='utf-8')))['meta']['overviews']['jaffle_shop']
    assert overview.startswith('## Data Documentation for Jaffle Shop')
    # Conflicts appear once konstruct conflicts has looked for them.
    assert data['conflicts'] == {}
    assert main(['conflicts', '-C', str(project), '-q']) == 0
    data = explain_json(page.read_text(encoding='utf-8'))
    assert data['conflicts']['candidates'] > 0 and 'conflicts' in data['conflicts']


def test_the_world_models_metrics_are_embedded(tmp_path: Path) -> None:
    from .test_world import _shop

    graph = _shop()
    data = explain_json(write_html(graph, tmp_path / 'graph.html').read_text(encoding='utf-8'))
    found = {m['name']: m for m in data['world']['metrics']}
    revenue = found['Revenue']
    assert (revenue['proposed'], revenue['source']) == (False, 'definitions')
    assert revenue['evidence'] and revenue['confidence'] in ('verified', 'declared')
    lifetime = found['customer lifetime']
    # A proposal is inferred and never has a status; the page writes its evidence and grain itself.
    assert (lifetime['proposed'], lifetime['confidence'], lifetime['source']) == (
        True,
        'inferred',
        'aggregate',
    )
    assert not {'status', 'evidence', 'grain', 'grain_confidence', 'formula'} & set(lifetime)
    assert lifetime['columns'] == ['model.shop.customers#lifetime']
    assert lifetime['columns'][0] in data['columns']
    assert found['customer count']['formula'] == 'COUNT(DISTINCT customers.customer_id)'
    assert all(c in graph.nodes for m in found.values() for c in m.get('columns', []))


def test_konstruct_locale_sets_the_page_language(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('KONSTRUCT_LOCALE', 'pt-BR')
    page = write_html(sample_graph(), tmp_path / 'graph.html').read_text(encoding='utf-8')
    assert explain_json(page)['locale'] == 'pt-BR'
    monkeypatch.delenv('KONSTRUCT_LOCALE')
    page = write_html(sample_graph(), tmp_path / 'graph.html').read_text(encoding='utf-8')
    assert 'locale' not in explain_json(page)


def test_conflicts_are_shown_only_for_the_graph_they_were_found_in(tmp_path: Path) -> None:
    from konstruct.outputs.html import VIEWER_CONFLICT_LIMIT, conflicts_data, graph_fingerprint

    graph = sample_graph()
    # A build alone finds none: konstruct conflicts writes them.
    assert conflicts_data(graph, tmp_path) == {}
    found = {'summary': 's', 'candidates': 3, 'conflicts': [{'idea': str(i)} for i in range(150)]}
    (tmp_path / 'conflicts.json').write_text(json.dumps({**found, 'graph': graph_fingerprint(graph)}))
    data = conflicts_data(graph, tmp_path)
    assert data['candidates'] == 3 and len(data['conflicts']) == VIEWER_CONFLICT_LIMIT
    assert 'graph' not in data
    # A new build time is not a change to the graph; a new node is.
    graph.meta['generated_at'] = '2026-11-07T10:00:00+00:00'
    assert conflicts_data(graph, tmp_path)['candidates'] == 3
    graph.add_node(Node('model.shop.more', 'model', 'more'))
    assert conflicts_data(graph, tmp_path) == {}
    (tmp_path / 'conflicts.json').write_text('not json')
    assert conflicts_data(graph, tmp_path) == {}


def test_the_page_turns_the_graph_into_data_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from konstruct.outputs.html import graph_fingerprint

    graph = sample_graph()
    (tmp_path / 'conflicts.json').write_text(json.dumps({'candidates': 1, 'graph': graph_fingerprint(graph)}))
    calls: list[int] = []
    to_dict = Graph.to_dict

    def counted(self: Graph) -> dict[str, Any]:
        calls.append(1)
        return to_dict(self)

    monkeypatch.setattr(Graph, 'to_dict', counted)
    page = write_html(graph, tmp_path / 'graph.html').read_text(encoding='utf-8')
    # The fingerprint that matches conflicts.json is made from the data the page embeds.
    assert explain_json(page)['conflicts'] == {'candidates': 1}
    assert len(calls) == 1


def test_too_deep_a_lineage_is_reported(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from konstruct.analysis import explain
    from konstruct.outputs.html import explanations

    def deep(*args: Any, **kwargs: Any) -> Any:
        raise RecursionError

    monkeypatch.setattr(explain.Explainer, 'summaries', deep)
    assert explanations(sample_graph()) == {}
    assert 'too deep' in caplog.text


def test_the_page_carries_a_strict_content_security_policy(tmp_path: Path) -> None:
    """The inline script and style are allowed by their hashes, which filling in the graph does not
    change; nothing allows inline handlers, eval or other origins."""
    import base64
    import hashlib

    page = write_html(sample_graph(), tmp_path / 'graph.html').read_text(encoding='utf-8')
    match = re.search(r'<meta http-equiv="Content-Security-Policy" content="([^"]+)"', page)
    assert match is not None
    policy = dict(part.strip().split(' ', 1) for part in match.group(1).split(';'))
    assert policy['default-src'] == "'none'"
    assert 'unsafe' not in match.group(1)

    def digest(text: str) -> str:
        return f"'sha256-{base64.b64encode(hashlib.sha256(text.encode('utf-8')).digest()).decode()}'"

    script = inline_script(page)
    assert policy['script-src'] == digest(script)
    styles = re.findall(r'<style[^>]*>(.*?)</style>', page.replace(script, ''), re.S)
    assert policy['style-src'].split() == [digest(style) for style in styles]
    assert not re.search(r'<[^>]+\son[a-z]+\s*=', page.replace(script, ''))


def _embedded(page: Path, element: str) -> Any:
    found = re.search(
        f'<script[^>]*id="{element}"[^>]*>(.*?)</script>', page.read_text(encoding='utf-8'), re.S
    )
    assert found, element
    return json.loads(found.group(1))


def test_explain_json_is_what_graph_html_embeds(tmp_path: Path) -> None:
    from konstruct.engine.build import build
    from konstruct.engine.config import load_config
    from konstruct.outputs.html import viewer_data

    (tmp_path / 'jobs').mkdir()
    (tmp_path / 'jobs' / 'users.sql').write_text(
        'create table main.people as select id, upper(name) as name from raw.users\n'
    )
    config = load_config(tmp_path)
    result = build(config)
    out = config.out_dir
    assert [path.name for path in result.outputs] == [
        'graph.json',
        'REPORT.md',
        'graph.html',
        'ontology.yml',
        'BRIEF.md',
        'explain.json',
    ]
    # The whole object the page embeds, as a served page loads it: formulas, SQL, the ontology,
    # the world model's metrics and conflicts.
    explain = json.loads((out / 'explain.json').read_text(encoding='utf-8'))
    assert explain == _embedded(out / 'graph.html', 'konstruct-explain')
    assert explain == json.loads(json.dumps(viewer_data(Graph.read(out / 'graph.json'), out)))
    assert explain['columns'] and {'sql', 'ontology', 'world', 'conflicts'} <= set(explain)
    # A build that writes no graph.html writes no explain.json either, and drops those an earlier
    # build left, which would show another graph.
    shutil.rmtree(out)
    out.mkdir()
    (out / 'graph.html').write_text('stale')
    (out / 'explain.json').write_text('{}')
    config.html = False
    assert [path.name for path in build(config).outputs] == [
        'graph.json',
        'REPORT.md',
        'ontology.yml',
        'BRIEF.md',
    ]
    assert not (out / 'explain.json').exists() and not (out / 'graph.html').exists()
    # A build only another tool reads, as the gate's copy is, writes the graph alone, and drops
    # the report and the ontology an earlier version wrote there.
    shutil.rmtree(out)
    out.mkdir()
    (out / 'REPORT.md').write_text('stale')
    (out / 'ontology.yml').write_text('stale')
    (out / 'BRIEF.md').write_text('stale')
    config.report = False
    assert [path.name for path in build(config).outputs] == ['graph.json']
    assert sorted(path.name for path in out.iterdir()) == ['cache.json', 'graph.json']


def test_conflicts_shown_keep_the_page_and_read_its_sql_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``show_conflicts`` trusts the page it finds as it trusts graph.json: a page this viewer
    wrote for the same graph keeps its formulas, ontology and world, and takes the conflicts, the
    locale and the SQL files as they are now. A page of another graph is made again."""
    from konstruct.outputs import html

    root = tmp_path / 'project'
    (root / 'models').mkdir(parents=True)
    (root / 'models' / 'orders.sql').write_text('select 1 as order_id\n')
    graph = Graph()
    graph.meta = {'root': str(root)}
    model = graph.add_node(
        Node('model.shop.orders', 'model', 'orders', relation='db.main.orders', path='models/orders.sql')
    )
    graph.add_column(model, 'order_id', attrs={'expression': '1'})
    out = root / 'konstruct-out'
    out.mkdir()
    page = html.write_html(graph, out / 'graph.html')
    html.write_viewer_data(html.viewer_data(graph, out), out / 'explain.json')
    built = html._embedded(page, html._embed_json(graph.to_dict()))
    assert built is not None and built['sql']['model.shop.orders']['s'] == 'select 1 as order_id\n'

    (root / 'models' / 'orders.sql').write_text('select 2 as order_id\n')
    graph_data = graph.to_dict()
    fingerprint = html.graph_fingerprint(graph, graph_data)
    (out / 'conflicts.json').write_text(json.dumps({'candidates': 1, 'conflicts': [], 'graph': fingerprint}))
    monkeypatch.setenv('KONSTRUCT_LOCALE', 'de')

    def composed(*args: object, **kwargs: object) -> dict[str, object]:
        raise AssertionError('the formulas were composed again')

    with monkeypatch.context() as patch:
        patch.setattr(html, 'explanations', composed)
        html.show_conflicts(graph, out, graph_data, fingerprint)
    shown = json.loads((out / 'explain.json').read_text())
    assert shown == html._embedded(page, html._embed_json(graph_data))
    assert shown['sql']['model.shop.orders']['s'] == 'select 2 as order_id\n'
    assert shown['conflicts'] == {'candidates': 1, 'conflicts': []} and shown['locale'] == 'de'
    assert {k: v for k, v in shown.items() if k not in ('sql', 'conflicts', 'locale')} == {
        k: v for k, v in built.items() if k not in ('sql', 'conflicts', 'locale')
    }

    # A page of another graph is not taken for this one's.
    html.write_html(Graph(), page)
    html.show_conflicts(graph, out, graph_data, fingerprint)
    assert json.loads((out / 'explain.json').read_text()) == json.loads(
        json.dumps(html.viewer_data(graph, out))
    )


def test_conflicts_shown_list_the_formulas_as_graph_json_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A build lists formulas in the order it made the nodes; a page kept for conflicts lists them
    as graph.json does, byte for byte as made again. A page whose formulas are not those of every
    column is made again."""
    from konstruct.core import jsonio
    from konstruct.outputs import html

    built = Graph()
    built.meta = {'root': str(tmp_path / 'nowhere')}
    for name in ('zeta', 'alpha'):
        model = built.add_node(
            Node(
                f'model.shop.{name}',
                'model',
                name,
                relation=f'db.main.{name}',
                attrs={'conditions': [f'WHERE: {name}.x > 1']},
            )
        )
        built.add_column(model, 'x', attrs={'expression': f'{name}.x'})
    out = tmp_path / 'out'
    out.mkdir()
    html.write_html(built, out / 'graph.html')
    html.write_viewer_data(html.viewer_data(built, out), out / 'explain.json')
    graph = Graph.from_dict(built.to_dict())  # as a command reads graph.json
    graph_data = graph.to_dict()
    fingerprint = html.graph_fingerprint(graph, graph_data)
    expected = jsonio.dumps(html.viewer_data(graph, out))
    assert expected != (out / 'explain.json').read_text()

    def composed(*args: object, **kwargs: object) -> dict[str, object]:
        raise AssertionError('the formulas were composed again')

    with monkeypatch.context() as patch:
        patch.setattr(html, 'explanations', composed)
        html.show_conflicts(graph, out, graph_data, fingerprint)
    assert (out / 'explain.json').read_text() == expected

    page = html.viewer_data(built, out)
    del page['columns']['model.shop.alpha#x']
    html.write_html(built, out / 'graph.html', data=page)
    html.show_conflicts(graph, out, graph_data, fingerprint)
    assert (out / 'explain.json').read_text() == expected


# The MCP App views


VIEW_BUDGET = 210_000
"""The most bytes a view's page may have. Each is built whole, with its script, styles, fonts and
messages, as an MCP host loads it in one resource read; the four measured between 191,685 and
200,260 bytes with svelte 5.60 when the budget was last set (``wc -c
konstruct/outputs/views/*.html`` after ``pnpm build``), about 6 KB each above svelte 5.57."""


def test_each_view_is_within_its_size_budget() -> None:

    sizes = {view: len(view_html(view).encode('utf-8')) for view in VIEWS}
    assert all(size <= VIEW_BUDGET for size in sizes.values()), sizes


def test_each_view_is_offline_and_follows_the_design_rules() -> None:
    """A view connects nowhere and loads nothing: its policy allows no connection and only the
    page's own inline script and style, and nothing on it points off the page."""

    for view in VIEWS:
        page = view_html(view)
        policy = page.split('http-equiv="Content-Security-Policy" content="', 1)[1].split('"', 1)[0]
        directives = dict(d.strip().split(' ', 1) for d in policy.split(';'))
        assert directives['default-src'] == "'none'" and directives['connect-src'] == "'none'", view
        assert directives['img-src'] == 'data:' and directives['font-src'] == 'data:', view
        assert directives['script-src'].startswith("'sha256-") and 'unsafe' not in policy, view
        assert not re.findall(r"""\b(?:src|href)\s*=\s*["']([^"']+)["']""", page), view
        assert all(u.startswith('data:') for u in re.findall(r'url\(([^)]*)\)', page)), view
        sizes = [float(size) for size in re.findall(r'font-size:\s*(\d+(?:\.\d+)?)px', page)]
        assert sizes and min(sizes) >= 14, view
        assert '\u2014' not in page and '\u2013' not in page, view


def test_the_views_insert_repository_text_only_as_text() -> None:
    """The views draw names, SQL and paths anyone who can commit writes: never as markup."""
    root = Path(__file__).resolve().parents[1] / 'viewer' / 'src'
    sources = [
        *(root / 'views').iterdir(),
        *(root / 'components' / name for name in ('Code.svelte', 'Command.svelte', 'Icon.svelte')),
    ]
    for source in sources:
        text = source.read_text(encoding='utf-8')
        assert '{@html' not in text and 'innerHTML' not in text, source.name


def test_the_views_are_the_same_four_everywhere_they_are_named() -> None:
    """The server's list, the build's list, the build script's modes, the entry pages and their
    scripts name the same views."""
    root = Path(__file__).resolve().parents[1]
    config = (root / 'vite.config.ts').read_text(encoding='utf-8')
    built = re.findall(r"'(\w+)'", config.split('export const VIEWS = [', 1)[1].split(']', 1)[0])
    script = json.loads((root / 'package.json').read_text(encoding='utf-8'))['scripts']['build']
    modes = re.findall(r'--mode (\w+)', script)
    pages = sorted(p.stem for p in (root / 'viewer' / 'views').glob('*.html'))
    entries = sorted(p.stem for p in (root / 'viewer' / 'src' / 'views').glob('*.ts') if p.stem in pages)
    assert list(VIEWS) == built == modes
    assert sorted(VIEWS) == pages == entries

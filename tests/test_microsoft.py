"""Azure Data Factory, Synapse, Fabric and SSIS: pipelines read from files, with column lineage and
formulas followed through the graph, none of it run."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from konstruct import Project
from konstruct.analysis.identity import column_fingerprints
from konstruct.core.graph import Graph, Node
from konstruct.engine.config import discover_adf_files, discover_ssis_files, load_config

FIXTURES = Path(__file__).parent / 'fixtures'


def build(tmp_path: Path, *fixtures: str, extra: dict[str, str] | None = None) -> tuple[Project, Graph]:
    for name in fixtures:
        shutil.copytree(FIXTURES / name, tmp_path / name)
    for relative, text in (extra or {}).items():
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    project = Project(tmp_path)
    return project, project.build(run_dbt=False).graph


def column(graph: Graph, relation: str, name: str) -> Node:
    node = next(n for n in graph.relations() if n.relation and n.relation.endswith(relation))
    found = graph.column(node.id, name)
    assert found is not None, f'{relation}.{name}: {[c.name for c in graph.columns_of(node.id)]}'
    return found


def upstream(graph: Graph, node: Node) -> set[str]:
    return {f'{(graph.parent_of(s.node) or s.node).relation or ""}.{s.node.name}' for s in graph.trace(node)}


# Azure Data Factory


def test_a_factory_gives_pipelines_tasks_and_their_order(tmp_path: Path) -> None:
    _, graph = build(tmp_path, 'adf_factory')
    dag = graph.nodes['dag.adf.DailyLoad']
    assert dag.kind == 'dag'
    assert dag.attrs['schedule'] == 'every 1 day at hours 1 minutes 0'
    assert dag.attrs['triggers'] == ['Nightly']
    tasks = {
        n.name: n for n in graph.nodes.values() if n.kind == 'task' and n.attrs.get('dag') == 'DailyLoad'
    }
    assert set(tasks) == {'CopyOrders', 'BuildSales', 'RefreshMart', 'Archive', 'CopyReference', 'CopyOne'}
    assert tasks['RefreshMart'].attrs['procedure'] == '[mart].[usp_refresh_summary]'
    order = {
        (graph.nodes[e.source].name, graph.nodes[e.target].name) for e in graph.edges if e.kind == 'precedes'
    }
    assert ('CopyOrders', 'BuildSales') in order
    assert ('Archive', 'CopyReference') in order
    contained = {
        (graph.nodes[e.source].name, graph.nodes[e.target].name) for e in graph.edges if e.kind == 'runs'
    }
    assert ('CopyReference', 'CopyOne') in contained
    assert graph.meta['inputs']['adf_pipelines'] == 1
    assert graph.meta['inputs']['adf_activities'] == 6


def test_a_copy_activity_maps_columns_from_the_file_to_the_table(tmp_path: Path) -> None:
    _, graph = build(tmp_path, 'adf_factory')
    price = column(graph, 'stg.orders', 'price')
    sources = {
        graph.nodes[e.target].name for e in graph.edges if e.kind == 'derived_from' and e.source == price.id
    }
    assert sources == {'Price'}
    file = graph.nodes[
        next(e.target for e in graph.edges if e.kind == 'derived_from' and e.source == price.id)
    ]
    parent = graph.parent_of(file)
    assert parent is not None and parent.name.endswith('landing/orders/daily/orders.csv')
    edge = next(e for e in graph.edges if e.kind == 'derived_from' and e.source == price.id)
    assert edge.attrs['transform'] == 'direct'
    assert edge.attrs['origin'] == 'adf'


def test_a_data_flow_gives_composed_column_formulas_and_trace_reaches_the_file(tmp_path: Path) -> None:
    project, graph = build(tmp_path, 'adf_factory')
    revenue = column(graph, 'mart.sales', 'revenue')
    assert 'SUM(' in revenue.attrs['expression']
    explanation = project.explain('mart.sales.revenue')
    assert explanation.composed is not None
    assert 'SUM(' in explanation.composed
    assert '.csv.price) * (' in explanation.composed.lower()
    reached = {s.node.name for s in graph.trace(revenue)}
    assert {'price', 'qty', 'Price', 'Qty'} <= reached
    country = column(graph, 'mart.sales', 'country')
    assert column(graph, 'raw.customers', 'country').id in {s.node.id for s in graph.trace(country)}
    orders = column(graph, 'mart.sales', 'orders')
    assert 'COUNT(*)' in orders.attrs['expression']


def test_impact_of_a_file_column_reaches_the_mart(tmp_path: Path) -> None:
    _, graph = build(tmp_path, 'adf_factory')
    price = column(graph, 'stg.orders', 'price')
    impacted = {s.node.id for s in graph.impact(price)}
    assert column(graph, 'mart.sales', 'revenue').id in impacted
    key = column(graph, 'stg.orders', 'customer_id')
    assert column(graph, 'mart.sales', 'country').id not in {
        s.node.id for s in graph.impact(column(graph, 'stg.orders', 'qty'))
    }
    # The join key decides which rows reach the mart, so its table is reached through a reference.
    mart = next(n for n in graph.relations() if n.relation and n.relation.endswith('mart.sales'))
    assert mart.id in {s.node.id for s in graph.impact(key)}


def test_script_activity_sql_and_foreach_items_are_followed(tmp_path: Path) -> None:
    _, graph = build(tmp_path, 'adf_factory')
    history = column(graph, 'mart.sales_history', 'revenue')
    assert column(graph, 'mart.sales', 'revenue').id in {s.node.id for s in graph.trace(history, 1)}
    relations = {n.relation for n in graph.relations() if n.relation}
    assert any(r.endswith('raw.customers') for r in relations)
    assert any(r.endswith('stg.customers') for r in relations)
    assert any(r.endswith('raw.products') for r in relations)
    assert any(r.endswith('stg.products') for r in relations)


def test_a_formula_from_a_data_flow_is_the_same_as_the_sql_that_says_it(tmp_path: Path) -> None:
    sql = 'create table chk.revenue as select sum(price * qty) as revenue from stg.orders;\n'
    _, graph = build(tmp_path, 'adf_factory', extra={'sql/check.sql': sql})
    prints = column_fingerprints(graph)
    assert 'SUM(' in column(graph, 'chk.revenue', 'revenue').attrs['expression']
    assert prints[column(graph, 'chk.revenue', 'revenue').id]
    # The data flow's revenue joins to customers and reads the file, so it is not the same formula.
    assert (
        prints[column(graph, 'mart.sales', 'revenue').id]
        != prints[column(graph, 'chk.revenue', 'revenue').id]
    )


def test_unresolvable_names_are_warnings_not_silence(tmp_path: Path) -> None:
    pipeline = {
        'name': 'Dyn',
        'properties': {
            'activities': [
                {
                    'name': 'CopyAny',
                    'type': 'Copy',
                    'typeProperties': {'source': {}, 'sink': {}},
                    'inputs': [
                        {
                            'referenceName': 'RawTable',
                            'type': 'DatasetReference',
                            'parameters': {'table': '@pipeline().parameters.t'},
                        }
                    ],
                    'outputs': [{'referenceName': 'StagingOrders', 'type': 'DatasetReference'}],
                }
            ]
        },
    }
    _, graph = build(tmp_path, 'adf_factory', extra={'adf_factory/pipeline/Dyn.json': json.dumps(pipeline)})
    assert any('CopyAny' in w and 'is not a literal' in w for w in graph.warnings)


def test_files_that_are_not_a_factory_are_left_alone(tmp_path: Path) -> None:
    config = load_config(tmp_path)
    (tmp_path / 'package.json').write_text('{"name": "x", "properties": {"activities": []}}')
    (tmp_path / 'pipeline').mkdir()
    (tmp_path / 'pipeline' / 'p.json').write_text('{"name": "p", "properties": {"activities": []}}')
    found = [p.relative_to(tmp_path).as_posix() for p in discover_adf_files(config)]
    assert found == ['pipeline/p.json']


def test_a_file_that_is_not_json_is_not_a_factory_resource(tmp_path: Path) -> None:
    # A walked file that does not parse is some other tool's, so it is skipped without a word.
    _, graph = build(tmp_path, extra={'pipeline/bad.json': '{"name": '})
    assert not any('pipeline/bad.json' in w for w in graph.warnings)


# SSIS


def test_a_package_gives_tasks_in_precedence_order(tmp_path: Path) -> None:
    _, graph = build(tmp_path, 'ssis_project')
    dag = graph.nodes['dag.ssis.LoadSales']
    assert dag.attrs['orchestrator'] == 'ssis'
    order = {
        (graph.nodes[e.source].name, graph.nodes[e.target].name) for e in graph.edges if e.kind == 'precedes'
    }
    assert order == {('Truncate Target', 'Load Sales'), ('Load Sales', 'Refresh Summary')}
    assert graph.meta['inputs']['ssis_packages'] == 2


def test_lineage_ids_carry_a_formula_from_the_source_query_to_the_destination(tmp_path: Path) -> None:
    project, graph = build(tmp_path, 'ssis_project')
    revenue = column(graph, 'mart.segment_revenue', 'revenue')
    assert revenue.attrs['expression'].count('SUM(') == 1
    explanation = project.explain('mart.segment_revenue.revenue')
    assert explanation.composed is not None and 'price' in explanation.composed.lower()
    assert 'qty' in explanation.composed.lower()
    reached = {
        ((graph.parent_of(s.node) or s.node).relation or '', s.node.name)
        for s in graph.trace(revenue)
        if graph.parent_of(s.node)
    }
    assert any(r.endswith('dbo.orders') and n == 'price' for r, n in reached), reached
    assert any(r.endswith('dbo.orders') and n == 'qty' for r, n in reached), reached
    count = column(graph, 'mart.segment_revenue', 'order_count')
    assert count.attrs['expression'] == 'COUNT(*)'


def test_a_lookup_copies_a_column_of_its_reference_table(tmp_path: Path) -> None:
    _, graph = build(tmp_path, 'ssis_project')
    segment = column(graph, 'mart.segment_revenue', 'segment')
    reached = {s.node.id for s in graph.trace(segment)}
    assert column(graph, 'dbo.dim_customer', 'segment').id in reached
    # The join key decides which rows the destination holds.
    orders_customer = column(graph, 'dbo.orders', 'customer_id')
    destination = next(
        n for n in graph.relations() if n.relation and n.relation.endswith('mart.segment_revenue')
    )
    assert destination.id in {s.node.id for s in graph.impact(orders_customer)}


def test_an_execute_sql_task_is_analysed_as_t_sql(tmp_path: Path) -> None:
    _, graph = build(tmp_path, 'ssis_project')
    summary = column(graph, 'mart.daily_summary', 'revenue')
    assert column(graph, 'mart.segment_revenue', 'revenue').id in {s.node.id for s in graph.trace(summary, 1)}


def test_a_script_component_is_opaque_but_keeps_what_it_reads(tmp_path: Path) -> None:
    _, graph = build(tmp_path, 'ssis_project')
    assert any('Clean Names' in w and 'Script Component' in w and 'name, email' in w for w in graph.warnings)
    name = column(graph, 'dim.customer', 'name')
    sources = {
        graph.nodes[e.target].name for e in graph.edges if e.kind == 'derived_from' and e.source == name.id
    }
    assert sources == {'name', 'email'}
    assert 'expression' not in name.attrs
    # A column that passes through the script keeps its lineage and formula.
    ident = column(graph, 'dim.customer', 'id')
    assert ident.attrs['expression'].endswith('.id')
    assert column(graph, 'dbo.customers', 'id').id in {s.node.id for s in graph.trace(ident)}


def test_the_project_connection_manager_names_the_database(tmp_path: Path) -> None:
    _, graph = build(tmp_path, 'ssis_project')
    assert any(n.relation and n.relation.endswith('dw.dbo.customers') for n in graph.relations())


def test_a_package_with_a_dtd_is_refused_with_a_warning(tmp_path: Path) -> None:
    hostile = (
        '<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a SYSTEM "file:///etc/passwd">]>'
        '<DTS:Executable xmlns:DTS="www.microsoft.com/SqlServer/Dts" DTS:ObjectName="&a;"/>'
    )
    _, graph = build(tmp_path, extra={'etl/Evil.dtsx': hostile})
    assert any('Evil.dtsx' in w and 'DTD' in w for w in graph.warnings)
    assert 'dag.ssis.root' not in graph.nodes


def test_utf16_packages_are_read(tmp_path: Path) -> None:
    source = (FIXTURES / 'ssis_project' / 'LoadCustomers.dtsx').read_text()
    (tmp_path / 'etl').mkdir()
    (tmp_path / 'etl' / 'LoadCustomers.dtsx').write_bytes(b'\xff\xfe' + source.encode('utf-16-le'))
    _, graph = build(tmp_path)
    assert 'dag.ssis.LoadCustomers' in graph.nodes


def test_discovery_and_configuration(tmp_path: Path) -> None:
    for name in ('ssis_project', 'adf_factory'):
        shutil.copytree(FIXTURES / name, tmp_path / name)
    config = load_config(tmp_path)
    assert {p.suffix for p in discover_ssis_files(config)} == {'.dtsx', '.conmgr', '.dtproj'}
    assert len(discover_adf_files(config)) == 11
    (tmp_path / 'konstruct.toml').write_text(
        '[ssis]\npaths = ["ssis_project/LoadSales.dtsx"]\n[adf]\npaths = ["nowhere"]\n'
    )
    config = load_config(tmp_path)
    assert [p.name for p in discover_ssis_files(config)] == ['LoadSales.dtsx']
    assert discover_adf_files(config) == []


@pytest.mark.parametrize('name', ['adf_factory', 'ssis_project'])
def test_a_build_is_deterministic(tmp_path: Path, name: str) -> None:
    _, first = build(tmp_path / 'a', name)
    _, second = build(tmp_path / 'b', name)
    assert json.dumps(first.to_dict()['nodes'], sort_keys=True) == json.dumps(
        second.to_dict()['nodes'], sort_keys=True
    )

"""Informatica PowerCenter exports: mappings turned into SQL, read and never run."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from konstruct import Project
from konstruct.analysis.identity import fingerprint
from konstruct.inputs.informatica import is_export

FIXTURES = Path(__file__).parent / 'fixtures' / 'informatica_export'


@pytest.fixture
def project(tmp_path: Path) -> Project:
    shutil.copytree(FIXTURES, tmp_path, dirs_exist_ok=True)
    return Project(tmp_path)


def test_a_mapping_is_a_task_that_loads_its_targets(project: Project) -> None:
    graph = project.build(warehouses=False, run_dbt=False).graph
    task = graph.nodes['informatica.task.SALES_DW.m_load_fct_orders']
    assert (task.kind, task.attrs['operator'], task.attrs['sql_dialect']) == (
        'task',
        'Informatica mapping',
        'oracle',
    )
    loaded = {e.target for e in graph.out_edges(task.id, 'feeds')}
    assert {'table.fct_region_revenue', 'table.orders_open'} <= loaded


def test_a_workflow_is_a_dag_of_sessions_with_their_conditions(project: Project) -> None:
    graph = project.build(warehouses=False, run_dbt=False).graph
    dag = graph.nodes['informatica.dag.SALES_DW.wf_daily_sales']
    assert dag.kind == 'dag'
    members = {e.target for e in graph.out_edges(dag.id, 'runs')}
    prefix = 'informatica.task.SALES_DW.wf_daily_sales.'
    assert members == {
        prefix + n for n in ('Start', 's_m_load_dim_customer', 's_m_load_fct_orders', 'cmd_publish')
    }
    follows = {
        (e.source.removeprefix(prefix), e.target.removeprefix(prefix)): e.attrs.get('condition')
        for e in graph.edges
        if e.kind == 'precedes'
    }
    assert (
        follows[('s_m_load_dim_customer', 's_m_load_fct_orders')]
        == '$s_m_load_dim_customer.Status = SUCCEEDED'
    )
    assert follows[('Start', 's_m_load_dim_customer')] is None
    session = graph.nodes[prefix + 's_m_load_fct_orders']
    assert session.attrs['mapping'] == 'm_load_fct_orders'
    assert [e.target for e in graph.out_edges(session.id, 'runs')] == [
        'informatica.task.SALES_DW.m_load_fct_orders'
    ]


def test_trace_goes_through_the_mapplet_router_and_aggregator(project: Project) -> None:
    project.build(warehouses=False, run_dbt=False)
    trace = project.trace('fct_region_revenue.total_revenue')
    assert {c.label for c in trace.columns} == {'orders.amount', 'orders.tax'}


def test_a_lookup_is_a_join_that_lineage_follows(project: Project) -> None:
    project.build(warehouses=False, run_dbt=False)
    assert {c.label for c in project.trace('fct_region_revenue.region').columns} == {'customers.region'}
    explanation = project.explain('fct_region_revenue.region')
    assert explanation.composed == 'customers.region'
    conditions = [c for step in explanation.steps for c in step.conditions]
    assert 'LEFT JOIN ON: customers.cust_id = orders.cust_id' in conditions
    assert not any('first reading' in c for c in conditions)


def test_impact_reaches_every_target_a_column_feeds(project: Project) -> None:
    project.build(warehouses=False, run_dbt=False)
    impact = project.impact('orders.amount')
    assert {c.label for c in impact.columns} == {'fct_region_revenue.total_revenue', 'orders_open.net_amount'}


def test_explain_gives_the_formula_and_the_conditions_of_the_source(project: Project) -> None:
    project.build(warehouses=False, run_dbt=False)
    explanation = project.explain('dim_customer.full_name')
    assert (
        explanation.composed == "(COALESCE(LTRIM(RTRIM(customers.first_name)), '') || ' ') || "
        "COALESCE(LTRIM(RTRIM(customers.last_name)), '')"
    )
    conditions = [c for step in explanation.steps for c in step.conditions]
    assert any('active_flag' in c for c in conditions)
    assert any('region' in c for c in conditions)


def test_the_source_qualifier_override_is_read_as_sql(project: Project) -> None:
    project.build(warehouses=False, run_dbt=False)
    conditions = [c for step in project.explain('orders_open.net_amount').steps for c in step.conditions]
    assert any("status <> 'X'" in c for c in conditions)


def test_the_same_formula_by_another_route_has_the_same_fingerprint(project: Project) -> None:
    project.build(warehouses=False, run_dbt=False)
    composed = project.explain('orders_open.net_amount').composed
    assert composed is not None
    assert fingerprint(composed) == fingerprint(
        'CASE WHEN orders.tax IS NULL THEN orders.amount ELSE orders.tax + orders.amount END'
    )


def test_a_sequence_marks_its_column_row_dependent(project: Project) -> None:
    graph = project.build(warehouses=False, run_dbt=False).graph
    marked = graph.nodes['informatica.task.SALES_DW.m_load_fct_orders'].attrs['row_dependent']
    assert marked == ['ORDERS_OPEN.ORDER_KEY']


def test_the_summary_names_the_file_and_what_was_found(project: Project) -> None:
    graph = project.build(warehouses=False, run_dbt=False).graph
    assert {
        'input': 'informatica',
        'path': 'sales_dw.xml',
        'detail': '2 mappings, 1 workflow, 3 targets loaded',
    } in graph.meta['sources']
    assert graph.warnings == []


def test_other_xml_is_left_alone(project: Project, tmp_path: Path) -> None:
    (tmp_path / 'pom.xml').write_text('<project><modelVersion>4.0.0</modelVersion></project>')
    graph = project.build(warehouses=False, run_dbt=False).graph
    assert not any(s['path'] == 'pom.xml' for s in graph.meta['sources'])
    assert not any('pom.xml' in w for w in graph.warnings)
    assert is_export(b'<?xml version="1.0"?><POWERMART/>')
    assert is_export('<POWERMART/>'.encode('utf-16'))
    assert not is_export(b'<project/>')


def test_a_hostile_export_is_refused_with_a_warning(project: Project, tmp_path: Path) -> None:
    (tmp_path / 'evil.xml').write_text(
        '<!DOCTYPE POWERMART [<!ENTITY x SYSTEM "file:///etc/passwd">]><POWERMART>&x;</POWERMART>'
    )
    (tmp_path / 'deep.xml').write_text('<POWERMART>' + '<A>' * 20000 + '</A>' * 20000 + '</POWERMART>')
    graph = project.build(warehouses=False, run_dbt=False).graph
    assert any(w.startswith('informatica: evil.xml:') for w in graph.warnings)
    assert any(w.startswith('informatica: deep.xml:') for w in graph.warnings)
    assert 'informatica.dag.SALES_DW.wf_daily_sales' in graph.nodes


def test_an_export_with_the_document_type_pmrep_writes_is_read(tmp_path: Path) -> None:
    text = (FIXTURES / 'sales_dw.xml').read_text(encoding='cp1252')
    assert '<!DOCTYPE POWERMART SYSTEM "powrmart.dtd">' in text
    shutil.copytree(FIXTURES, tmp_path, dirs_exist_ok=True)
    graph = Project(tmp_path).build(warehouses=False, run_dbt=False).graph
    assert 'informatica.task.SALES_DW.m_load_fct_orders' in graph.nodes
    assert not [w for w in graph.warnings if 'document type' in w]


def test_other_xml_files_are_neither_watched_nor_read(tmp_path: Path) -> None:
    (tmp_path / 'pom.xml').write_text('<project><modelVersion>4.0.0</modelVersion></project>')
    (tmp_path / 'models').mkdir()
    (tmp_path / 'models' / 'a.sql').write_text('select 1 as x')
    graph = Project(tmp_path).build(warehouses=False, run_dbt=False).graph
    assert 'pom.xml' not in {w['path'] for w in graph.meta.get('watched_files', [])}
    assert not [w for w in graph.warnings if 'informatica' in w]
    assert not [n for n in graph.nodes if n.startswith('informatica.')]


def test_the_same_export_twice_does_not_stop_the_build(tmp_path: Path) -> None:
    shutil.copytree(FIXTURES, tmp_path, dirs_exist_ok=True)
    shutil.copy(tmp_path / 'sales_dw.xml', tmp_path / 'sales_dw_copy.xml')
    graph = Project(tmp_path).build(warehouses=False, run_dbt=False).graph
    assert 'informatica.dag.SALES_DW.wf_daily_sales' in graph.nodes
    assert any('is defined twice' in w for w in graph.warnings)


def test_a_file_over_the_limit_is_refused_by_its_size_not_read(
    project: Project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from konstruct.inputs.informatica import InformaticaInput

    monkeypatch.setattr(InformaticaInput, 'max_bytes', 1 << 20)
    export = next(tmp_path.glob('*.xml'))
    export.write_text(export.read_text() + '<!--' + 'x' * (2 << 20) + '-->')
    reads: list[Path] = []
    original = Path.read_bytes

    def spy(self: Path) -> bytes:
        reads.append(self)
        return original(self)

    monkeypatch.setattr(Path, 'read_bytes', spy)
    graph = project.build(warehouses=False, run_dbt=False).graph
    assert export not in reads
    assert any('is larger than 1 MiB and is not read' in w for w in graph.warnings)
    assert not any(n.startswith('informatica.task.') for n in graph.nodes)


def test_a_sniff_that_is_not_a_function_of_the_first_bytes_is_not_used() -> None:
    from konstruct.engine.build import accepts_head

    assert accepts_head(lambda head: True)
    assert not accepts_head(lambda: True)
    assert not accepts_head(lambda a, b: True)
    assert not accepts_head('not callable')

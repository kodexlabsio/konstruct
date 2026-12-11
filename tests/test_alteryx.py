"""Alteryx workflows, macros and apps: tools turned into SQL, read and never run."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from konstruct import Project
from konstruct.analysis.identity import fingerprint
from konstruct.core import jsonio
from konstruct.inputs.alteryx import decode

FIXTURES = Path(__file__).parent / 'fixtures' / 'alteryx_workflows'


@pytest.fixture
def project(tmp_path: Path) -> Project:
    shutil.copytree(FIXTURES, tmp_path, dirs_exist_ok=True)
    (tmp_path / 'data').mkdir()
    (tmp_path / 'data' / 'customers.csv').write_text('customer_id,customer_name,region\n1,a,eu\n')
    return Project(tmp_path)


def test_a_workflow_is_a_task_that_writes_its_tables(project: Project) -> None:
    graph = project.build(warehouses=False, run_dbt=False).graph
    task = graph.nodes['alteryx.task.revenue_by_region.yxmd']
    assert (task.kind, task.path, task.attrs['operator']) == (
        'task',
        'revenue_by_region.yxmd',
        'Alteryx workflow',
    )
    written = {e.target for e in graph.out_edges(task.id, 'feeds')}
    assert {'table.analytics.revenue_by_region', 'table.file.csv.exports/churn_scores%2ecsv'} <= written
    read = {e.source for e in graph.in_edges(task.id, 'feeds')}
    assert {'table.dbo.orders', 'table.file.csv.data/customers%2ecsv'} <= read
    assert task.attrs['sql_dialect'] == 'tsql'


def test_a_written_table_has_column_lineage_through_the_tools(project: Project) -> None:
    project.build(warehouses=False, run_dbt=False)
    trace = project.trace('analytics.revenue_by_region.revenue')
    assert {c.label for c in trace.columns} >= {'orders.amount', 'orders.discount'}
    impact = project.impact('orders.amount')
    assert 'analytics.revenue_by_region.revenue' in {
        c.id.removeprefix('table.').replace('#', '.') for c in impact.columns
    }


def test_explain_gives_the_formula_with_its_filters_and_joins(project: Project) -> None:
    project.build(warehouses=False, run_dbt=False)
    explanation = project.explain('analytics.revenue_by_region.revenue')
    assert explanation.composed == 'SUM(orders.amount - orders.discount)'
    conditions = [c for step in explanation.steps for c in step.conditions]
    assert any("status <> 'cancelled'" in c for c in conditions)
    assert any('customer_id' in c for c in conditions)


def test_the_formula_is_the_one_a_model_would_have(project: Project, tmp_path: Path) -> None:
    project.build(warehouses=False, run_dbt=False)
    alteryx = project.explain('analytics.revenue_by_region.revenue').composed
    assert alteryx is not None
    assert fingerprint(alteryx) == fingerprint('SUM(orders.discount * -1 + orders.amount)')


def test_a_macro_is_expanded_where_its_file_is_present(project: Project) -> None:
    project.build(warehouses=False, run_dbt=False)
    explanation = project.explain('customer_master.masked_email')
    assert explanation.composed is not None
    assert "'***'" in explanation.composed
    assert 'email' in explanation.composed


def test_a_macro_that_is_missing_is_opaque_with_a_warning(project: Project, tmp_path: Path) -> None:
    (tmp_path / 'macros' / 'mask_email.yxmc').unlink()
    graph = project.build(warehouses=False, run_dbt=False).graph
    assert any('mask_email.yxmc' in w and 'customer_master.yxmd' in w for w in graph.warnings)


def test_a_python_tool_is_opaque_with_a_warning_listing_its_columns(project: Project) -> None:
    graph = project.build(warehouses=False, run_dbt=False).graph
    warning = next(w for w in graph.warnings if 'JupyterCode' in w)
    assert 'revenue_by_region.yxmd' in warning
    assert 'region, churn_score' in warning
    assert graph.nodes['alteryx.task.revenue_by_region.yxmd'].attrs['opaque_tools'] == [
        '9 (JupyterCode.JupyterCode)'
    ]


def test_a_multi_row_formula_marks_its_column_row_dependent(project: Project) -> None:
    graph = project.build(warehouses=False, run_dbt=False).graph
    marked = graph.nodes['alteryx.task.customer_master.yxmd'].attrs['row_dependent']
    assert marked == ['analytics.core.customer_duplicates.previous_id']


def test_the_summary_names_each_file_and_what_was_found(project: Project) -> None:
    graph = project.build(warehouses=False, run_dbt=False).graph
    sources = [s for s in graph.meta['sources'] if s['input'] == 'alteryx']
    assert {(s['path'], s['detail']) for s in sources} == {
        ('customer_master.yxmd', '13 tools, 2 written'),
        ('revenue_by_region.yxmd', '10 tools, 2 written'),
        ('macros/mask_email.yxmc', 'macro, used by 1 workflow'),
    }


def test_no_connection_secret_reaches_the_graph(project: Project, tmp_path: Path) -> None:
    project.build(warehouses=False, run_dbt=False)
    out = tmp_path / 'konstruct-out'
    for secret in ('hunter2', 'svc_alteryx'):
        for name in ('graph.json', 'REPORT.md', 'graph.html'):
            assert secret not in (out / name).read_text(), name


def test_a_hostile_file_is_refused_with_a_warning_and_the_rest_is_read(
    project: Project, tmp_path: Path
) -> None:
    (tmp_path / 'evil.yxmd').write_text(
        '<!DOCTYPE AlteryxDocument [<!ENTITY x SYSTEM "file:///etc/passwd">]><AlteryxDocument>&x;</AlteryxDocument>'
    )
    (tmp_path / 'deep.yxmd').write_text(
        '<AlteryxDocument>' + '<A>' * 20000 + '</A>' * 20000 + '</AlteryxDocument>'
    )
    graph = project.build(warehouses=False, run_dbt=False).graph
    assert any(w.startswith('alteryx: evil.yxmd:') for w in graph.warnings)
    assert any(w.startswith('alteryx: deep.yxmd:') for w in graph.warnings)
    assert 'alteryx.task.revenue_by_region.yxmd' in graph.nodes
    assert 'passwd' not in jsonio.dumps(graph.warnings)


def test_text_is_decoded_as_utf16_utf8_or_windows_1252() -> None:
    assert decode('<a>é</a>'.encode('utf-16')) == '<a>é</a>'
    assert decode(b'\xef\xbb\xbf<a>x</a>') == '<a>x</a>'
    assert decode(b'<a>caf\xe9</a>') == '<a>café</a>'


def _mac(expression: str) -> str:
    plugin = 'AlteryxBasePluginsGui.'
    return (
        '<AlteryxDocument><Nodes>'
        f'<Node ToolID="1"><GuiSettings Plugin="{plugin}MacroInput.MacroInput"/><Properties><Configuration>'
        '<Name>Input</Name></Configuration></Properties></Node>'
        f'<Node ToolID="2"><GuiSettings Plugin="{plugin}Formula.Formula"/><Properties><Configuration>'
        f'<FormulaFields><FormulaField expression="{expression}" field="cleaned" type="V_String"/>'
        '</FormulaFields></Configuration></Properties></Node>'
        f'<Node ToolID="3"><GuiSettings Plugin="{plugin}MacroOutput.MacroOutput"/><Properties><Configuration>'
        '<Name>Output</Name></Configuration></Properties></Node>'
        '</Nodes><Connections>'
        '<Connection><Origin ToolID="1" Connection="Output"/><Destination ToolID="2" Connection="Input"/>'
        '</Connection>'
        '<Connection><Origin ToolID="2" Connection="Output"/><Destination ToolID="3" Connection="Input"/>'
        '</Connection></Connections></AlteryxDocument>'
    )


def _workflow(target: str) -> str:
    plugin = 'AlteryxBasePluginsGui.'
    return (
        '<AlteryxDocument><Nodes>'
        f'<Node ToolID="1"><GuiSettings Plugin="{plugin}DbFileInput.DbFileInput"/><Properties><Configuration>'
        '<File>odbc:DSN=x|||s.people</File></Configuration><MetaInfo connection="Output"><RecordInfo>'
        '<Field name="name" type="V_String"/><Field name="email" type="V_String"/></RecordInfo></MetaInfo>'
        '</Properties></Node>'
        '<Node ToolID="2"><GuiSettings Plugin="AlteryxGuiToolkit.Macro.Macro"/><Properties>'
        '<Configuration/></Properties><EngineSettings Macro="clean.yxmc"/></Node>'
        f'<Node ToolID="3"><GuiSettings Plugin="{plugin}DbFileOutput.DbFileOutput"/><Properties><Configuration>'
        f'<File>odbc:DSN=x|||{target}</File></Configuration></Properties></Node>'
        '</Nodes><Connections>'
        '<Connection><Origin ToolID="1" Connection="Output"/><Destination ToolID="2" Connection="Input"/>'
        '</Connection>'
        '<Connection><Origin ToolID="2" Connection="Output"/><Destination ToolID="3" Connection="Input"/>'
        '</Connection></Connections></AlteryxDocument>'
    )


def test_a_workflow_expands_the_macro_beside_it_not_one_of_the_same_name(tmp_path: Path) -> None:
    for team, expression in (('team_a', 'Trim([name])'), ('team_b', '[email]')):
        (tmp_path / team).mkdir()
        (tmp_path / team / 'clean.yxmc').write_text(_mac(expression))
    (tmp_path / 'team_a' / 'wf.yxmd').write_text(_workflow('s.cleaned'))
    graph = Project(tmp_path).build(warehouses=False, run_dbt=False).graph
    assert graph.nodes['alteryx.task.team_a/wf.yxmd'].attrs['macros'] == ['team_a/clean.yxmc']
    composed = Project(tmp_path).explain('s.cleaned.cleaned').composed
    assert composed is not None and 'TRIM' in composed.upper()


def test_two_files_with_one_id_do_not_stop_the_build(tmp_path: Path) -> None:
    (tmp_path / 'a b.yxmd').write_text(_workflow('s.o1'))
    (tmp_path / 'a_b.yxmd').write_text(_workflow('s.o2'))
    (tmp_path / 'a#b.yxmd').write_text(_workflow('s.o3'))
    (tmp_path / 'a.yxwz').write_text(_workflow('s.o4'))
    (tmp_path / 'a.yxmd').write_text(_workflow('s.o5'))
    graph = Project(tmp_path).build(warehouses=False, run_dbt=False).graph
    tasks = {n for n in graph.nodes if n.startswith('alteryx.task.')}
    assert {'alteryx.task.a.yxwz', 'alteryx.task.a.yxmd', 'alteryx.task.a_b.yxmd'} <= tasks
    assert sum('same id' in w for w in graph.warnings) == 2


def formula_chain(n: int) -> str:
    fields = ''.join(
        f'<FormulaField expression="[{"a" if i == 0 else f"f{i - 1}"}] + 1" field="f{i}" type="Int32"/>'
        for i in range(n)
    )
    return (
        '<AlteryxDocument><Nodes>'
        '<Node ToolID="1"><GuiSettings Plugin="AlteryxBasePluginsGui.DbFileInput.DbFileInput"/><Properties>'
        '<Configuration><File>odbc:DSN=x|||s.t</File></Configuration><MetaInfo connection="Output"><RecordInfo>'
        '<Field name="a" type="Int32"/></RecordInfo></MetaInfo></Properties></Node>'
        '<Node ToolID="2"><GuiSettings Plugin="AlteryxBasePluginsGui.Formula.Formula"/><Properties><Configuration>'
        f'<FormulaFields>{fields}</FormulaFields></Configuration></Properties></Node>'
        '<Node ToolID="3"><GuiSettings Plugin="AlteryxBasePluginsGui.DbFileOutput.DbFileOutput"/><Properties>'
        '<Configuration><File>odbc:DSN=x|||s.o</File></Configuration></Properties></Node>'
        '</Nodes><Connections>'
        '<Connection><Origin ToolID="1" Connection="Output"/><Destination ToolID="2" Connection="Input"/></Connection>'
        '<Connection><Origin ToolID="2" Connection="Output"/><Destination ToolID="3" Connection="Input"/></Connection>'
        '</Connections></AlteryxDocument>'
    )


@pytest.mark.timing
def test_a_long_chain_of_formula_fields_builds_in_proportion_to_its_length(tmp_path: Path) -> None:
    import time

    def build(n: int) -> tuple[float, int, list[str]]:
        root = tmp_path / f'chain{n}'
        root.mkdir()
        (root / 'w.yxmd').write_text(formula_chain(n))
        started = time.perf_counter()
        graph = Project(root).build(warehouses=False, run_dbt=False).graph
        return (
            time.perf_counter() - started,
            len(graph.nodes),
            [w for w in graph.warnings if 'recursion' in w],
        )

    small_time, small_nodes, _ = build(500)
    large_time, large_nodes, recursion = build(1000)
    assert not recursion
    assert large_nodes < small_nodes * 2.5
    assert large_time < max(small_time, 0.5) * 6

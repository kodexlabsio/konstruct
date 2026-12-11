"""What Konstruct claims from Data Factory pipelines and SSIS packages, checked against what the
tools mean: a value known only at run time is a warning and no lineage, never a default taken as the
value, and a name shared by two things is not one node."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from konstruct import Project
from konstruct.core.graph import Graph
from konstruct.inputs.adf import adf_is_factory_file
from konstruct.inputs.ssis import ssis_is_ssis_file
from tests.microsoft_builders import (
    CONNECTIONS,
    DRIFT,
    LINKED,
    ORDERS,
    SOURCE,
    SOURCE_OUTPUT,
    adf_plan,
    all_flows,
    copy_activity,
    data_flow,
    data_flow_files,
    dataset,
    destination,
    formulas,
    input_column,
    lineage,
    one_flow,
    package,
    path,
    prop,
    source,
    ssis_plan,
    tasks_of,
    warnings_of,
)


def build(tmp_path: Path, files: dict[str, Any]) -> Graph:
    for relative, body in files.items():
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body if isinstance(body, str) else json.dumps(body), encoding='utf-8')
    return Project(tmp_path).build(run_dbt=False).graph


def traces(graph: Graph, relation: str) -> dict[str, set[str]]:
    """Each column of the relation ending `relation`, with the relations it traces to."""
    node = next(n for n in graph.relations() if n.relation and n.relation.endswith(relation))
    return {
        c.name: {f'{(graph.parent_of(s.node) or s.node).relation}.{s.node.name}' for s in graph.trace(c)}
        for c in graph.columns_of(node.id)
    }


def pipeline_files(activities: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
    properties: dict[str, Any] = {'activities': activities, **extra}
    return {
        'linkedService/Sql.json': LINKED,
        'dataset/Out.json': dataset('Out', 'orders', cols=['order_id', 'amount']),
        'dataset/ParamDs.json': dataset('ParamDs', '@dataset().t', params={'t': {'type': 'string'}}),
        'dataset/Src.json': dataset('Src', 'src_t', cols=['id', 'amount']),
        'pipeline/P.json': {'name': 'P', 'properties': properties},
    }


# Names that two things share


def test_each_foreach_item_keeps_its_own_query(tmp_path: Path) -> None:
    activity = {
        'name': 'Each',
        'type': 'ForEach',
        'typeProperties': {
            'items': [{'t': 'alpha'}, {'t': 'beta'}],
            'activities': [
                copy_activity(
                    'C',
                    'ParamDs',
                    'ParamDs',
                    {
                        'source': {
                            'type': 'AzureSqlSource',
                            'sqlReaderQuery': "@concat('SELECT id, v FROM dbo.', item().t)",
                        },
                        'sink': {},
                    },
                    in_params={'t': '@item().t'},
                    out_params={'t': "@concat('stg_', item().t)"},
                )
            ],
        },
    }
    graph = build(tmp_path, {f'adf/{k}': v for k, v in pipeline_files([activity]).items()})
    alpha, beta = traces(graph, 'stg_alpha'), traces(graph, 'stg_beta')
    assert any(r.endswith('alpha.v') for r in alpha['v'])
    assert not any('beta' in r for rs in alpha.values() for r in rs)
    assert any(r.endswith('beta.v') for r in beta['v'])
    assert not any('alpha' in r for rs in beta.values() for r in rs)


def test_data_flow_tasks_of_alike_names_in_two_containers_are_two_tasks(tmp_path: Path) -> None:
    def sequence(name: str, table: str) -> str:
        reader = source(
            'Src',
            '',
            [('id', 'i4')],
            mode='2',
            sql=f'SELECT o.id FROM dbo.{table} o JOIN dbo.x x ON x.id = o.id',
        )
        writer = destination('Dst', f'[dbo].[out_{name}]', [('id', lineage('Src', 'id'))])
        inner = data_flow(
            reader + writer,
            path('Package\\DFT\\Src.Outputs[Out]', 'Package\\DFT\\Dst.Inputs[In]'),
            name='Data Flow Task',
            parent=f'Package\\{name}',
        )
        return (
            f'<DTS:Executable DTS:refId="Package\\{name}" DTS:CreationName="STOCK:SEQUENCE" '
            f'DTS:ExecutableType="STOCK:SEQUENCE" DTS:ObjectName="{name}">'
            f'<DTS:Executables>{inner}</DTS:Executables></DTS:Executable>'
        )

    plan = ssis_plan({'p.dtsx': package(sequence('A', 'orders') + sequence('B', 'refunds'))})
    names = [t['name'] for t in plan['pipelines'][0]['tasks']]
    assert len(names) == len(set(names)), names
    graph = build(tmp_path, {'etl/p.dtsx': package(sequence('A', 'orders') + sequence('B', 'refunds'))})
    assert any(r.endswith('orders.id') for r in traces(graph, 'out_a')['id'])
    assert not any('refunds' in r for r in traces(graph, 'out_a')['id'])
    assert any(r.endswith('refunds.id') for r in traces(graph, 'out_b')['id'])
    assert not any('orders' in r for r in traces(graph, 'out_b')['id'])
    tasks = [
        n
        for n in graph.nodes.values()
        if n.kind == 'task' and n.attrs.get('operator') == 'Microsoft.Pipeline'
    ]
    assert len(tasks) == 2


# Token characters in names and literals


def test_the_token_characters_in_a_literal_are_not_a_column_read(tmp_path: Path) -> None:
    flow = all_flows(one_flow(["S derive(a = '\u00017\u0002', b = name + '\u00010\u0002') ~> X"]))[0]
    found = formulas(flow)
    assert found['a'] is None
    assert found['b'] is None or '\x01' not in found['b']
    files = data_flow_files(
        [*SOURCE, "S derive(a = name + '\u00017\u0002') ~> X", 'X sink(allowSchemaDrift: false) ~> K'],
        [('S', 'Src')],
        [('K', 'Out')],
    )
    graph = build(tmp_path, {f'adf/{k}': v for k, v in files.items()})
    for node in graph.nodes.values():
        assert '\x01' not in str(node.attrs.get('expression', ''))


def test_a_formula_with_a_token_that_names_no_read_is_dropped() -> None:
    from konstruct.engine.pipelines import _substitute

    assert _substitute('\x010\x02 + 1', ['t.a']) == 't.a + 1'
    assert _substitute('\x017\x02', ['t.a']) is None


# Discovery


def test_only_resources_of_a_factory_are_taken() -> None:
    schema = {
        '$schema': 'https://json-schema.org/draft/2020-12/schema',
        'properties': {'activities': {'type': 'array'}, 'name': {'type': 'string'}},
    }
    files = {
        'pipeline/schema.json': schema,
        'ml/dataset/train.json': '{"a": 1}\n{"a": 2}\n',
        'ml/dataset/meta.json': {'properties': {'rows': 10}},
        'src/trigger/config.json': '// comment\n{"x": 1}',
        'infra/armtemplate_params.json': {'parameters': {}},
        'dataflow/other.json': {'name': 'x', 'properties': {'type': 'text'}},
    }
    plan = adf_plan(files)
    assert plan['pipelines'] == [] and plan['triggers'] == []
    assert warnings_of(plan) == []
    assert not adf_is_factory_file('items/Report.Notebook/.platform')
    assert adf_is_factory_file('items/Load.DataPipeline/.platform')
    assert not ssis_is_ssis_file('notes.txt')


def test_a_repository_with_no_factory_gains_nothing_from_resource_named_folders(tmp_path: Path) -> None:
    schema = {'properties': {'activities': {'type': 'array'}}}
    graph = build(
        tmp_path,
        {
            'models/a.sql': 'select 1 as x',
            'pipeline/schema.json': schema,
            'ml/dataset/meta.json': {'properties': {'rows': 10}},
            'src/trigger/config.json': '// comment\n{"x": 1}',
        },
    )
    assert not [n for n in graph.nodes.values() if n.kind == 'dag']
    assert not [w for w in graph.warnings if 'adf' in w.lower()]
    assert 'adf_pipelines' not in graph.meta['inputs']


# Values known only at run time


def test_a_parameter_with_an_empty_default_names_no_table() -> None:
    activity = copy_activity('C', 'Src', 'ParamDs', out_params={'t': '@pipeline().parameters.t'})
    files = pipeline_files([activity], parameters={'t': {'type': 'string', 'defaultValue': ''}})
    plan = adf_plan(files)
    assert all_flows(plan) == []
    assert not tasks_of(plan)['C']['writes']
    assert any('empty' in w for w in warnings_of(plan))


def test_a_table_that_is_empty_is_an_error() -> None:
    files = pipeline_files([copy_activity('C', 'Src', 'Blank')])
    files['dataset/Blank.json'] = dataset('Blank', '', schema='dbo')
    plan = adf_plan(files)
    assert all_flows(plan) == []
    assert any('empty' in w for w in warnings_of(plan))


def test_a_variable_that_an_activity_sets_is_not_its_default() -> None:
    set_it = {
        'name': 'Set',
        'type': 'SetVariable',
        'typeProperties': {'variableName': 't', 'value': 'real_orders'},
    }
    use = {
        **copy_activity('C', 'Src', 'ParamDs', out_params={'t': "@variables('t')"}),
        'dependsOn': [{'activity': 'Set', 'dependencyConditions': ['Succeeded']}],
    }
    files = pipeline_files([set_it, use], variables={'t': {'type': 'String', 'defaultValue': 'placeholder'}})
    plan = adf_plan(files)
    assert all_flows(plan) == []
    assert any('variable' in w and 't' in w for w in warnings_of(plan))
    append = {'name': 'Add', 'type': 'AppendVariable', 'typeProperties': {'variableName': 't', 'value': 'x'}}
    files = pipeline_files([append, use], variables={'t': {'type': 'Array', 'defaultValue': []}})
    assert all_flows(adf_plan(files)) == []


def test_a_parameter_that_a_caller_or_a_trigger_passes_is_not_its_default() -> None:
    child = pipeline_files(
        [copy_activity('C', 'Src', 'ParamDs', out_params={'t': '@pipeline().parameters.t'})],
        parameters={'t': {'type': 'string', 'defaultValue': 'default_table'}},
    )
    child['pipeline/Child.json'] = child.pop('pipeline/P.json')
    child['pipeline/Child.json']['name'] = 'Child'
    alone = adf_plan(child)
    assert [f['target']['parts'][-1] for f in all_flows(alone)] == ['default_table']
    parent = {
        'name': 'Parent',
        'properties': {
            'activities': [
                {
                    'name': 'Call',
                    'type': 'ExecutePipeline',
                    'typeProperties': {
                        'pipeline': {'referenceName': 'Child', 'type': 'PipelineReference'},
                        'parameters': {'t': 'orders_2024'},
                    },
                }
            ]
        },
    }
    plan = adf_plan({**child, 'pipeline/Parent.json': parent})
    assert all_flows(plan) == []
    assert any('Call' in w and 'default' in w for w in warnings_of(plan))
    trigger = {
        'name': 'T',
        'properties': {
            'type': 'ScheduleTrigger',
            'typeProperties': {'recurrence': {'frequency': 'Day', 'interval': 1}},
            'pipelines': [
                {'pipelineReference': {'referenceName': 'Child'}, 'parameters': {'t': 'from_trigger'}}
            ],
        },
    }
    plan = adf_plan({**child, 'trigger/T.json': trigger})
    assert all_flows(plan) == []
    assert any('T' in w and 'default' in w for w in warnings_of(plan))


def test_a_linked_service_parameter_is_read_from_the_dataset_that_passes_it() -> None:
    linked: dict[str, Any] = {
        'name': 'SqlP',
        'properties': {
            'type': 'AzureSqlDatabase',
            'parameters': {'db': {'type': 'String', 'defaultValue': 'ls_default'}},
            'typeProperties': {'connectionString': 'Server=x;Initial Catalog=@{linkedService().db};'},
        },
    }

    def target(reference: dict[str, Any]) -> list[str]:
        sink = {
            'name': 'D',
            'properties': {
                'type': 'AzureSqlTable',
                'linkedServiceName': {'referenceName': 'SqlP', 'type': 'LinkedServiceReference', **reference},
                'typeProperties': {'schema': 'dbo', 'table': 't'},
            },
        }
        files = pipeline_files([copy_activity('C', 'Src', 'D')])
        plan = adf_plan({**files, 'linkedService/SqlP.json': linked, 'dataset/D.json': sink})
        return next(f['target']['parts'] for f in all_flows(plan))

    assert target({'parameters': {'db': 'warehouse_prod'}}) == ['warehouse_prod', 'dbo', 't']
    assert target({}) == ['ls_default', 'dbo', 't']
    missing = {**linked, 'properties': {**linked['properties'], 'parameters': {'db': {'type': 'String'}}}}
    sink = dataset('D', 't')
    sink['properties']['linkedServiceName'] = {'referenceName': 'SqlP', 'type': 'LinkedServiceReference'}
    plan = adf_plan(
        {
            **pipeline_files([copy_activity('C', 'Src', 'D')]),
            'linkedService/SqlP.json': missing,
            'dataset/D.json': sink,
        }
    )
    assert all(not any('@' in part for part in f['target']['parts']) for f in all_flows(plan))
    assert any('linked service' in w.lower() for w in warnings_of(plan))


# Mapping Data Flows


def test_a_window_column_is_not_an_aggregate_of_the_whole_stream() -> None:
    flow = all_flows(
        one_flow(
            ['S window(over(region), asc(dt, true), running = sum(price), previous = lag(price, 1)) ~> X']
        )
    )[0]
    found = formulas(flow)
    for name in ('running', 'previous'):
        assert 'OVER' in (found[name] or 'OVER')
    assert {r['column'] for c in flow['columns'] if c['name'] == 'running' for r in c['reads']} >= {'price'}


def test_a_column_made_in_a_derive_is_read_from_that_derive_not_from_the_source() -> None:
    for source_lines in (SOURCE, DRIFT):
        flow = all_flows(one_flow(['S derive(a = price * 2, b = a + 1) ~> X'], source=source_lines))[0]
        by_name = {c['name']: c for c in flow['columns']}
        assert {r['column'] for r in by_name['b']['reads']} == {'price'}
        assert formulas(flow)['b'] == '(src.price * 2) + 1'
    flow = all_flows(one_flow(['S derive(price = price * 2, total = price * qty) ~> X']))[0]
    assert formulas(flow)['total'] == '(src.price * 2) * src.qty'


def test_union_by_name_keeps_the_columns_that_only_a_later_input_has() -> None:
    lines = [
        *SOURCE,
        'source(output(id as integer, extra as string, price as decimal(10,2)), allowSchemaDrift: false) ~> T',
        'S, T union(byName: true) ~> X',
        'X sink(allowSchemaDrift: false) ~> K',
    ]
    plan = adf_plan(data_flow_files(lines, [('S', 'Src'), ('T', 'Src2')], [('K', 'Out')]))
    flow = all_flows(plan)[0]
    assert 'extra' in {c['name'] for c in flow['columns']}


def test_formulas_that_sql_cannot_say_exactly_are_not_claimed() -> None:
    body = (
        "S derive(a = concat(name, region), b = name + region, c = toDate(name, 'MM/dd/yyyy'), "
        "d = toString(dt, 'yyyy'), e = toInteger(name, '#,###'), f = dayOfWeek(dt), g = log(price, 10), "
        'h = first(price), i = last(price), j = log(price)) ~> X'
    )
    found = formulas(all_flows(one_flow([body]))[0])
    for name in ('a', 'b'):
        assert 'CONCAT(' not in (found[name] or '')
    for name in ('c', 'd', 'e', 'f', 'h', 'i'):
        assert found[name] is None, (name, found[name])
    assert found['g'] == '(LN(src.price) / LN(10))'
    assert found['j'] == 'LN(src.price)'


@pytest.mark.timing
def test_a_wide_data_flow_costs_in_step_with_its_size() -> None:
    def seconds(columns: int, statements: int) -> float:
        out = ', '.join(f'c{i} as integer' for i in range(columns))
        lines = [f'source(output({out})) ~> S0']
        lines += [f'S{i} filter(c0 > {i}) ~> S{i + 1}' for i in range(statements)]
        lines += [f'S{statements} sink() ~> K']
        files = data_flow_files(lines, [('S0', 'Src')], [('K', 'Out')])
        return best_of(lambda: adf_plan(files))

    small, large = seconds(500, 25), seconds(2000, 100)
    assert large / small < 10, (small, large)


def test_a_data_flow_run_for_each_item_is_read_once() -> None:
    def seconds(items: int) -> float:
        derive = ', '.join(f'd{i} = c{i} * 2' for i in range(400))
        out = ', '.join(f'c{i} as integer' for i in range(400))
        lines = [f'source(output({out})) ~> S', f'S derive({derive}) ~> X', 'X sink() ~> K']
        files = data_flow_files(lines, [('S', 'Src')], [('K', 'Out')])
        inner = [
            {
                'name': f'R{i}',
                'type': 'ExecuteDataFlow',
                'typeProperties': {'dataflow': {'referenceName': 'F', 'type': 'DataFlowReference'}},
            }
            for i in range(10)
        ]
        files['pipeline/P.json'] = {
            'name': 'P',
            'properties': {
                'activities': [
                    {
                        'name': 'Each',
                        'type': 'ForEach',
                        'typeProperties': {'items': list(range(items)), 'activities': inner},
                    }
                ]
            },
        }
        return best_of(lambda: adf_plan(files))

    one, many = seconds(1), seconds(256)
    # Read again for each item it would cost the 256 times of the items; once, a fraction of that.
    assert many / one < 128, (one, many)


def best_of(function: Callable[[], object], times: int = 3) -> float:
    """The median of the runs, so one pause of a loaded machine moves neither end of a ratio."""
    runs = []
    for _ in range(times):
        started = time.perf_counter()
        function()
        runs.append(time.perf_counter() - started)
    return sorted(runs)[len(runs) // 2]


def test_work_is_capped_and_said() -> None:
    columns = 6000
    out = ', '.join(f'c{i} as integer' for i in range(columns))
    lines = [f'source(output({out})) ~> S0']
    lines += [f'S{i} derive(c0 = c0 + 1) ~> S{i + 1}' for i in range(3000)]
    lines += ['S3000 sink() ~> K']
    plan = adf_plan(data_flow_files(lines, [('S0', 'Src')], [('K', 'Out')]))
    assert any('too much' in w for w in warnings_of(plan))


# Copy activities


def csv_dataset(first_row_header: bool) -> dict[str, Any]:
    return {
        'name': 'Csv',
        'properties': {
            'type': 'DelimitedText',
            'linkedServiceName': {'referenceName': 'Lake', 'type': 'LinkedServiceReference'},
            'typeProperties': {
                'location': {'type': 'AzureBlobFSLocation', 'fileSystem': 'raw', 'fileName': 'orders.csv'},
                'firstRowAsHeader': first_row_header,
            },
            'schema': [{'name': 'Prop_0'}, {'name': 'Prop_1'}],
        },
    }


LAKE = {
    'name': 'Lake',
    'properties': {'type': 'AzureBlobFS', 'typeProperties': {'url': 'https://acct.dfs.core.windows.net'}},
}


def copy_plan(translator: Any, header: bool = False) -> list[dict[str, Any]]:
    properties: dict[str, Any] = {
        'source': {'type': 'DelimitedTextSource'},
        'sink': {'type': 'AzureSqlSink'},
    }
    if translator is not None:
        properties['translator'] = translator
    files = {
        **pipeline_files([copy_activity('C', 'Csv', 'Out', properties)]),
        'dataset/Csv.json': csv_dataset(header),
        'linkedService/Lake.json': LAKE,
    }
    return all_flows(adf_plan(files))


def test_a_mapping_by_ordinal_reads_the_column_at_that_place() -> None:
    translator = {
        'type': 'TabularTranslator',
        'mappings': [
            {'source': {'ordinal': 1}, 'sink': {'name': 'order_id'}},
            {'source': {'ordinal': 2}, 'sink': {'name': 'amount'}},
        ],
    }
    flow = copy_plan(translator)[0]
    reads = {c['name']: [r['column'] for r in c['reads']] for c in flow['columns']}
    assert reads == {'order_id': ['Prop_0'], 'amount': ['Prop_1']}


def test_a_headerless_file_with_no_translator_is_mapped_by_position() -> None:
    flow = copy_plan(None)[0]
    reads = {c['name']: [r['column'] for r in c['reads']] for c in flow['columns']}
    assert reads == {'order_id': ['Prop_0'], 'amount': ['Prop_1']}


def test_a_query_of_a_store_that_is_not_sql_is_not_analysed_as_sql() -> None:
    cosmos = {
        'source': {'type': 'CosmosDbSqlApiSource', 'query': 'SELECT c.id, c.total FROM c WHERE c.kind = 1'},
        'sink': {},
    }
    files = pipeline_files([copy_activity('C', 'Src', 'Out', cosmos)])
    plan = adf_plan(files)
    for flow in all_flows(plan):
        assert all(t['kind'] != 'query' for t in flow['reads'])
    assert any('not SQL' in w or 'not read as SQL' in w for w in warnings_of(plan))


def test_a_dotted_name_in_brackets_is_one_part() -> None:
    files = pipeline_files([copy_activity('C', 'Src', 'Dotted')])
    dotted = dataset('Dotted', 'x')
    dotted['properties']['typeProperties'] = {'tableName': '[dbo].[a.b]'}
    files['dataset/Dotted.json'] = dotted
    flow = all_flows(adf_plan(files))[0]
    assert flow['target']['parts'] == ['wh', 'dbo', 'a.b']


# SSIS


def derived_column_package(replace: bool) -> str:
    amount = lineage('Src', 'amount')
    if replace:
        inputs = input_column(
            'DC',
            'In',
            'amount',
            amount,
            prop('Expression', '#{' + amount + '} * 100') + prop('FriendlyExpression', 'amount * 100'),
            'usageType="readWrite"',
        )
        outputs = ''
    else:
        inputs = ''
        outputs = (
            f'<outputColumn refId="{lineage("DC", "n2", "DOut")}" name="n2" dataType="wstr" '
            f'lineageId="{lineage("DC", "n2", "DOut")}"><properties>'
            + prop('Expression', '[UPPER](#{' + lineage('Src', 'name') + '})')
            + '</properties></outputColumn>'
        )
    component = (
        '<component refId="Package\\DFT\\DC" componentClassID="Microsoft.DerivedColumn" name="DC"><inputs>'
        f'<input refId="Package\\DFT\\DC.Inputs[In]" name="In"><inputColumns>{inputs}</inputColumns></input></inputs>'
        f'<outputs><output refId="Package\\DFT\\DC.Outputs[DOut]" name="DOut"><outputColumns>{outputs}'
        '</outputColumns></output></outputs></component>'
    )
    cols = [('amount', amount)] if replace else [('n2', lineage('DC', 'n2', 'DOut'))]
    dest = destination('Dst', '[dbo].[out]', cols)
    paths = path(SOURCE_OUTPUT, 'Package\\DFT\\DC.Inputs[In]') + path(
        'Package\\DFT\\DC.Outputs[DOut]', 'Package\\DFT\\Dst.Inputs[In]'
    )
    return package(data_flow(ORDERS + component + dest, paths))


def test_a_derived_column_that_replaces_a_column_is_not_a_copy_of_it() -> None:
    flow = all_flows(ssis_plan({'p.dtsx': derived_column_package(replace=True)}))[0]
    assert formulas(flow)['amount'] == 'orders.amount * 100'


def test_a_bracketed_function_name_is_read() -> None:
    flow = all_flows(ssis_plan({'p.dtsx': derived_column_package(replace=False)}))[0]
    assert formulas(flow)['n2'] == 'UPPER(orders.name)'


def sql_task(statement: str, expression: str = '', body: str = '') -> str:
    return (
        '<DTS:Executable DTS:refId="Package\\SQL" DTS:CreationName="Microsoft.ExecuteSQLTask" '
        'DTS:ExecutableType="Microsoft.ExecuteSQLTask" DTS:ObjectName="SQL">'
        + expression
        + '<DTS:ObjectData><SQLTask:SqlTaskData SQLTask:Connection="{C1}" '
        f'SQLTask:SqlStatementSource="{statement}" {body}/></DTS:ObjectData></DTS:Executable>'
    )


def test_a_property_expression_on_the_sql_of_a_task_drops_the_sql() -> None:
    expression = (
        '<DTS:PropertyExpression DTS:Name="SqlStatementSource">"INSERT INTO dbo.real SELECT * FROM dbo." '
        '+ @[User::T]</DTS:PropertyExpression>'
    )
    plan = ssis_plan({'p.dtsx': package(sql_task('INSERT INTO dbo.design_time SELECT 1', expression))})
    assert tasks_of(plan)['SQL']['sql'] == []
    assert any('expression' in w for w in warnings_of(plan))


def test_property_expressions_on_what_a_component_reads_or_writes_are_not_used() -> None:
    dest = destination('Dst', '[dbo].[out]', [('id', lineage('Src', 'id'))])
    paths = path(SOURCE_OUTPUT, 'Package\\DFT\\Dst.Inputs[In]')
    on_source = (
        '<DTS:PropertyExpression DTS:Name="[Src].[OpenRowset]">@[User::SourceTable]</DTS:PropertyExpression>'
    )
    plan = ssis_plan({'p.dtsx': package(data_flow(ORDERS + dest, paths, expr=on_source))})
    assert all('orders' not in t['parts'] for f in all_flows(plan) for t in f['reads'])
    assert any('expression' in w for w in warnings_of(plan))
    on_catalog = '<DTS:PropertyExpression DTS:Name="InitialCatalog">@[$Project::Db]</DTS:PropertyExpression>'
    plan = ssis_plan({'p.dtsx': package(data_flow(ORDERS + dest, paths), conn_expr=on_catalog)})
    for flow in all_flows(plan):
        assert 'sales' not in flow['target']['parts']
    assert any('expression' in w for w in warnings_of(plan))
    on_string = (
        '<DTS:PropertyExpression DTS:Name="ConnectionString">@[$Project::Conn]</DTS:PropertyExpression>'
    )
    plan = ssis_plan({'p.dtsx': package(data_flow(ORDERS + dest, paths), conn_expr=on_string)})
    assert all('sales' not in f['target']['parts'] for f in all_flows(plan))
    on_server = '<DTS:PropertyExpression DTS:Name="ServerName">@[$Project::Server]</DTS:PropertyExpression>'
    plan = ssis_plan({'p.dtsx': package(data_flow(ORDERS + dest, paths), conn_expr=on_server)})
    assert any('expression' in w for w in warnings_of(plan))


def test_a_destination_named_by_a_variable_is_not_its_open_rowset() -> None:
    for mode in ('1', '4'):
        dest = destination('Dst', '[dbo].[stale_name]', [('id', lineage('Src', 'id'))], mode=mode)
        plan = ssis_plan(
            {'p.dtsx': package(data_flow(ORDERS + dest, path(SOURCE_OUTPUT, 'Package\\DFT\\Dst.Inputs[In]')))}
        )
        assert all('stale_name' not in f['target']['parts'] for f in all_flows(plan))
        assert any('Dst' in w for w in warnings_of(plan))


def test_a_variable_a_loop_assigns_is_not_its_design_time_value() -> None:
    loop = (
        '<DTS:Executable DTS:refId="Package\\Loop" DTS:CreationName="STOCK:FOREACHLOOP" '
        'DTS:ExecutableType="STOCK:FOREACHLOOP" DTS:ObjectName="Loop"><DTS:ForEachVariableMappings>'
        '<DTS:ForEachVariableMapping DTS:VariableName="User::T" DTS:ValueIndex="0"/></DTS:ForEachVariableMappings>'
        '<DTS:Executables><DTS:Executable DTS:refId="Package\\Loop\\SQL" DTS:CreationName="Microsoft.ExecuteSQLTask" '
        'DTS:ExecutableType="Microsoft.ExecuteSQLTask" DTS:ObjectName="SQL"><DTS:ObjectData>'
        '<SQLTask:SqlTaskData SQLTask:SqlStmtSourceType="Variable" SQLTask:SqlStatementSource="User::T" />'
        '</DTS:ObjectData></DTS:Executable></DTS:Executables></DTS:Executable>'
    )
    variable = (
        '<DTS:Variables><DTS:Variable DTS:ObjectName="T" DTS:Namespace="User"><DTS:VariableValue>'
        'TRUNCATE TABLE dbo.placeholder</DTS:VariableValue></DTS:Variable></DTS:Variables>'
    )
    plan = ssis_plan({'p.dtsx': package(loop, variables=variable)})
    assert tasks_of(plan)['SQL']['sql'] == []
    assert any('T' in w for w in warnings_of(plan))


def merge_join_package() -> str:
    customers = source('Src2', '[dbo].[customers]', [('id', 'i4'), ('cname', 'wstr')])

    def side(name: str, component: str, columns: list[str]) -> str:
        cols = ''.join(
            input_column(
                'MJ', name, c, lineage(component, c), prop('SortKeyPosition', '1' if c == 'id' else '0')
            )
            for c in columns
        )
        return f'<input refId="Package\\DFT\\MJ.Inputs[{name}]" name="{name}"><inputColumns>{cols}</inputColumns></input>'

    outputs = [
        ('id', 'Merge Join Left Input', 'id'),
        ('amount', 'Merge Join Left Input', 'amount'),
        ('cname', 'Merge Join Right Input', 'cname'),
    ]
    out_cols = ''.join(
        f'<outputColumn refId="{lineage("MJ", c, "MOut")}" name="{c}" lineageId="{lineage("MJ", c, "MOut")}">'
        '<properties>'
        + prop('InputColumnID', '#{Package\\DFT\\MJ.Inputs[' + inp + '].Columns[' + src + ']}')
        + '</properties></outputColumn>'
        for c, inp, src in outputs
    )
    join = (
        '<component refId="Package\\DFT\\MJ" componentClassID="Microsoft.MergeJoin" name="MJ"><properties>'
        + prop('JoinType', '1')
        + '</properties><inputs>'
        + side('Merge Join Left Input', 'Src', ['id', 'amount'])
        + side('Merge Join Right Input', 'Src2', ['id', 'cname'])
        + '</inputs><outputs><output refId="Package\\DFT\\MJ.Outputs[MOut]" name="MOut"><outputColumns>'
        + out_cols
        + '</outputColumns></output></outputs></component>'
    )
    dest = destination('Dst', '[dbo].[out]', [(c, lineage('MJ', c, 'MOut')) for c, _, _ in outputs])
    paths = (
        path(SOURCE_OUTPUT, 'Package\\DFT\\MJ.Inputs[Merge Join Left Input]')
        + path('Package\\DFT\\Src2.Outputs[Out]', 'Package\\DFT\\MJ.Inputs[Merge Join Right Input]')
        + path('Package\\DFT\\MJ.Outputs[MOut]', 'Package\\DFT\\Dst.Inputs[In]')
    )
    return package(data_flow(ORDERS + customers + join + dest, paths))


def test_a_merge_join_output_names_its_input_column_by_reference() -> None:
    flow = all_flows(ssis_plan({'p.dtsx': merge_join_package()}))[0]
    assert formulas(flow) == {'id': 'orders.id', 'amount': 'orders.amount', 'cname': 'customers.cname'}
    keys = {(flow['reads'][r['table']]['parts'][-1], r['column']) for r in flow['references']}
    assert keys == {('orders', 'id'), ('customers', 'id')}


def test_components_with_no_rule_are_a_warning_not_a_guess() -> None:
    other = (
        '<component refId="Package\\DFT\\Fz" componentClassID="Microsoft.FuzzyLookup" name="Fz"><inputs>'
        '<input refId="Package\\DFT\\Fz.Inputs[In]" name="In"><inputColumns>'
        + input_column('Fz', 'In', 'name', lineage('Src', 'name'))
        + '</inputColumns></input></inputs><outputs><output refId="Package\\DFT\\Fz.Outputs[O]" name="O">'
        '<outputColumns><outputColumn refId="Package\\DFT\\Fz.Outputs[O].Columns[name]" name="name" '
        'lineageId="Package\\DFT\\Fz.Outputs[O].Columns[name]"/></outputColumns></output></outputs></component>'
    )
    dest = destination('Dst', '[dbo].[out]', [('name', 'Package\\DFT\\Fz.Outputs[O].Columns[name]')])
    paths = path(SOURCE_OUTPUT, 'Package\\DFT\\Fz.Inputs[In]') + path(
        'Package\\DFT\\Fz.Outputs[O]', 'Package\\DFT\\Dst.Inputs[In]'
    )
    plan = ssis_plan({'p.dtsx': package(data_flow(ORDERS + other + dest, paths))})
    assert any('Fz' in w and 'not followed' in w for w in warnings_of(plan))
    assert formulas(all_flows(plan)[0])['name'] is None


def test_an_ole_db_command_is_the_sql_it_runs() -> None:
    command = (
        '<component refId="Package\\DFT\\Cmd" componentClassID="Microsoft.OLEDBCommand" name="Cmd"><properties>'
        + prop('SqlCommand', 'UPDATE dbo.customers SET amount = ? WHERE id = ?')
        + '</properties>'
        + CONNECTIONS
        + '<inputs><input refId="Package\\DFT\\Cmd.Inputs[In]" name="In"><inputColumns>'
        + input_column('Cmd', 'In', 'amount', lineage('Src', 'amount'))
        + '</inputColumns></input></inputs></component>'
    )
    plan = ssis_plan(
        {'p.dtsx': package(data_flow(ORDERS + command, path(SOURCE_OUTPUT, 'Package\\DFT\\Cmd.Inputs[In]')))}
    )
    texts = [s['text'] for t in tasks_of(plan).values() for s in t['sql']]
    assert any('UPDATE dbo.customers' in text for text in texts)


def test_odbc_and_sql_server_destinations_are_destinations() -> None:
    for class_id in ('Microsoft.SSISODBCDst', 'Microsoft.ODBCDestination', 'Microsoft.SQLServerDestination'):
        dest = destination('Dst', 'dbo.odbc_target', [('id', lineage('Src', 'id'))], class_id=class_id)
        plan = ssis_plan(
            {'p.dtsx': package(data_flow(ORDERS + dest, path(SOURCE_OUTPUT, 'Package\\DFT\\Dst.Inputs[In]')))}
        )
        assert [f['target']['parts'][-1] for f in all_flows(plan)] == ['odbc_target'], class_id


def test_character_map_in_place_and_merge_are_followed() -> None:
    mapped = (
        '<component refId="Package\\DFT\\CM" componentClassID="Microsoft.CharacterMap" name="CM"><inputs>'
        '<input refId="Package\\DFT\\CM.Inputs[In]" name="In"><inputColumns>'
        + input_column(
            'CM', 'In', 'name', lineage('Src', 'name'), prop('MapFlags', '512'), 'usageType="readWrite"'
        )
        + '</inputColumns></input></inputs><outputs><output refId="Package\\DFT\\CM.Outputs[COut]" name="COut">'
        '<outputColumns/></output></outputs></component>'
    )
    dest = destination('Dst', '[dbo].[out]', [('name', lineage('Src', 'name'))])
    paths = path(SOURCE_OUTPUT, 'Package\\DFT\\CM.Inputs[In]') + path(
        'Package\\DFT\\CM.Outputs[COut]', 'Package\\DFT\\Dst.Inputs[In]'
    )
    flow = all_flows(ssis_plan({'p.dtsx': package(data_flow(ORDERS + mapped + dest, paths))}))[0]
    assert formulas(flow)['name'] == 'UPPER(orders.name)'


def test_executables_of_one_name_in_two_containers_are_two_tasks() -> None:
    def sequence(name: str) -> str:
        return (
            f'<DTS:Executable DTS:refId="Package\\{name}" DTS:CreationName="STOCK:SEQUENCE" '
            f'DTS:ExecutableType="STOCK:SEQUENCE" DTS:ObjectName="{name}"><DTS:Executables>'
            f'<DTS:Executable DTS:refId="Package\\{name}\\Run SQL" DTS:CreationName="Microsoft.ExecuteSQLTask" '
            f'DTS:ExecutableType="Microsoft.ExecuteSQLTask" DTS:ObjectName="Run SQL"><DTS:ObjectData>'
            f'<SQLTask:SqlTaskData SQLTask:SqlStatementSource="TRUNCATE TABLE dbo.{name}" />'
            '</DTS:ObjectData></DTS:Executable></DTS:Executables></DTS:Executable>'
        )

    plan = ssis_plan({'p.dtsx': package(sequence('A') + sequence('B'))})
    tasks = plan['pipelines'][0]['tasks']
    names = [t['name'] for t in tasks]
    assert len(names) == len(set(names)), names
    parents = {t['name']: t.get('parent') for t in tasks}
    assert all(p is None or p in names for p in parents.values())
    texts = sorted(s['text'] for t in tasks for s in t['sql'])
    assert texts == ['TRUNCATE TABLE dbo.A', 'TRUNCATE TABLE dbo.B']


def test_null_with_a_type_is_a_typed_null() -> None:
    amount = lineage('Src', 'amount')
    component = (
        '<component refId="Package\\DFT\\DC" componentClassID="Microsoft.DerivedColumn" name="DC"><inputs>'
        '<input refId="Package\\DFT\\DC.Inputs[In]" name="In"><inputColumns/></input></inputs><outputs>'
        '<output refId="Package\\DFT\\DC.Outputs[DOut]" name="DOut"><outputColumns>'
        f'<outputColumn refId="{lineage("DC", "c", "DOut")}" name="c" dataType="i4" '
        f'lineageId="{lineage("DC", "c", "DOut")}"><properties>'
        + prop('Expression', 'ISNULL(#{' + amount + '}) ? NULL(DT_I4) : #{' + amount + '}')
        + '</properties></outputColumn></outputColumns></output></outputs></component>'
    )
    dest = destination('Dst', '[dbo].[out]', [('c', lineage('DC', 'c', 'DOut'))])
    paths = path(SOURCE_OUTPUT, 'Package\\DFT\\DC.Inputs[In]') + path(
        'Package\\DFT\\DC.Outputs[DOut]', 'Package\\DFT\\Dst.Inputs[In]'
    )
    flow = all_flows(ssis_plan({'p.dtsx': package(data_flow(ORDERS + component + dest, paths))}))[0]
    assert 'CAST(NULL AS INT)' in (formulas(flow)['c'] or '')


def test_a_dotted_name_in_brackets_is_one_part_in_a_destination() -> None:
    dest = destination('Dst', '[dbo].[a.b]', [('id', lineage('Src', 'id'))])
    plan = ssis_plan(
        {'p.dtsx': package(data_flow(ORDERS + dest, path(SOURCE_OUTPUT, 'Package\\DFT\\Dst.Inputs[In]')))}
    )
    assert all_flows(plan)[0]['target']['parts'] == ['sales', 'dbo', 'a.b']


def test_a_formula_too_long_to_keep_is_a_warning() -> None:
    derive = ', '.join(['a = ' + ' + '.join(['name'] * 4000)])
    plan = one_flow([f'S derive({derive}) ~> X'])
    assert any('too long' in w for w in warnings_of(plan))


# Sixteen times the size costs about 25 times as much on a quiet machine and has cost 96 times as
# much on a busy runner, where each run of the large size takes thousands of page faults for memory
# the allocator handed back after the last run and the small size takes almost none. Work that grew
# with the square of the size would cost 256 times as much, so the bound sits halfway to it.
IN_STEP = 128


def best_of_both(
    small: Callable[[], object], large: Callable[[], object], runs: int = 7
) -> tuple[float, float]:
    """The fastest of ``runs`` timings of each, taken in turn, so that a slow spell on a shared
    machine falls on both sizes alike rather than on one."""
    t_small = t_large = float('inf')
    for _ in range(runs):
        started = time.perf_counter()
        small()
        t_small = min(t_small, time.perf_counter() - started)
        started = time.perf_counter()
        large()
        t_large = min(t_large, time.perf_counter() - started)
    return t_small, t_large


@pytest.mark.timing
def test_long_chains_and_many_constraints_cost_in_step_with_their_size() -> None:
    def chain(n: int) -> str:
        comps, paths, prev = [], [], SOURCE_OUTPUT
        for i in range(n):
            comps.append(
                f'<component refId="Package\\DFT\\M{i}" componentClassID="Microsoft.Multicast" name="M{i}"><inputs>'
                f'<input refId="Package\\DFT\\M{i}.Inputs[In]" name="In"/></inputs><outputs>'
                f'<output refId="Package\\DFT\\M{i}.Outputs[O]" name="O"/></outputs></component>'
            )
            paths.append(path(prev, f'Package\\DFT\\M{i}.Inputs[In]'))
            prev = f'Package\\DFT\\M{i}.Outputs[O]'
        dest = destination('Dst', '[dbo].[t]', [('id', lineage('Src', 'id'))])
        paths.append(path(prev, 'Package\\DFT\\Dst.Inputs[In]'))
        return package(data_flow(ORDERS + ''.join(comps[::-1]) + dest, ''.join(paths)))

    small, large = chain(1000), chain(16000)
    t_small, t_large = best_of_both(
        lambda: ssis_plan({'p.dtsx': small}), lambda: ssis_plan({'p.dtsx': large})
    )
    assert t_large / t_small < IN_STEP, (t_small, t_large)

    def constraints(n: int) -> str:
        executables = ''.join(
            f'<DTS:Executable DTS:refId="Package\\T{i}" DTS:CreationName="X" DTS:ExecutableType="X" '
            f'DTS:ObjectName="T{i}"/>'
            for i in range(n)
        )
        links = ''.join(
            f'<DTS:PrecedenceConstraint DTS:From="Package\\T{i}" DTS:To="Package\\T{i + 1}"/>'
            for i in range(n - 1)
        )
        return package(
            executables, constraints=f'<DTS:PrecedenceConstraints>{links}</DTS:PrecedenceConstraints>'
        )

    small, large = constraints(1250), constraints(20000)
    t_small, t_large = best_of_both(
        lambda: ssis_plan({'p.dtsx': small}), lambda: ssis_plan({'p.dtsx': large})
    )
    assert t_large / t_small < IN_STEP, (t_small, t_large)


# The components with a rule of their own


def component(name: str, class_id: str, inputs: str = '', outputs: str = '', props: str = '') -> str:
    return (
        f'<component refId="Package\\DFT\\{name}" componentClassID="{class_id}" name="{name}">'
        f'<properties>{props}</properties><inputs>{inputs}</inputs><outputs>{outputs}</outputs></component>'
    )


def flow_through(
    middle: str, in_name: str, out_name: str, out_lineage: list[tuple[str, str]]
) -> dict[str, Any]:
    dest = destination('Dst', '[dbo].[out]', out_lineage)
    paths = path(SOURCE_OUTPUT, f'Package\\DFT\\{in_name}.Inputs[In]') + path(
        f'Package\\DFT\\{out_name}.Outputs[Out]', 'Package\\DFT\\Dst.Inputs[In]'
    )
    return all_flows(ssis_plan({'p.dtsx': package(data_flow(ORDERS + middle + dest, paths))}))[0]


def test_data_conversion_casts_the_column_it_names() -> None:
    amount = lineage('Src', 'amount')
    out = lineage('DC', 'amount_text')
    convert = component(
        'DC',
        'Microsoft.DataConvert',
        '<input refId="Package\\DFT\\DC.Inputs[In]" name="In"><inputColumns>'
        + input_column('DC', 'In', 'amount', amount)
        + '</inputColumns></input>',
        '<output refId="Package\\DFT\\DC.Outputs[Out]" name="Out"><outputColumns>'
        f'<outputColumn refId="{out}" name="amount_text" dataType="wstr" length="10" lineageId="{out}">'
        '<properties>' + prop('SourceInputColumnLineageID', '#{' + amount + '}') + '</properties>'
        '</outputColumn></outputColumns></output>',
    )
    flow = flow_through(convert, 'DC', 'DC', [('amount_text', out)])
    assert formulas(flow)['amount_text'] == 'CAST(orders.amount AS VARCHAR(10))'


def test_aggregate_groups_and_sums() -> None:
    idc, amount = lineage('Src', 'id'), lineage('Src', 'amount')
    group, total = lineage('Agg', 'id'), lineage('Agg', 'total')
    aggregate = component(
        'Agg',
        'Microsoft.Aggregate',
        '<input refId="Package\\DFT\\Agg.Inputs[In]" name="In"><inputColumns>'
        + input_column('Agg', 'In', 'id', idc)
        + input_column('Agg', 'In', 'amount', amount)
        + '</inputColumns></input>',
        '<output refId="Package\\DFT\\Agg.Outputs[Out]" name="Out"><outputColumns>'
        f'<outputColumn refId="{group}" name="id" lineageId="{group}"><properties>'
        + prop('AggregationType', '0')
        + prop('AggregationColumnId', '#{' + idc + '}')
        + f'</properties></outputColumn><outputColumn refId="{total}" name="total" lineageId="{total}">'
        '<properties>'
        + prop('AggregationType', '4')
        + prop('AggregationColumnId', '#{' + amount + '}')
        + '</properties></outputColumn></outputColumns></output>',
    )
    flow = flow_through(aggregate, 'Agg', 'Agg', [('id', group), ('total', total)])
    assert formulas(flow)['total'] == 'SUM(orders.amount)'
    assert {c['name']: c['transform'] for c in flow['columns']}['id'] == 'direct'


def test_a_conditional_split_decides_rows_by_the_columns_it_reads() -> None:
    amount, idc = lineage('Src', 'amount'), lineage('Src', 'id')
    split = component(
        'Spl',
        'Microsoft.ConditionalSplit',
        '<input refId="Package\\DFT\\Spl.Inputs[In]" name="In"><inputColumns>'
        + input_column('Spl', 'In', 'amount', amount)
        + '</inputColumns></input>',
        '<output refId="Package\\DFT\\Spl.Outputs[Out]" name="Out"><properties>'
        + prop('Expression', '#{' + amount + '} > 5')
        + '</properties><outputColumns/></output>',
    )
    dest = destination('Dst', '[dbo].[out]', [('id', idc)])
    paths = path(SOURCE_OUTPUT, 'Package\\DFT\\Spl.Inputs[In]') + path(
        'Package\\DFT\\Spl.Outputs[Out]', 'Package\\DFT\\Dst.Inputs[In]'
    )
    flow = all_flows(ssis_plan({'p.dtsx': package(data_flow(ORDERS + split + dest, paths))}))[0]
    assert {r['column'] for r in flow['references']} == {'amount'}


def test_union_all_is_one_formula_only_when_every_input_gives_the_same() -> None:
    other = source('Src2', '[dbo].[customers]', [('id', 'i4')])
    out = lineage('U', 'id', 'UOut')

    def side(name: str, component_name: str) -> str:
        return (
            f'<input refId="Package\\DFT\\U.Inputs[{name}]" name="{name}"><inputColumns>'
            + input_column(
                'U',
                name,
                'id',
                lineage(component_name, 'id'),
                prop('OutputColumnLineageID', '#{' + out + '}'),
            )
            + '</inputColumns></input>'
        )

    union = component(
        'U',
        'Microsoft.UnionAll',
        side('In1', 'Src') + side('In2', 'Src2'),
        '<output refId="Package\\DFT\\U.Outputs[UOut]" name="UOut"><outputColumns>'
        f'<outputColumn refId="{out}" name="id" lineageId="{out}"/></outputColumns></output>',
    )
    dest = destination('Dst', '[dbo].[out]', [('id', out)])
    paths = (
        path(SOURCE_OUTPUT, 'Package\\DFT\\U.Inputs[In1]')
        + path('Package\\DFT\\Src2.Outputs[Out]', 'Package\\DFT\\U.Inputs[In2]')
        + path('Package\\DFT\\U.Outputs[UOut]', 'Package\\DFT\\Dst.Inputs[In]')
    )
    flow = all_flows(ssis_plan({'p.dtsx': package(data_flow(ORDERS + other + union + dest, paths))}))[0]
    column = flow['columns'][0]
    assert {flow['reads'][r['table']]['parts'][-1] for r in column['reads']} == {'orders', 'customers'}
    assert formulas(flow)['id'] is None


def test_aggregate_types_are_microsofts_numbering() -> None:
    types = {
        '0': None,
        '1': 'COUNT',
        '2': 'COUNT(*)',
        '3': 'COUNT(DISTINCT',
        '4': 'SUM',
        '5': 'AVG',
        '6': 'MIN',
        '7': 'MAX',
    }
    columns, outputs = '', []
    for number in types:
        name = f'c{number}'
        out = lineage('Agg', name)
        outputs.append((name, out))
        columns += (
            f'<outputColumn refId="{out}" name="{name}" lineageId="{out}"><properties>'
            + prop('AggregationType', number)
            + prop('AggregationColumnId', '#{' + lineage('Src', 'amount') + '}')
            + '</properties></outputColumn>'
        )
    aggregate = component(
        'Agg',
        'Microsoft.Aggregate',
        '<input refId="Package\\DFT\\Agg.Inputs[In]" name="In"><inputColumns>'
        + input_column('Agg', 'In', 'amount', lineage('Src', 'amount'))
        + '</inputColumns></input>',
        f'<output refId="Package\\DFT\\Agg.Outputs[Out]" name="Out"><outputColumns>{columns}</outputColumns></output>',
    )
    flow = flow_through(aggregate, 'Agg', 'Agg', outputs)
    found = formulas(flow)
    for number, function in types.items():
        text = found[f'c{number}']
        if function is None:
            assert text == 'orders.amount', (number, text)
        else:
            assert text is not None and text.startswith(function), (number, text)


# Round 2

DC_IN = 'Package\\DFT\\DC.Inputs[In]'
DC_OUT = 'Package\\DFT\\DC.Outputs[DOut]'


def replacing(name: str, column: str, expression: str) -> str:
    """A Derived Column that replaces `column` of the source with `expression`."""
    return (
        f'<component refId="Package\\DFT\\{name}" componentClassID="Microsoft.DerivedColumn" name="{name}"><inputs>'
        f'<input refId="Package\\DFT\\{name}.Inputs[In]" name="In"><inputColumns>'
        + input_column(
            name,
            'In',
            column,
            lineage('Src', column),
            prop('Expression', expression),
            'usageType="readWrite"',
        )
        + f'</inputColumns></input></inputs><outputs><output refId="Package\\DFT\\{name}.Outputs[DOut]" name="DOut">'
        '<outputColumns/></output></outputs></component>'
    )


def by_target(plan: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {f['target']['parts'][-1]: f for f in all_flows(plan)}


def test_a_column_one_branch_replaces_is_the_original_on_the_others() -> None:
    amount = lineage('Src', 'amount')
    multicast = component(
        'MC',
        'Microsoft.Multicast',
        '<input refId="Package\\DFT\\MC.Inputs[In]" name="In"/>',
        '<output refId="Package\\DFT\\MC.Outputs[O1]" name="O1"/><output refId="Package\\DFT\\MC.Outputs[O2]" name="O2"/>',
    )
    dc = replacing('DC', 'amount', '#{' + amount + '} * 100')
    clean = destination('DstA', '[dbo].[clean]', [('amount', amount)])
    raw = destination('DstB', '[dbo].[raw_archive]', [('amount', amount)])
    paths = (
        path(SOURCE_OUTPUT, 'Package\\DFT\\MC.Inputs[In]')
        + path('Package\\DFT\\MC.Outputs[O1]', DC_IN)
        + path(DC_OUT, 'Package\\DFT\\DstA.Inputs[In]')
        + path('Package\\DFT\\MC.Outputs[O2]', 'Package\\DFT\\DstB.Inputs[In]')
    )
    plan = ssis_plan({'p.dtsx': package(data_flow(ORDERS + multicast + dc + clean + raw, paths))})
    flows = by_target(plan)
    assert formulas(flows['clean'])['amount'] == 'orders.amount * 100'
    assert formulas(flows['raw_archive'])['amount'] == 'orders.amount'
    assert flows['raw_archive']['columns'][0]['transform'] == 'direct'


def test_a_conditional_split_branch_that_replaces_a_column_leaves_the_rejects_alone() -> None:
    name, idc = lineage('Src', 'name'), lineage('Src', 'id')
    split = component(
        'CS',
        'Microsoft.ConditionalSplit',
        '<input refId="Package\\DFT\\CS.Inputs[In]" name="In"/>',
        '<output refId="Package\\DFT\\CS.Outputs[Valid]" name="Valid"><properties>'
        + prop('Expression', '!ISNULL(#{' + idc + '})')
        + '</properties></output><output refId="Package\\DFT\\CS.Outputs[Default]" name="Default"/>',
    )
    dc = replacing('DC', 'name', 'UPPER(#{' + name + '})')
    good = destination('DstA', '[dbo].[customers]', [('name', name)])
    bad = destination('DstB', '[dbo].[rejected]', [('name', name)])
    paths = (
        path(SOURCE_OUTPUT, 'Package\\DFT\\CS.Inputs[In]')
        + path('Package\\DFT\\CS.Outputs[Valid]', DC_IN)
        + path(DC_OUT, 'Package\\DFT\\DstA.Inputs[In]')
        + path('Package\\DFT\\CS.Outputs[Default]', 'Package\\DFT\\DstB.Inputs[In]')
    )
    flows = by_target(ssis_plan({'p.dtsx': package(data_flow(ORDERS + split + dc + good + bad, paths))}))
    assert formulas(flows['customers'])['name'] == 'UPPER(orders.name)'
    assert formulas(flows['rejected'])['name'] == 'orders.name'


def test_a_union_of_a_replaced_and_an_unreplaced_branch_is_not_the_replacement() -> None:
    amount, idc = lineage('Src', 'amount'), lineage('Src', 'id')
    lookup = component(
        'LK',
        'Microsoft.Lookup',
        '<input refId="Package\\DFT\\LK.Inputs[In]" name="In"><inputColumns>'
        + input_column('LK', 'In', 'id', idc, prop('JoinToReferenceColumn', 'id'))
        + '</inputColumns></input>',
        '<output refId="Package\\DFT\\LK.Outputs[Match]" name="Match"/>'
        '<output refId="Package\\DFT\\LK.Outputs[NoMatch]" name="NoMatch"/>',
        prop('SqlCommand', 'select * from [dbo].[dim]'),
    ).replace('</properties>', '</properties>' + CONNECTIONS, 1)
    dc = replacing('DC', 'amount', '0')
    out = lineage('UA', 'amount', 'UO')

    def side(name: str) -> str:
        return (
            f'<input refId="Package\\DFT\\UA.Inputs[{name}]" name="{name}"><inputColumns>'
            + input_column('UA', name, 'amount', amount, prop('OutputColumnLineageID', '#{' + out + '}'))
            + '</inputColumns></input>'
        )

    union = component(
        'UA',
        'Microsoft.UnionAll',
        side('I1') + side('I2'),
        '<output refId="Package\\DFT\\UA.Outputs[UO]" name="UO"><outputColumns>'
        f'<outputColumn refId="{out}" name="amount" dataType="i4" lineageId="{out}"/></outputColumns></output>',
    )
    dest = destination('Dst', '[dbo].[fact]', [('amount', out)])
    paths = (
        path(SOURCE_OUTPUT, 'Package\\DFT\\LK.Inputs[In]')
        + path('Package\\DFT\\LK.Outputs[Match]', 'Package\\DFT\\UA.Inputs[I1]')
        + path('Package\\DFT\\LK.Outputs[NoMatch]', DC_IN)
        + path(DC_OUT, 'Package\\DFT\\UA.Inputs[I2]')
        + path('Package\\DFT\\UA.Outputs[UO]', 'Package\\DFT\\Dst.Inputs[In]')
    )
    flow = all_flows(ssis_plan({'p.dtsx': package(data_flow(ORDERS + lookup + dc + union + dest, paths))}))[0]
    column = flow['columns'][0]
    assert formulas(flow)['amount'] is None
    assert {r['column'] for r in column['reads']} == {'amount'}


def test_a_destination_no_path_reaches_does_not_claim_a_replaced_column() -> None:
    amount = lineage('Src', 'amount')
    dc = replacing('DC', 'amount', '#{' + amount + '} * 100')
    dest = destination('Dst', '[dbo].[out]', [('amount', amount)])
    paths = path(SOURCE_OUTPUT, DC_IN)
    flow = all_flows(ssis_plan({'p.dtsx': package(data_flow(ORDERS + dc + dest, paths))}))[0]
    assert formulas(flow)['amount'] is None
    assert {r['column'] for r in flow['columns'][0]['reads']} == {'amount'}


def test_an_expression_task_assigns_a_variable_the_file_gives_a_value() -> None:
    variable = (
        '<DTS:Variables><DTS:Variable DTS:ObjectName="T" DTS:Namespace="User"><DTS:VariableValue>'
        'dbo.design_time</DTS:VariableValue></DTS:Variable></DTS:Variables>'
    )
    task = (
        '<DTS:Executable DTS:refId="Package\\Set T" DTS:CreationName="Microsoft.ExpressionTask" '
        'DTS:ExecutableType="Microsoft.ExpressionTask" DTS:ObjectName="Set T"><DTS:ObjectData>'
        '<ExpressionTask Expression="@[User::T] = &quot;dbo.real&quot;" /></DTS:ObjectData></DTS:Executable>'
    )
    dest = destination('Dst', '[dbo].[ignored]', [('id', lineage('Src', 'id'))], mode='4')
    flow_xml = data_flow(ORDERS + dest, path(SOURCE_OUTPUT, 'Package\\DFT\\Dst.Inputs[In]'))
    plan = ssis_plan({'p.dtsx': package(task + flow_xml, variables=variable)})
    assert all('design_time' not in f['target']['parts'] for f in all_flows(plan))
    assert any('Dst' in w for w in warnings_of(plan))
    # A comparison is not an assignment.
    reads = task.replace('@[User::T] = &quot;dbo.real&quot;', '@[User::T] == &quot;x&quot;')
    plan = ssis_plan({'p.dtsx': package(reads + flow_xml, variables=variable)})
    assert [f['target']['parts'] for f in all_flows(plan)] == [['dbo', 'design_time']] or all_flows(plan)


def test_a_required_package_parameter_has_no_value_in_the_file() -> None:
    params = (
        '<DTS:PackageParameters><DTS:PackageParameter DTS:ObjectName="Table" DTS:Required="True">'
        '<DTS:Property DTS:Name="ParameterValue">dbo.design_value</DTS:Property></DTS:PackageParameter>'
        '</DTS:PackageParameters>'
    )
    dest = destination(
        'Dst', '[dbo].[ignored]', [('id', lineage('Src', 'id'))], mode='4', variable='$Package::Table'
    )
    xml = package(
        data_flow(ORDERS + dest, path(SOURCE_OUTPUT, 'Package\\DFT\\Dst.Inputs[In]')), variables=params
    )
    plan = ssis_plan({'p.dtsx': xml})
    assert all('design_value' not in f['target']['parts'] for f in all_flows(plan))
    assert any('Dst' in w for w in warnings_of(plan))


def project_parameters(value: str, name: str = 'Db') -> str:
    return (
        '<?xml version="1.0"?><SSIS:Parameters xmlns:SSIS="www.microsoft.com/SqlServer/SSIS">'
        f'<SSIS:Parameter SSIS:Name="{name}"><SSIS:Properties><SSIS:Property SSIS:Name="Value">{value}</SSIS:Property>'
        '</SSIS:Properties></SSIS:Parameter></SSIS:Parameters>'
    )


def project_flow(parameter: str = 'Db') -> str:
    amount = lineage('Src', 'amount')
    component = (
        '<component refId="Package\\DFT\\DC" componentClassID="Microsoft.DerivedColumn" name="DC"><inputs>'
        '<input refId="Package\\DFT\\DC.Inputs[In]" name="In"><inputColumns/></input></inputs><outputs>'
        '<output refId="Package\\DFT\\DC.Outputs[DOut]" name="DOut"><outputColumns>'
        f'<outputColumn refId="{lineage("DC", "db", "DOut")}" name="db" dataType="wstr" '
        f'lineageId="{lineage("DC", "db", "DOut")}"><properties>'
        + prop('Expression', f'@[$Project::{parameter}] + "." + (DT_WSTR,10)#{{{amount}}}')
        + '</properties></outputColumn></outputColumns></output></outputs></component>'
    )
    dest = destination('Dst', '[dbo].[out]', [('db', lineage('DC', 'db', 'DOut'))])
    paths = path(SOURCE_OUTPUT, DC_IN) + path(DC_OUT, 'Package\\DFT\\Dst.Inputs[In]')
    return package(data_flow(ORDERS + component + dest, paths))


def test_project_parameters_are_the_project_params_file_not_the_manifest() -> None:
    manifest = (
        '<Project xmlns:SSIS="www.microsoft.com/SqlServer/SSIS"><SSIS:PackageMetaData SSIS:Name="Other.dtsx">'
        '<SSIS:Parameters><SSIS:Parameter SSIS:Name="Db"><SSIS:Properties><SSIS:Property SSIS:Name="Value">'
        'other_pkg</SSIS:Property></SSIS:Properties></SSIS:Parameter></SSIS:Parameters>'
        '</SSIS:PackageMetaData></Project>'
    )
    files = {'Sales.dtproj': manifest, 'P.dtsx': project_flow()}
    assert "'other_pkg'" not in (formulas(all_flows(ssis_plan(files))[0])['db'] or '')
    files['Project.params'] = project_parameters('sales_prod')
    assert "'sales_prod'" in (formulas(all_flows(ssis_plan(files))[0])['db'] or '')


def test_projects_in_two_folders_do_not_share_their_parameters_or_connections() -> None:
    files = {
        'Finance/Project.params': project_parameters('finance_prod'),
        'Finance/Load.dtsx': project_flow(),
        'Sales/Project.params': project_parameters('sales_prod'),
        'Sales/Load.dtsx': project_flow(),
        'Other/Load.dtsx': project_flow(),
    }
    plan = ssis_plan(files)
    found = {p['path']: formulas(all_flows({'pipelines': [p]})[0])['db'] or '' for p in plan['pipelines']}
    assert "'finance_prod'" in found['Finance/Load.dtsx'] and 'sales_prod' not in found['Finance/Load.dtsx']
    assert "'sales_prod'" in found['Sales/Load.dtsx'] and 'finance_prod' not in found['Sales/Load.dtsx']
    assert 'prod' not in found['Other/Load.dtsx']
    assert len({p['name'] for p in plan['pipelines']}) == 3


def test_a_required_project_parameter_has_no_value_in_the_file() -> None:
    required = project_parameters('x').replace(
        '</SSIS:Properties>', '<SSIS:Property SSIS:Name="Required">1</SSIS:Property></SSIS:Properties>'
    )
    flow = all_flows(ssis_plan({'Project.params': required, 'P.dtsx': project_flow()}))[0]
    assert "'x'" not in (formulas(flow)['db'] or '')


def test_ssis_string_escapes_are_read_or_refused() -> None:
    from konstruct._core import ssis_read  # noqa: F401  (the reader under test)

    def formula(expression: str) -> str | None:
        name = lineage('Src', 'name')
        text = expression.replace('NAME', '#{' + name + '}')
        component = (
            '<component refId="Package\\DFT\\DC" componentClassID="Microsoft.DerivedColumn" name="DC"><inputs>'
            '<input refId="Package\\DFT\\DC.Inputs[In]" name="In"><inputColumns/></input></inputs><outputs>'
            '<output refId="Package\\DFT\\DC.Outputs[DOut]" name="DOut"><outputColumns>'
            f'<outputColumn refId="{lineage("DC", "v", "DOut")}" name="v" dataType="wstr" '
            f'lineageId="{lineage("DC", "v", "DOut")}"><properties>'
            + prop('Expression', text)
            + '</properties></outputColumn></outputColumns></output></outputs></component>'
        )
        dest = destination('Dst', '[dbo].[out]', [('v', lineage('DC', 'v', 'DOut'))])
        paths = path(SOURCE_OUTPUT, DC_IN) + path(DC_OUT, 'Package\\DFT\\Dst.Inputs[In]')
        return formulas(
            all_flows(ssis_plan({'p.dtsx': package(data_flow(ORDERS + component + dest, paths))}))[0]
        )['v']

    assert formula('REPLACE(NAME, "\\r", "")') == "REPLACE(orders.name, '\r', '')"
    assert formula('REPLACE(NAME, "\\x0041", "")') == "REPLACE(orders.name, 'A', '')"
    assert formula('REPLACE(NAME, "\\\\", "/")') == "REPLACE(orders.name, '\\', '/')"
    assert formula('REPLACE(NAME, "\\q", "")') is None


def test_a_condition_that_is_null_gives_null() -> None:
    plan = ssis_plan({'p.dtsx': derived_column_package(replace=False)})
    assert plan['pipelines']
    amount = lineage('Src', 'amount')
    component = (
        '<component refId="Package\\DFT\\DC" componentClassID="Microsoft.DerivedColumn" name="DC"><inputs>'
        '<input refId="Package\\DFT\\DC.Inputs[In]" name="In"><inputColumns/></input></inputs><outputs>'
        '<output refId="Package\\DFT\\DC.Outputs[DOut]" name="DOut"><outputColumns>'
        f'<outputColumn refId="{lineage("DC", "v", "DOut")}" name="v" dataType="i4" '
        f'lineageId="{lineage("DC", "v", "DOut")}"><properties>'
        + prop('Expression', '#{' + amount + '} > 0 ? 1 : 0')
        + '</properties></outputColumn></outputColumns></output></outputs></component>'
    )
    dest = destination('Dst', '[dbo].[out]', [('v', lineage('DC', 'v', 'DOut'))])
    paths = path(SOURCE_OUTPUT, DC_IN) + path(DC_OUT, 'Package\\DFT\\Dst.Inputs[In]')
    flow = all_flows(ssis_plan({'p.dtsx': package(data_flow(ORDERS + component + dest, paths))}))[0]
    assert 'ELSE' not in (formulas(flow)['v'] or '') and 'WHEN NOT' in (formulas(flow)['v'] or '')


def test_a_lookup_string_column_concatenates() -> None:
    lookup = component(
        'LK',
        'Microsoft.Lookup',
        '<input refId="Package\\DFT\\LK.Inputs[In]" name="In"><inputColumns>'
        + input_column('LK', 'In', 'id', lineage('Src', 'id'), prop('JoinToReferenceColumn', 'id'))
        + '</inputColumns></input>',
        '<output refId="Package\\DFT\\LK.Outputs[Match]" name="Match"><outputColumns>'
        + ''.join(
            f'<outputColumn refId="{lineage("LK", c, "Match")}" name="{c}" dataType="wstr" '
            f'lineageId="{lineage("LK", c, "Match")}"><properties>{prop("CopyFromReferenceColumn", c)}</properties>'
            '</outputColumn>'
            for c in ('first', 'last')
        )
        + '</outputColumns></output>',
        prop('SqlCommand', 'select * from [dbo].[dim]'),
    ).replace('</properties>', '</properties>' + CONNECTIONS, 1)
    expression = '#{' + lineage('LK', 'first', 'Match') + '} + #{' + lineage('LK', 'last', 'Match') + '}'
    derive = (
        '<component refId="Package\\DFT\\DC" componentClassID="Microsoft.DerivedColumn" name="DC"><inputs>'
        '<input refId="Package\\DFT\\DC.Inputs[In]" name="In"><inputColumns/></input></inputs><outputs>'
        '<output refId="Package\\DFT\\DC.Outputs[DOut]" name="DOut"><outputColumns>'
        f'<outputColumn refId="{lineage("DC", "full", "DOut")}" name="full" dataType="wstr" '
        f'lineageId="{lineage("DC", "full", "DOut")}"><properties>'
        + prop('Expression', expression)
        + '</properties></outputColumn></outputColumns></output></outputs></component>'
    )
    dest = destination('Dst', '[dbo].[out]', [('full', lineage('DC', 'full', 'DOut'))])
    paths = (
        path(SOURCE_OUTPUT, 'Package\\DFT\\LK.Inputs[In]')
        + path('Package\\DFT\\LK.Outputs[Match]', DC_IN)
        + path(DC_OUT, 'Package\\DFT\\Dst.Inputs[In]')
    )
    flow = all_flows(ssis_plan({'p.dtsx': package(data_flow(ORDERS + lookup + derive + dest, paths))}))[0]
    assert '||' in (formulas(flow)['full'] or '')


def test_adf_string_interpolation_is_a_concatenation_of_its_parts() -> None:
    flow = all_flows(one_flow(['S derive(full = "{name}-{region}", just = "{id}") ~> X']))[0]
    by_name = {c['name']: c for c in flow['columns']}
    assert {r['column'] for r in by_name['full']['reads']} == {'name', 'region'}
    assert formulas(flow)['full'] == "src.name || '-' || src.region"
    assert {r['column'] for r in by_name['just']['reads']} == {'id'}


def test_adf_transformations_that_reshape_columns_pass_none_on_unchanged() -> None:
    for body in (
        'S foldDown(unroll(name), mapColumn(id, name)) ~> X',
        "S parse(parsed = name ? (a as string), format: 'json') ~> X",
    ):
        plan = one_flow([body])
        flow = all_flows(plan)[0]
        by_name = {c['name']: c for c in flow['columns']}
        assert by_name['id']['transform'] != 'direct', body
        assert {r['column'] for r in by_name['id']['reads']} == {'id'}
        assert any('not followed' in w for w in warnings_of(plan))


def test_a_repository_with_no_factory_does_not_watch_its_json(tmp_path: Path) -> None:
    (tmp_path / 'pipeline').mkdir()
    (tmp_path / 'pipeline' / 'other.json').write_text('{"properties": {"x": 1}}')
    (tmp_path / 'dataset').mkdir()
    (tmp_path / 'dataset' / 'rows.json').write_text('{"type": "x"}')
    graph = Project(tmp_path).build().graph
    watched = json.dumps([graph.meta.get('watched'), graph.meta.get('watched_files')])
    assert 'other.json' not in watched and 'rows.json' not in watched


def test_the_names_of_microsoft_inputs_are_reserved_for_plugins() -> None:
    from konstruct.plugins.registry import RESERVED

    assert {'adf', 'ssis', 'query'} <= RESERVED


def test_a_query_of_the_same_text_on_another_connection_is_another_table(tmp_path: Path) -> None:
    def package_on(db: str) -> str:
        reader = source(
            'Src', '', [('id', 'i4')], mode='2', sql='SELECT o.id FROM dbo.t o JOIN dbo.x x ON x.id = o.id'
        )
        writer = destination('Dst', f'[dbo].[out_{db}]', [('id', lineage('Src', 'id'))])
        return package(
            data_flow(reader + writer, path(SOURCE_OUTPUT, 'Package\\DFT\\Dst.Inputs[In]'))
        ).replace('Initial Catalog=sales', f'Initial Catalog={db}')

    plan = ssis_plan({'a/a.dtsx': package_on('finance'), 'b/b.dtsx': package_on('sales')})
    queries = [t for f in all_flows(plan) for t in f['reads'] if t['kind'] == 'query']
    assert len(queries) == 2 and queries[0]['parts'][1:] != queries[1]['parts'][1:]


def peak_mib(tmp_path: Path, kind: str, files: dict[str, Any]) -> tuple[float, int]:
    """Peak memory and size of a read in a process of its own, as a ratio needs a clean maximum."""
    import subprocess
    import sys

    given = tmp_path / f'{kind}.json'
    given.write_text(json.dumps(files), encoding='utf-8')
    code = (
        'import json, resource, sys\n'
        f'from konstruct._core import {kind}_read\n'
        'files = list(json.load(open(sys.argv[1])).items())\n'
        'files = [(k, v if isinstance(v, str) else json.dumps(v)) for k, v in files]\n'
        f'{kind}_read(files)\n'
        'print(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)\n'
    )
    done = subprocess.run(
        [sys.executable, '-c', code, str(given)], capture_output=True, text=True, check=True
    )
    size = sum(len(v if isinstance(v, str) else json.dumps(v)) for v in files.values())
    return int(done.stdout.split()[-1]) / 1024, size


def test_formulas_copied_across_many_columns_are_bounded_not_proportional(tmp_path: Path) -> None:
    """A long formula named by thousands of columns, down a script, costs a fixed ceiling in memory."""

    def adf(copies: int) -> dict[str, Any]:
        cols = ', '.join(f'c{i} as integer' for i in range(400))
        big = ' + '.join(f'c{i}' for i in range(400))
        lines = [f'source(output({cols})) ~> S0', f'S0 derive(a = {big}) ~> S1']
        lines += ['S1 derive(a = a + a) ~> S2', 'S2 derive(a = a + a) ~> S3']
        lines.append('S3 derive(' + ', '.join(f'b{i} = a' for i in range(copies)) + ') ~> T0')
        lines += [f'T{i} filter(c0 > {i}) ~> T{i + 1}' for i in range(50)]
        lines.append('T50 sink() ~> K')
        return data_flow_files(lines, [('S0', 'Src')], [('K', 'Out')])

    base, _ = peak_mib(tmp_path, 'adf', adf(1))
    small, small_size = peak_mib(tmp_path, 'adf', adf(2000))
    large, large_size = peak_mib(tmp_path, 'adf', adf(20000))
    assert large_size > 5 * small_size
    # Ten times the columns of one formula cost no more than the ceiling above the least read.
    assert large - base < 250, (base, small, large)
    assert large < small + 150, (base, small, large)

    def ssis(columns: int) -> dict[str, str]:
        cols = [(f'c{i}', 'i4') for i in range(400)]
        expression = ' + '.join('#{' + lineage('Src', f'c{i}') + '}' for i in range(400))
        derived = (
            '<component refId="Package\\DFT\\DC" componentClassID="Microsoft.DerivedColumn" name="DC">'
            '<inputs><input refId="Package\\DFT\\DC.Inputs[In]" name="In"/></inputs><outputs>'
            '<output refId="Package\\DFT\\DC.Outputs[O]" name="O"><outputColumns>'
            '<outputColumn refId="BIG" name="big" lineageId="BIG"><properties>'
            + prop('Expression', expression)
            + '</properties></outputColumn></outputColumns></output></outputs></component>'
        )
        dest = destination('Dst', '[dbo].[out]', [(f'd{i}', 'BIG') for i in range(columns)])
        paths = path(SOURCE_OUTPUT, 'Package\\DFT\\DC.Inputs[In]') + path(
            'Package\\DFT\\DC.Outputs[O]', 'Package\\DFT\\Dst.Inputs[In]'
        )
        flow = data_flow(source('Src', '[dbo].[orders]', cols) + derived + dest, paths)
        return {'p.dtsx': package(flow)}

    base, _ = peak_mib(tmp_path, 'ssis', ssis(1))
    small, _ = peak_mib(tmp_path, 'ssis', ssis(500))
    large, large_size = peak_mib(tmp_path, 'ssis', ssis(20000))
    assert large - base < 300, (base, small, large)
    assert large < small + 250, (base, small, large)


@pytest.mark.timing
def test_many_parameters_and_items_do_not_copy_the_parameters(tmp_path: Path) -> None:
    dataset_body = {
        'name': 'D',
        'properties': {
            'type': 'AzureSqlTable',
            'parameters': {'t': {'type': 'string'}},
            'typeProperties': {'schema': 'dbo', 'table': '@dataset().t'},
        },
    }

    def used(count: int) -> dict[str, Any]:
        parameters = {f'p{i}': {'type': 'string', 'defaultValue': 'x' * 100} for i in range(count)}
        activities = [
            {
                'name': f'C{i}',
                'type': 'Copy',
                'typeProperties': {'source': {}, 'sink': {}},
                'inputs': [{'referenceName': 'D', 'parameters': {'t': f'@pipeline().parameters.p{i}'}}],
                'outputs': [
                    {
                        'referenceName': 'D',
                        'parameters': {'t': f'@pipeline().parameters.p{(i + 1) % count}'},
                    }
                ],
            }
            for i in range(count)
        ]
        pipeline = {'name': 'P', 'properties': {'parameters': parameters, 'activities': activities}}
        return {'dataset/D.json': dataset_body, 'pipeline/P.json': pipeline}

    def looped(parameters: int, items: int) -> dict[str, Any]:
        body = {
            'name': 'P',
            'properties': {
                'parameters': {
                    f'p{i}': {'type': 'string', 'defaultValue': 'x' * 100} for i in range(parameters)
                },
                'activities': [
                    {
                        'name': 'E',
                        'type': 'ForEach',
                        'typeProperties': {
                            'items': [f't{i}' for i in range(items)],
                            'activities': [
                                {
                                    'name': 'C',
                                    'type': 'Copy',
                                    'typeProperties': {'source': {}, 'sink': {}},
                                    'inputs': [{'referenceName': 'D', 'parameters': {'t': '@item()'}}],
                                    'outputs': [
                                        {
                                            'referenceName': 'D',
                                            'parameters': {'t': "@concat('stg_', item())"},
                                        }
                                    ],
                                }
                            ],
                        },
                    }
                ],
            },
        }
        return {'dataset/D.json': dataset_body, 'pipeline/P.json': body}

    small = best_of(lambda: adf_plan(used(1000)), 5) / sum(len(json.dumps(v)) for v in used(1000).values())
    large = best_of(lambda: adf_plan(used(8000)), 5) / sum(len(json.dumps(v)) for v in used(8000).values())
    # The time for each byte of input stays level; a copy of every parameter at each use makes it grow
    # with the count (it grew nineteen times over this range).
    assert large / small < 4, (small, large)

    base, _ = peak_mib(tmp_path, 'adf', looped(1, 1))
    peak, size = peak_mib(tmp_path, 'adf', looped(4000, 4000))
    assert size > 500_000
    assert peak - base < 80, (base, peak, size)

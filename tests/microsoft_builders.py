"""Builders of Data Factory resources and SSIS packages for the tests of what Konstruct reads from
them, in the shapes the tools save."""

from __future__ import annotations

import functools
import json
import re
from typing import Any

from konstruct._core import adf_read, ssis_read

TOKEN = re.compile('\x01(\\d+)\x02')


def adf_plan(files: dict[str, Any]) -> dict[str, Any]:
    texts = [(path, body if isinstance(body, str) else json.dumps(body)) for path, body in files.items()]
    plan: dict[str, Any] = json.loads(adf_read(texts))
    return plan


def ssis_plan(files: dict[str, str]) -> dict[str, Any]:
    plan: dict[str, Any] = json.loads(ssis_read(list(files.items())))
    return plan


def tasks_of(plan: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {t['name']: t for p in plan['pipelines'] for t in p['tasks']}


def _name(names: list[str], match: re.Match[str]) -> str:
    return names[int(match[1])]


def formulas(flow: dict[str, Any]) -> dict[str, str | None]:
    """Each column of a flow with its formula as SQL over `table.column`, or None when unknown."""
    out: dict[str, str | None] = {}
    for column in flow['columns']:
        names = [f'{flow["reads"][r["table"]]["parts"][-1]}.{r["column"]}' for r in column['reads']]
        expression = column.get('expression')
        if expression is None:
            out[column['name']] = names[0] if len(names) == 1 and column['transform'] == 'direct' else None
        else:
            out[column['name']] = TOKEN.sub(functools.partial(_name, names), expression)
    return out


def all_flows(plan: dict[str, Any]) -> list[dict[str, Any]]:
    return [f for p in plan['pipelines'] for t in p['tasks'] for f in t['flows']]


def warnings_of(plan: dict[str, Any]) -> list[str]:
    out = list(plan.get('warnings', []))
    for p in plan['pipelines']:
        out += p['warnings']
        for t in p['tasks']:
            out += t['warnings']
    return out


# Azure Data Factory


def dataset(
    name: str, table: str, schema: str = 'dbo', params: Any = None, cols: Any = None
) -> dict[str, Any]:
    props: dict[str, Any] = {
        'type': 'AzureSqlTable',
        'linkedServiceName': {'referenceName': 'Sql', 'type': 'LinkedServiceReference'},
        'typeProperties': {'schema': schema, 'table': table},
    }
    if params:
        props['parameters'] = params
    if cols:
        props['schema'] = [{'name': c} for c in cols]
    return {'name': name, 'properties': props}


LINKED = {
    'name': 'Sql',
    'properties': {
        'type': 'AzureSqlDatabase',
        'typeProperties': {'connectionString': 'Server=x;Initial Catalog=wh;'},
    },
}


def data_flow_files(
    lines: list[str], sources: list[tuple[str, str]], sinks: list[tuple[str, str]]
) -> dict[str, Any]:
    files: dict[str, Any] = {
        'linkedService/Sql.json': LINKED,
        'dataflow/F.json': {
            'name': 'F',
            'properties': {
                'type': 'MappingDataFlow',
                'typeProperties': {
                    'sources': [
                        {'name': s, 'dataset': {'referenceName': d, 'type': 'DatasetReference'}}
                        for s, d in sources
                    ],
                    'sinks': [
                        {'name': s, 'dataset': {'referenceName': d, 'type': 'DatasetReference'}}
                        for s, d in sinks
                    ],
                    'scriptLines': lines,
                },
            },
        },
        'pipeline/P.json': {
            'name': 'P',
            'properties': {
                'activities': [
                    {
                        'name': 'Run',
                        'type': 'ExecuteDataFlow',
                        'typeProperties': {'dataflow': {'referenceName': 'F', 'type': 'DataFlowReference'}},
                    }
                ]
            },
        },
    }
    for _, name in sources + sinks:
        files[f'dataset/{name}.json'] = dataset(name, name.lower())
    return files


SOURCE = [
    'source(output(id as integer, price as decimal(10,2), qty as integer, region as string, dt as date,'
    ' name as string),',
    ' allowSchemaDrift: false) ~> S',
]
DRIFT = ['source(allowSchemaDrift: true) ~> S']


def one_flow(body: list[str], source: list[str] = SOURCE) -> dict[str, Any]:
    """The plan of a data flow with one source, `body`, and a sink."""
    lines = [*source, *body, 'X sink(allowSchemaDrift: false) ~> K']
    return adf_plan(data_flow_files(lines, [('S', 'Src')], [('K', 'Out')]))


def copy_activity(
    name: str, source: str, sink: str, properties: Any = None, in_params: Any = None, out_params: Any = None
) -> dict[str, Any]:
    def reference(dataset_name: str, params: Any) -> dict[str, Any]:
        return {
            'referenceName': dataset_name,
            'type': 'DatasetReference',
            **({'parameters': params} if params else {}),
        }

    return {
        'name': name,
        'type': 'Copy',
        'typeProperties': properties or {'source': {}, 'sink': {}},
        'inputs': [reference(source, in_params)],
        'outputs': [reference(sink, out_params)],
    }


# SSIS

NS = (
    'xmlns:DTS="www.microsoft.com/SqlServer/Dts" '
    'xmlns:SQLTask="www.microsoft.com/sqlserver/dts/tasks/sqltask"'
)
CONNECTION = (
    '<DTS:ConnectionManagers><DTS:ConnectionManager DTS:refId="Package.ConnectionManagers[DB]" '
    'DTS:CreationName="OLEDB" DTS:DTSID="{C1}" DTS:ObjectName="DB">{expr}<DTS:ObjectData>'
    '<DTS:ConnectionManager DTS:ConnectionString="Data Source=s;Initial Catalog=sales;'
    'Provider=SQLNCLI11.1;" /></DTS:ObjectData></DTS:ConnectionManager></DTS:ConnectionManagers>'
)


def package(executables: str, conn_expr: str = '', variables: str = '', constraints: str = '') -> str:
    return (
        f'<?xml version="1.0"?><DTS:Executable {NS} DTS:refId="Package" DTS:CreationName="Microsoft.Package" '
        f'DTS:ExecutableType="Microsoft.Package" DTS:ObjectName="P">'
        + CONNECTION.replace('{expr}', conn_expr)
        + variables
        + f'<DTS:Executables>{executables}</DTS:Executables>{constraints}</DTS:Executable>'
    )


def data_flow(components: str, paths: str, name: str = 'DFT', expr: str = '', parent: str = 'Package') -> str:
    return (
        f'<DTS:Executable DTS:refId="{parent}\\{name}" DTS:CreationName="Microsoft.Pipeline" '
        f'DTS:ExecutableType="Microsoft.Pipeline" DTS:ObjectName="{name}">{expr}<DTS:ObjectData>'
        f'<pipeline version="1"><components>{components}</components><paths>{paths}</paths></pipeline>'
        '</DTS:ObjectData></DTS:Executable>'
    )


def prop(name: str, value: str) -> str:
    return f'<property name="{name}">{value}</property>'


CONNECTIONS = (
    '<connections><connection refId="x" connectionManagerID="Package.ConnectionManagers[DB]" '
    'connectionManagerRefId="Package.ConnectionManagers[DB]" name="OleDbConnection" /></connections>'
)


def source(name: str, table: str, cols: list[tuple[str, str]], mode: str = '0', sql: str = '') -> str:
    ref = f'Package\\DFT\\{name}.Outputs[Out]'
    out = ''.join(
        f'<outputColumn refId="{ref}.Columns[{c}]" name="{c}" dataType="{t}" lineageId="{ref}.Columns[{c}]" '
        f'externalMetadataColumnId="{ref}.ExternalColumns[{c}]"/>'
        for c, t in cols
    )
    ext = ''.join(
        f'<externalMetadataColumn refId="{ref}.ExternalColumns[{c}]" name="{c}" dataType="{t}"/>'
        for c, t in cols
    )
    return (
        f'<component refId="Package\\DFT\\{name}" componentClassID="Microsoft.OLEDBSource" name="{name}">'
        '<properties>'
        + prop('AccessMode', mode)
        + prop('OpenRowset', table)
        + prop('SqlCommand', sql)
        + '</properties>'
        + CONNECTIONS
        + f'<outputs><output refId="{ref}" name="Out"><outputColumns>{out}</outputColumns>'
        f'<externalMetadataColumns>{ext}</externalMetadataColumns></output></outputs></component>'
    )


def lineage(component: str, column: str, output: str = 'Out') -> str:
    return f'Package\\DFT\\{component}.Outputs[{output}].Columns[{column}]'


def input_column(
    component: str, inp: str, column: str, lineage_id: str, props: str = '', extra: str = ''
) -> str:
    return (
        f'<inputColumn refId="Package\\DFT\\{component}.Inputs[{inp}].Columns[{column}]" cachedName="{column}" '
        f'cachedDataType="i4" lineageId="{lineage_id}" {extra}><properties>{props}</properties></inputColumn>'
    )


def destination(
    name: str,
    table: str,
    cols: list[tuple[str, str]],
    inp: str = 'In',
    class_id: str = 'Microsoft.OLEDBDestination',
    mode: str | None = None,
    variable: str = 'User::T',
) -> str:
    ref = f'Package\\DFT\\{name}.Inputs[{inp}]'
    columns = ''.join(
        f'<inputColumn refId="{ref}.Columns[{d}]" cachedName="{d}" lineageId="{lineage_id}" '
        f'externalMetadataColumnId="{ref}.ExternalColumns[{d}]"/>'
        for d, lineage_id in cols
    )
    ext = ''.join(f'<externalMetadataColumn refId="{ref}.ExternalColumns[{d}]" name="{d}"/>' for d, _ in cols)
    props = (
        prop('OpenRowset', table)
        + (prop('AccessMode', mode) if mode else '')
        + prop('OpenRowsetVariable', variable)
    )
    return (
        f'<component refId="Package\\DFT\\{name}" componentClassID="{class_id}" name="{name}">'
        f'<properties>{props}</properties>{CONNECTIONS}'
        f'<inputs><input refId="{ref}" name="{inp}"><inputColumns>{columns}</inputColumns>'
        f'<externalMetadataColumns>{ext}</externalMetadataColumns></input></inputs></component>'
    )


def path(start: str, end: str) -> str:
    return f'<path refId="p{start}{end}" startId="{start}" endId="{end}"/>'


SOURCE_COLUMNS = [('id', 'i4'), ('amount', 'i4'), ('name', 'wstr'), ('d', 'dbTimeStamp')]
ORDERS = source('Src', '[dbo].[orders]', SOURCE_COLUMNS)
SOURCE_OUTPUT = 'Package\\DFT\\Src.Outputs[Out]'

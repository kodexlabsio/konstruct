"""Measure how fast Konstruct reads Alteryx workflows and Informatica PowerCenter mappings.

It generates a repository of workflows (the two fixtures of tests/fixtures/alteryx_workflows,
each copied with its own table and file names, and the macro they use) and of mappings (a source
qualifier with a SQL override, an expression, a filter, a router, an aggregator, a lookup and a
target, in exports of fifty mappings and their workflows), then reports the median over several
runs of:

* the Rust core's read of every workflow, and of every export, to SQL (no build);
* the whole build of the repository, which also analyses that SQL for columns, lineage and
  formulas.

Usage:
    uv run .kodex/scripts/flow_benchmark.py            # 500 workflows, 500 mappings
    uv run .kodex/scripts/flow_benchmark.py 100 100
"""

from __future__ import annotations

import argparse
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from konstruct import Project  # noqa: E402
from konstruct._core import alteryx_read, informatica_read  # noqa: E402
from konstruct.inputs.alteryx import decode  # noqa: E402

FIXTURES = ROOT / 'tests' / 'fixtures' / 'alteryx_workflows'
REPEAT = 5
PER_EXPORT = 50


def median_of(function: Callable[[], Any], repeat: int = REPEAT) -> float:
    times = []
    for _ in range(repeat):
        started = time.perf_counter()
        function()
        times.append(time.perf_counter() - started)
    return statistics.median(times)


def write_workflows(root: Path, count: int) -> list[Path]:
    (root / 'macros').mkdir(parents=True)
    shutil.copy(FIXTURES / 'macros' / 'mask_email.yxmc', root / 'macros' / 'mask_email.yxmc')
    templates = [
        (FIXTURES / name).read_text(encoding='utf-8')
        for name in ('revenue_by_region.yxmd', 'customer_master.yxmd')
    ]
    renames = [
        ('dbo.orders', 'analytics.revenue_by_region', 'exports\\churn_scores.csv'),
        ('crm.public.contacts', 'analytics.core.customer_master', 'analytics.core.customer_duplicates'),
    ]
    paths = []
    for i in range(count):
        which = i % 2
        text = templates[which]
        for old in renames[which]:
            text = text.replace(
                old, f'{old}_{i}' if not old.endswith('.csv') else old.replace('.csv', f'_{i}.csv')
            )
        path = root / f'wf_{i:04d}.yxmd'
        path.write_text(text, encoding='utf-8')
        paths.append(path)
    return paths


def mapping(i: int) -> str:
    """One mapping: orders_i joined to customers by a lookup, filtered, routed and aggregated."""
    n = f'{i:04d}'
    ports = ''.join(
        f'<TRANSFORMFIELD DATATYPE="decimal" NAME="{c}" PORTTYPE="INPUT/OUTPUT"/>'
        for c in ('ID', 'CUST', 'STATUS', 'AMT', 'TAX')
    )

    def inst(name: str, ttype: str) -> str:
        return f'<INSTANCE NAME="{name}" TRANSFORMATION_NAME="{name}" TRANSFORMATION_TYPE="{ttype}" TYPE="TRANSFORMATION"/>'

    def conn(a: str, af: str, b: str, bf: str) -> str:
        return f'<CONNECTOR FROMFIELD="{af}" FROMINSTANCE="{a}" TOFIELD="{bf}" TOINSTANCE="{b}"/>'

    return f"""
<SOURCE NAME="ORDERS_{n}" DATABASETYPE="Oracle" OWNERNAME="SALES">{''.join(f'<SOURCEFIELD NAME="{c}" DATATYPE="number"/>' for c in ('ID', 'CUST', 'STATUS', 'AMT', 'TAX'))}</SOURCE>
<TARGET NAME="FCT_{n}" DATABASETYPE="Oracle"><TARGETFIELD NAME="REGION" DATATYPE="varchar2"/><TARGETFIELD NAME="TOTAL" DATATYPE="number"/><TARGETFIELD NAME="N" DATATYPE="number"/></TARGET>
<MAPPING NAME="m_{n}">
<TRANSFORMATION NAME="SQ" TYPE="Source Qualifier">{ports}<TABLEATTRIBUTE NAME="Sql Query" VALUE="SELECT id, cust, status, amt, tax FROM sales.orders_{n} WHERE status &lt;&gt; 'X'"/></TRANSFORMATION>
<TRANSFORMATION NAME="EXP" TYPE="Expression"><TRANSFORMFIELD NAME="AMT" PORTTYPE="INPUT"/><TRANSFORMFIELD NAME="TAX" PORTTYPE="INPUT"/><TRANSFORMFIELD NAME="NET" PORTTYPE="OUTPUT" EXPRESSION="IIF(ISNULL(TAX), AMT, AMT + TAX)"/><TRANSFORMFIELD NAME="CUST" PORTTYPE="INPUT/OUTPUT"/><TRANSFORMFIELD NAME="STATUS" PORTTYPE="INPUT/OUTPUT"/></TRANSFORMATION>
<TRANSFORMATION NAME="LKP" TYPE="Lookup Procedure"><TRANSFORMFIELD NAME="IN_CUST" PORTTYPE="INPUT"/><TRANSFORMFIELD NAME="CUST" PORTTYPE="LOOKUP"/><TRANSFORMFIELD NAME="REGION" PORTTYPE="LOOKUP/OUTPUT"/><TABLEATTRIBUTE NAME="Lookup Sql Override" VALUE="SELECT cust, region FROM sales.customers_{n}"/><TABLEATTRIBUTE NAME="Lookup condition" VALUE="CUST = IN_CUST"/></TRANSFORMATION>
<TRANSFORMATION NAME="FIL" TYPE="Filter"><TRANSFORMFIELD NAME="NET" PORTTYPE="INPUT/OUTPUT"/><TRANSFORMFIELD NAME="STATUS" PORTTYPE="INPUT/OUTPUT"/><TRANSFORMFIELD NAME="REGION" PORTTYPE="INPUT/OUTPUT"/><TABLEATTRIBUTE NAME="Filter Condition" VALUE="STATUS != 'C'"/></TRANSFORMATION>
<TRANSFORMATION NAME="AGG" TYPE="Aggregator"><TRANSFORMFIELD NAME="REGION" PORTTYPE="INPUT/OUTPUT" EXPRESSION="REGION" EXPRESSIONTYPE="GROUPBY"/><TRANSFORMFIELD NAME="NET" PORTTYPE="INPUT"/><TRANSFORMFIELD NAME="TOTAL" PORTTYPE="OUTPUT" EXPRESSION="SUM(NET)"/><TRANSFORMFIELD NAME="N" PORTTYPE="OUTPUT" EXPRESSION="COUNT(*)"/></TRANSFORMATION>
<INSTANCE NAME="ORDERS_{n}" TRANSFORMATION_NAME="ORDERS_{n}" TRANSFORMATION_TYPE="Source Definition" TYPE="SOURCE"/>
<INSTANCE NAME="SQ" TRANSFORMATION_NAME="SQ" TRANSFORMATION_TYPE="Source Qualifier" TYPE="TRANSFORMATION"><ASSOCIATED_SOURCE_INSTANCE NAME="ORDERS_{n}"/></INSTANCE>
{inst('EXP', 'Expression')}{inst('LKP', 'Lookup Procedure')}{inst('FIL', 'Filter')}{inst('AGG', 'Aggregator')}
<INSTANCE NAME="FCT_{n}" TRANSFORMATION_NAME="FCT_{n}" TRANSFORMATION_TYPE="Target Definition" TYPE="TARGET"/>
{conn(f'ORDERS_{n}', 'ID', 'SQ', 'ID')}{conn('SQ', 'AMT', 'EXP', 'AMT')}{conn('SQ', 'TAX', 'EXP', 'TAX')}{conn('SQ', 'CUST', 'EXP', 'CUST')}{conn('SQ', 'STATUS', 'EXP', 'STATUS')}
{conn('EXP', 'CUST', 'LKP', 'IN_CUST')}{conn('EXP', 'NET', 'FIL', 'NET')}{conn('EXP', 'STATUS', 'FIL', 'STATUS')}{conn('LKP', 'REGION', 'FIL', 'REGION')}
{conn('FIL', 'REGION', 'AGG', 'REGION')}{conn('FIL', 'NET', 'AGG', 'NET')}
{conn('AGG', 'REGION', f'FCT_{n}', 'REGION')}{conn('AGG', 'TOTAL', f'FCT_{n}', 'TOTAL')}{conn('AGG', 'N', f'FCT_{n}', 'N')}
</MAPPING>
<SESSION NAME="s_m_{n}" MAPPINGNAME="m_{n}"/>"""


def write_exports(root: Path, count: int) -> list[Path]:
    paths = []
    for start in range(0, count, PER_EXPORT):
        ids = range(start, min(start + PER_EXPORT, count))
        body = ''.join(mapping(i) for i in ids)
        tasks = ''.join(
            f'<TASKINSTANCE NAME="s_m_{i:04d}" TASKNAME="s_m_{i:04d}" TASKTYPE="Session"/>' for i in ids
        )
        links = ''.join(
            f'<WORKFLOWLINK FROMTASK="s_m_{a:04d}" TOTASK="s_m_{a + 1:04d}" CONDITION=""/>'
            for a in list(ids)[:-1]
        )
        text = (
            '<?xml version="1.0" encoding="UTF-8"?><POWERMART><REPOSITORY NAME="R">'
            f'<FOLDER NAME="F{start // PER_EXPORT}">{body}<WORKFLOW NAME="wf_{start // PER_EXPORT}">{tasks}{links}</WORKFLOW></FOLDER>'
            '</REPOSITORY></POWERMART>'
        )
        path = root / f'export_{start // PER_EXPORT:03d}.xml'
        path.write_text(text, encoding='utf-8')
        paths.append(path)
    return paths


def build_time(root: Path) -> tuple[float, Any]:
    subprocess.run(['git', 'init', '-q'], cwd=root, check=True)
    times = []
    result = None
    for _ in range(3):
        shutil.rmtree(root / 'konstruct-out', ignore_errors=True)
        started = time.perf_counter()
        result = Project(root).build(warehouses=False, run_dbt=False)
        times.append(time.perf_counter() - started)
    return statistics.median(times), result.graph


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument('workflows', type=int, nargs='?', default=500)
    parser.add_argument('mappings', type=int, nargs='?', default=500)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        flow_root, export_root = Path(tmp) / 'alteryx', Path(tmp) / 'informatica'
        flow_root.mkdir()
        export_root.mkdir()
        flows = write_workflows(flow_root, args.workflows)
        exports = write_exports(export_root, args.mappings)
        macros = {'mask_email.yxmc': decode((flow_root / 'macros' / 'mask_email.yxmc').read_bytes())}
        flow_texts = [(p.name, decode(p.read_bytes())) for p in flows]
        export_texts = [(p.name, decode(p.read_bytes())) for p in exports]
        flow_mb = sum(len(t) for _, t in flow_texts) / 1e6
        export_mb = sum(len(t) for _, t in export_texts) / 1e6
        read_flows = median_of(lambda: [alteryx_read(n, t, macros) for n, t in flow_texts])
        read_exports = median_of(lambda: [informatica_read(n, t) for n, t in export_texts])
        flow_build, flow_graph = build_time(flow_root)
        export_build, export_graph = build_time(export_root)
        print(f'Alteryx: {args.workflows} workflows, {flow_mb:.1f} MB of XML')
        print(f'  Rust read alone  {read_flows:.3f} s  {args.workflows / read_flows:,.0f} workflows/s')
        print(f'  whole build      {flow_build:.2f} s  {args.workflows / flow_build:,.1f} workflows/s')
        print(
            f'  {len(flow_graph.nodes)} nodes, {len(flow_graph.edges)} edges, {len(flow_graph.warnings)} warnings'
        )
        print(f'Informatica: {args.mappings} mappings in {len(exports)} exports, {export_mb:.1f} MB of XML')
        print(f'  Rust read alone  {read_exports:.3f} s  {args.mappings / read_exports:,.0f} mappings/s')
        print(f'  whole build      {export_build:.2f} s  {args.mappings / export_build:,.1f} mappings/s')
        print(
            f'  {len(export_graph.nodes)} nodes, {len(export_graph.edges)} edges, {len(export_graph.warnings)} warnings'
        )


if __name__ == '__main__':
    main()

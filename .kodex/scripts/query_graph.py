"""A large generated graph for measuring and comparing the questions asked of a graph.

``make_graph`` builds the graph directly, without reading any SQL, so a graph of 50,000 columns
takes a second or two. It has every kind the questions tell apart: sources, models, columns that
derive from the columns of two earlier models, the columns that join or filter a relation
(``role = "reference"``), tests, exposures, DAGs and tasks, business terms bound to columns, and
entities on relations. Used by ``query_benchmark.py`` and ``query_differential.py``.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType

from konstruct.core.graph import Graph, Node


def make_graph(models: int = 2500, columns: int = 20) -> Graph:
    graph = Graph()
    relations: list[Node] = []
    for index in range(models):
        name = f'm{index:04}'
        raw = index < 10
        relation = graph.add_node(
            Node(
                id=f'source.big.{name}' if raw else f'model.big.{name}',
                kind='source' if raw else 'model',
                name=name,
                relation=f'wh.analytics.{name}',
                path=f'models/{name}.sql',
                description=f'The {name} relation of orders and customers' if index % 7 == 0 else None,
                origins=['dbt'],
                attrs={'entities': ['order', 'customer'] if index % 50 == 0 else []},
            )
        )
        relations.append(relation)
        cols = [
            graph.add_column(
                relation,
                f'c{j:02}',
                data_type='varchar' if j % 2 else 'integer',
                description=f'Amount {j} of {name}' if j % 5 == 0 else None,
                origin='dbt',
            )
            for j in range(columns)
        ]
        if raw:
            continue
        left, right = relations[index // 2], relations[index // 3]
        for parent in (left, right):
            graph.add_edge(parent.id, relation.id, 'feeds')
        for j, column in enumerate(cols):
            via = left if j % 3 == 0 else right
            graph.add_edge(
                column.id,
                f'{via.id}#c{j:02}',
                'derived_from',
                transform='direct' if j % 3 == 0 else 'transformed',
            )
        # The columns that join and filter, as `a.c00 = b.c00 where b.c01 > 0` do.
        graph.add_edge(f'{left.id}#c00', relation.id, 'feeds', role='reference')
        graph.add_edge(f'{right.id}#c01', relation.id, 'feeds', role='reference')
        if index % 10 == 0:
            test = graph.add_node(
                Node(id=f'test.big.unique_{name}_c00', kind='test', name=f'unique_{name}_c00', path='x.yml')
            )
            graph.add_edge(test.id, cols[0].id, 'tests')
        if index % 100 == 0:
            exposure = graph.add_node(Node(id=f'exposure.big.d{index}', kind='exposure', name=f'd{index}'))
            graph.add_edge(relation.id, exposure.id, 'feeds')
        if index % 50 == 0:
            dag = graph.add_node(Node(id=f'dag.big.g{index // 50}', kind='dag', name=f'g{index // 50}'))
            task = graph.add_node(
                Node(
                    id=f'task.big.g{index // 50}.run_{name}',
                    kind='task',
                    name=f'run_{name}',
                    attrs={'command': f'dbt run --select {name}'},
                )
            )
            graph.add_edge(dag.id, task.id, 'runs')
            graph.add_edge(task.id, relation.id, 'runs')
        if index % 40 == 0:
            term = graph.add_node(
                Node(
                    id=f'term.revenue_{index}',
                    kind='term',
                    name=f'Revenue {index}',
                    description='Money earned from orders',
                    attrs={
                        'status': ('draft', 'agreed', 'approved', 'retired')[index // 40 % 4],
                        'synonyms': [f'sales {index}', 'turnover'],
                        'filters': ['status = 1'],
                    },
                )
            )
            graph.add_edge(term.id, cols[3].id, 'defines')
    return graph


def jaffle_graph(root: Path) -> Graph:
    """The jaffle_shop example, built the way the golden tests build it, in ``root``. Needs dbt."""
    import duckdb

    from konstruct.engine.build import build
    from konstruct.engine.config import load_config
    from tests.conftest import copy_example, dbt_executable, run_dbt

    dbt = dbt_executable()
    if dbt is None:
        raise SystemExit('dbt is not installed')
    project = copy_example(root)
    run_dbt(project, 'build')
    connection = duckdb.connect(str(project / 'jaffle_shop.duckdb'))
    try:
        connection.execute((project / 'dags' / 'sql' / 'customer_ltv.sql').read_text())
    finally:
        connection.close()
    shutil.rmtree(project / 'target')
    os.environ['PATH'] = f'{Path(dbt).parent}{os.pathsep}{os.environ.get("PATH", "")}'
    os.environ['DBT_SEND_ANONYMOUS_USAGE_STATS'] = 'false'
    here = Path.cwd()
    os.chdir(project)
    try:
        build(load_config(project, trusted=True))
    finally:
        os.chdir(here)
    return Graph.read(project / 'konstruct-out' / 'graph.json')


def load_reference(ref: str) -> ModuleType:
    """``konstruct/analysis/query.py`` at the git revision ``ref``, as a module of its own, to
    answer the questions the current one answers. It keeps its words of a graph under a name of
    its own, as a graph keeps each index under one name, made by one class."""
    source = subprocess.run(
        ['git', 'show', f'{ref}:konstruct/analysis/query.py'],
        cwd=Path(__file__).resolve().parents[2],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    source = source.replace("indexed('search',", "indexed('search_reference',")
    spec = importlib.util.spec_from_loader('konstruct_query_reference', loader=None)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    exec(compile(source, f'<{ref}:query.py>', 'exec'), module.__dict__)
    return module

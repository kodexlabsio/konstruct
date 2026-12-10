"""A plan read from Data Factory or SSIS files, applied to the graph.

Each pipeline is a ``dag`` and each activity or executable a ``task`` it ``runs``, ordered by
``precedes`` edges. A task feeds the tables it writes, and each column of those has the columns it
reads as ``derived_from`` edges and its formula as ``expression``, so ``trace``, ``impact``,
``explain`` and ``identity`` follow it as they follow SQL. The rows of a SQL command that no table
holds are a table of their own (one for each command), whose columns SQL analysis gives lineage.
"""

from __future__ import annotations

import hashlib
import re
from typing import TYPE_CHECKING, Any

from konstruct.core.graph import Node, relation_key

if TYPE_CHECKING:
    from konstruct.engine.build import Builder

OPEN, CLOSE = '\x01', '\x02'
_TOKEN = re.compile(f'{OPEN}(\\d+){CLOSE}')
_PLAIN = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')
SYSTEM_NAMES = {
    'adf': 'azure data factory',
    'synapse': 'azure synapse',
    'fabric': 'microsoft fabric',
    'ssis': 'ssis',
}


def _quoted(part: str) -> str:
    return part if _PLAIN.fullmatch(part) else '"' + part.replace('"', '""') + '"'


def _substitute(expression: str, qualified: list[str]) -> str | None:
    """The formula with each token its column's name, or none when the text is not a formula over
    the columns read: a token that names no column, or a token character that is not one."""
    if OPEN in _TOKEN.sub('', expression) or CLOSE in _TOKEN.sub('', expression):
        return None
    if any(int(m[1]) >= len(qualified) for m in _TOKEN.finditer(expression)):
        return None
    return _TOKEN.sub(lambda m: qualified[int(m[1])], expression)


class PlanApplier:
    def __init__(self, builder: Builder, plan: dict[str, Any]) -> None:
        self.b = builder
        self.plan = plan
        self.tasks: dict[str, Node] = {}
        self.triggered: dict[str, list[str]] = {}
        self.systems: dict[str, str] = {}

    def apply(self) -> tuple[int, int]:
        """Add every pipeline of the plan; the numbers of pipelines and tasks."""
        b = self.b
        self.systems = {p['path']: p['system'] for p in self.plan.get('pipelines', [])}
        for problem in self.plan.get('warnings', []):
            b.graph.warn(f'{self.origin_of(problem)}: {problem}')
        pipelines = self.plan.get('pipelines', [])
        dags: dict[tuple[str, str], Node] = {}
        count = 0
        for pipeline in pipelines:
            dags[(pipeline['system'], pipeline['name'])] = self.add_pipeline(pipeline)
        for pipeline in pipelines:
            self.add_flows(pipeline, dags)
            count += len(pipeline['tasks'])
        for trigger in self.plan.get('triggers', []):
            self.add_trigger(trigger, dags)
        return len(pipelines), count

    def origin_of(self, problem: str) -> str:
        """The system whose file a problem is about: the path leads the text."""
        path = problem.split(': ', 1)[0]
        if path in self.systems:
            return self.systems[path]
        return 'ssis' if path.lower().endswith(('.dtsx', '.conmgr', '.dtproj')) else 'adf'

    def task_id(self, pipeline: dict[str, Any], name: str) -> str:
        return f'task.{pipeline["system"]}.{pipeline["name"]}.{name}'

    def add_pipeline(self, pipeline: dict[str, Any]) -> Node:
        b, system = self.b, pipeline['system']
        dag = b.graph.add_node(
            Node(
                id=f'dag.{system}.{pipeline["name"]}',
                kind='dag',
                name=pipeline['name'],
                description=pipeline.get('description'),
                path=pipeline['path'],
                origins=[system],
                attrs={
                    k: v
                    for k, v in {
                        'orchestrator': SYSTEM_NAMES[system],
                        'folder': pipeline.get('folder'),
                    }.items()
                    if v
                },
            )
        )
        for warning in pipeline['warnings']:
            b.graph.warn(f'{system}: {pipeline["path"]}: pipeline {pipeline["name"]}: {warning}')
        for task in pipeline['tasks']:
            node = b.graph.add_node(
                Node(
                    id=self.task_id(pipeline, task['name']),
                    kind='task',
                    name=task['name'],
                    description=task.get('description'),
                    path=pipeline['path'],
                    origins=[system],
                    attrs={
                        k: v
                        for k, v in {
                            'dag': pipeline['name'],
                            'operator': task['operator'],
                            'orchestrator': SYSTEM_NAMES[system],
                            'procedure': task.get('procedure'),
                            'notebook': task.get('notebook'),
                        }.items()
                        if v
                    },
                )
            )
            self.tasks[node.id] = node
            b.graph.add_edge(dag.id, node.id, 'runs', origin=system)
            if task.get('parent'):
                b.graph.add_edge(self.task_id(pipeline, task['parent']), node.id, 'runs', origin=system)
            for warning in task['warnings']:
                b.graph.warn(f'{system}: {pipeline["path"]}: {pipeline["name"]}.{task["name"]}: {warning}')
        for task in pipeline['tasks']:
            for dependency in task['depends_on']:
                upstream = self.task_id(pipeline, dependency['task'])
                if upstream not in self.tasks:
                    continue
                on = [c for c in dependency['on'] if c not in ('Succeeded', 'Success')]
                extra = {'on': on} if on else {}
                b.graph.add_edge(
                    upstream, self.task_id(pipeline, task['name']), 'precedes', origin=system, **extra
                )
        return dag

    def add_flows(self, pipeline: dict[str, Any], dags: dict[tuple[str, str], Node]) -> None:
        b, system = self.b, pipeline['system']
        for task in pipeline['tasks']:
            node = self.tasks[self.task_id(pipeline, task['name'])]
            label = f'{system} {pipeline["name"]}.{task["name"]}'
            if task.get('calls'):
                called = dags.get((system, task['calls'])) or next(
                    (d for (_, name), d in dags.items() if name == task['calls']), None
                )
                if called is not None:
                    b.graph.add_edge(node.id, called.id, 'runs', origin=system)
                else:
                    b.graph.warn(f'{system}: {label}: starts {task["calls"]}, which is not in the repository')
            for item in task['sql']:
                for statement in b.analyse_cached(item['text'], kind='task', dialect=item.get('dialect')):
                    b.task_statement(statement, node, label, origin=system)
            for table in task['reads']:
                b.graph.add_edge(
                    self.table_node(table, system, node, label).id, node.id, 'feeds', origin=system
                )
            for table in task['writes']:
                b.graph.add_edge(
                    node.id, self.table_node(table, system, node, label).id, 'feeds', origin=system
                )
            for flow in task['flows']:
                self.add_flow(flow, system, node, label)

    def table_node(self, table: dict[str, Any], system: str, task: Node, label: str) -> Node:
        b = self.b
        if table['kind'] == 'file':
            return b.outside_table(system, tuple(table['parts']))
        if table['kind'] == 'query':
            return self.query_node(table, system, task, label)
        return b.relation(relation_key(*table['parts']), system, drop_leading=True)

    def query_node(self, table: dict[str, Any], system: str, task: Node, label: str) -> Node:
        """The rows of a SQL command: a table of their own, read by the task, whose columns the
        SQL gives their lineage. A command is its text, so two with one name but different text
        are two tables, and two tasks with one text read one."""
        b = self.b
        name = table['parts'][0]
        connection = '\0'.join(table['parts'][1:])
        digest = hashlib.sha256(f'{table.get("dialect")}\0{connection}\0{table["sql"]}'.encode()).hexdigest()[
            :16
        ]
        node_id = f'query.{system}.{digest}'
        existing = b.graph.nodes.get(node_id)
        if existing is None:
            existing = b.graph.add_node(
                Node(
                    id=node_id,
                    kind='table',
                    name=name,
                    relation=relation_key(f'{system}_query', *name.split('.'), digest),
                    origins=[system],
                    attrs={'outside_warehouse': True, 'inferred': True, 'sql_command': table['sql'][:4000]},
                )
            )
            for statement in b.analyse_cached(table['sql'], kind='view', dialect=table.get('dialect')):
                b.apply(statement, target=existing, origin=system, label=label, via=task.id)
        b.graph.add_edge(existing.id, task.id, 'feeds', origin=system)
        return existing

    def qualified(self, node: Node, column: str) -> str:
        relation = node.relation or self.b.graph.label(node)
        return '.'.join([*(_quoted(p) for p in relation.split('.')), _quoted(column)])

    def add_flow(self, flow: dict[str, Any], system: str, task: Node, label: str) -> None:
        b = self.b
        sources = [self.table_node(t, system, task, label) for t in flow['reads']]
        target = self.table_node(flow['target'], system, task, label)
        b.graph.add_edge(task.id, target.id, 'feeds', origin=system)
        for source in sources:
            if source.id.startswith('query.'):
                continue
            b.graph.add_edge(source.id, task.id, 'feeds', origin=system)
        columns = flow['columns']
        if flow.get('auto_map') and sources:
            known = [c.name for c in b.graph.columns_of(sources[0].id)]
            columns = [
                {'name': n, 'reads': [{'table': 0, 'column': n}], 'transform': 'direct'} for n in known
            ]
        for column in columns:
            out = b.column(target, column['name'], system)
            out.attrs.pop('documented_only', None)
            qualified: list[str] = []
            for read in column['reads']:
                source = sources[read['table']]
                up = b.column(source, read['column'], system)
                qualified.append(self.qualified(source, read['column']))
                b.graph.add_edge(
                    out.id, up.id, 'derived_from', transform=column['transform'], origin=system, via=task.id
                )
            expression = column.get('expression')
            if expression is not None:
                text = _substitute(expression, qualified)
                if text is not None:
                    out.attrs['expression'] = text
            elif len(qualified) == 1 and column['transform'] == 'direct':
                out.attrs['expression'] = qualified[0]
        for read in flow.get('references', []):
            used = b.column(sources[read['table']], read['column'], system)
            b.graph.add_edge(used.id, target.id, 'feeds', role='reference', origin=system, via=task.id)

    def add_trigger(self, trigger: dict[str, Any], dags: dict[tuple[str, str], Node]) -> None:
        for name in trigger['pipelines']:
            for (_, pipeline), dag in dags.items():
                if pipeline != name:
                    continue
                dag.attrs['schedule'] = '; '.join(
                    filter(None, [dag.attrs.get('schedule'), trigger['schedule']])
                )
                names = self.triggered.setdefault(dag.id, [])
                if trigger['name'] not in names:
                    names.append(trigger['name'])
                dag.attrs['triggers'] = list(names)

"""Informatica PowerCenter exports, read as XML and never run.

An exported repository file (``POWERMART``) holds folders of sources, targets, mappings, sessions
and workflows. The native core (``konstruct._core``, the Rust crate in ``src/informatica/``)
turns each mapping into SQL, one statement per target it loads, with mapplets expanded and
Source Qualifier and Lookup SQL overrides read as SQL. The build analyses that SQL as it analyses
a dbt model, so what a mapping loads has columns, column lineage and formulas like any table.

A mapping is a task. A session runs it, and a workflow is a DAG of its sessions and other tasks,
with each link's condition kept on the edge. A transformation that is not read is opaque and a
warning.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from typing import Any

from konstruct._core import informatica_read
from konstruct.core import jsonio
from konstruct.inputs.alteryx import decode, ident
from konstruct.plugins.api import (
    API_VERSION,
    Fragment,
    InputContext,
    InputFile,
    PluginEdge,
    PluginNode,
    Source,
    Sql,
)

MARKER = b'<POWERMART'
"""What an export holds near its start; any other XML file the input is handed is not one."""


def is_export(content: bytes) -> bool:
    """Whether a file starts like an export: ``<POWERMART`` within its first 4 KiB, in the
    encoding its byte order mark names, so the other XML files of a repository are left alone."""
    head = content[:4096]
    if head.startswith((b'\xff\xfe', b'\xfe\xff')):
        return '<POWERMART' in head.decode('utf-16', errors='ignore').upper()
    return MARKER in head.upper()


def count(n: int, noun: str) -> str:
    return f'{n} {noun}{"" if n == 1 else "s"}'


class InformaticaInput:
    """Informatica PowerCenter as an input in the plugin registry."""

    api_version = API_VERSION
    patterns: tuple[str, ...] = ('*.xml',)
    max_bytes = 128 << 20

    def sniff(self, head: bytes) -> bool:
        """Whether a file is an export, from its first bytes: the build neither watches nor reads
        the other XML files of a repository."""
        return is_export(head)

    def read(self, files: Sequence[InputFile], context: InputContext) -> Fragment:
        fragment = Fragment()
        counts = {'mappings': 0, 'sessions': 0, 'workflows': 0}
        seen: set[str] = set()
        for file in files:
            if not is_export(file.content):
                continue

            def compute(file: InputFile = file) -> Any:
                try:
                    return jsonio.loads(informatica_read(file.path, decode(file.content)))
                except ValueError as error:
                    return {'error': str(error)}

            export = context.cached((hashlib.sha256(file.content).hexdigest(), file.path), compute)
            if 'error' in export:
                fragment.warnings.append(f'{file.path}: {export["error"]}')
                fragment.sources.append(Source(file.path, f'not read: {export["error"]}'))
                continue
            fragment.warnings += [f'{file.path}: {w}' for w in export['warnings']]
            loaded = 0
            for folder in export['folders']:
                loaded += self.folder(fragment, file.path, folder, counts, seen)
            fragment.sources.append(
                Source(
                    file.path,
                    f'{count(sum(len(f["mappings"]) for f in export["folders"]), "mapping")}, '
                    f'{count(sum(len(f["workflows"]) for f in export["folders"]), "workflow")}, '
                    f'{count(loaded, "target")} loaded',
                )
            )
        for key, value in counts.items():
            if value:
                fragment.counts[key] = value
        return fragment

    def folder(
        self, fragment: Fragment, path: str, folder: dict[str, Any], counts: dict[str, int], seen: set[str]
    ) -> int:
        name = folder['name']
        loaded = 0
        mapping_task: dict[str, str] = {}
        for mapping in folder['mappings']:
            task = ident('task', name, mapping['name'])
            if task in seen:
                fragment.warnings.append(
                    f'{path}: mapping {mapping["name"]} of folder {name} is defined twice'
                )
                mapping_task.setdefault(mapping['name'], task)
                continue
            seen.add(task)
            mapping_task[mapping['name']] = task
            counts['mappings'] += 1
            fragment.warnings += [f'{path}: {mapping["name"]}: {w}' for w in mapping['warnings']]
            attrs: dict[str, Any] = {
                'operator': 'Informatica mapping',
                'orchestrator': 'informatica',
                'folder': name,
            }
            if mapping['dialect']:
                attrs['sql_dialect'] = mapping['dialect']
            for kind in ('row_dependent', 'normalized'):
                marked = [
                    f'{s["target"]}.{c}' for s in mapping['statements'] for c, m in s['marks'] if m == kind
                ]
                if marked:
                    attrs[kind] = marked
            fragment.nodes.append(
                PluginNode(
                    id=task,
                    kind='task',
                    name=mapping['name'],
                    path=path,
                    description=mapping['description'] or None,
                    attrs=attrs,
                )
            )
            for statement in mapping['statements']:
                loaded += 1
                fragment.sql.append(Sql(statement['sql'], path, task=task, dialect=mapping['dialect']))
        for mapping in folder['sessions']:
            known = ident('task', name, mapping['mapping'])
            if known in seen:
                mapping_task.setdefault(mapping['mapping'], known)
        sessions = {s['name']: s['mapping'] for s in folder['sessions']}
        in_workflow: set[str] = set()
        for workflow in folder['workflows']:
            dag = ident('dag', name, workflow['name'])
            if dag in seen:
                fragment.warnings.append(
                    f'{path}: workflow {workflow["name"]} of folder {name} is defined twice; the first is kept'
                )
                continue
            seen.add(dag)
            counts['workflows'] += 1
            fragment.nodes.append(
                PluginNode(
                    id=dag,
                    kind='dag',
                    name=workflow['name'],
                    path=path,
                    description=workflow['description'] or None,
                    attrs={'orchestrator': 'informatica', 'folder': name},
                )
            )
            ids: dict[str, str] = {}
            for task in workflow['tasks']:
                node = ident('task', name, workflow['name'], task['name'])
                if node in seen:
                    fragment.warnings.append(
                        f'{path}: task {task["name"]} of workflow {workflow["name"]} is defined twice'
                    )
                    continue
                seen.add(node)
                ids[task['name']] = node
                mapping = (
                    sessions.get(task['session'] or task['name']) if task['task_type'] == 'Session' else None
                )
                attrs = {
                    'operator': f'Informatica {task["task_type"].lower() or "task"}',
                    'orchestrator': 'informatica',
                }
                if mapping:
                    attrs['mapping'] = mapping
                    in_workflow.add(task['session'] or task['name'])
                    counts['sessions'] += 1
                fragment.nodes.append(
                    PluginNode(id=node, kind='task', name=task['name'], path=path, attrs=attrs)
                )
                fragment.edges.append(PluginEdge(dag, node, 'runs'))
                if mapping and mapping in mapping_task:
                    fragment.edges.append(PluginEdge(node, mapping_task[mapping], 'runs'))
            for link in workflow['links']:
                if link['from'] in ids and link['to'] in ids:
                    edge_attrs = {'condition': link['condition']} if link['condition'] else {}
                    fragment.edges.append(
                        PluginEdge(ids[link['from']], ids[link['to']], 'precedes', edge_attrs)
                    )
        for session in folder['sessions']:
            if session['name'] in in_workflow:
                continue
            node = ident('task', name, 'session', session['name'])
            if node in seen:
                fragment.warnings.append(
                    f'{path}: session {session["name"]} of folder {name} is defined twice'
                )
                continue
            seen.add(node)
            counts['sessions'] += 1
            fragment.nodes.append(
                PluginNode(
                    id=node,
                    kind='task',
                    name=session['name'],
                    path=path,
                    attrs={
                        'operator': 'Informatica session',
                        'orchestrator': 'informatica',
                        'mapping': session['mapping'],
                    },
                )
            )
            if session['mapping'] in mapping_task:
                fragment.edges.append(PluginEdge(node, mapping_task[session['mapping']], 'runs'))
        return loaded


INPUT = InformaticaInput()

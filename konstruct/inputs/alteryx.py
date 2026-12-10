"""Alteryx workflows, macros and analytic apps, read as XML and never run.

Each workflow (``.yxmd``) or app (``.yxwz``) is a task. The native core (``konstruct._core``, the
Rust crate in ``src/alteryx/``) turns its tools into SQL, one statement per table or file the
workflow writes, with a macro (``.yxmc``) expanded where its file is in the repository. The build
analyses that SQL as it analyses a dbt model, so what a workflow writes has columns, column
lineage and formulas like any table. A tool that is not read (Python, R, Run Command, a macro whose
file is missing) is opaque and a warning.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from pathlib import PurePosixPath
from typing import Any

from konstruct._core import alteryx_read
from konstruct.core import jsonio
from konstruct.plugins.api import (
    API_VERSION,
    Fragment,
    InputContext,
    InputFile,
    PluginNode,
    Source,
    Sql,
)

WORKFLOW_SUFFIXES = ('.yxmd', '.yxwz')
MACRO_SUFFIX = '.yxmc'


def decode(content: bytes) -> str:
    """A file's text: UTF-8 (with or without a byte order mark), UTF-16 where it says so, else
    Windows-1252, which every byte is a character of."""
    if content.startswith((b'\xff\xfe', b'\xfe\xff')):
        return content.decode('utf-16', errors='replace')
    try:
        return content.decode('utf-8-sig')
    except UnicodeDecodeError:
        return content.decode('cp1252', errors='replace')


def ident(*parts: str) -> str:
    """A node id from names: no ``#``, no line break, no spaces."""
    return re.sub(r'[#\s]+', '_', '.'.join(parts))


def macro_texts(files: Sequence[InputFile]) -> dict[str, str]:
    """The macro files by their lower-case path in the repository, which the core finds the one a
    tool names from: relative to the workflow first, then by file name where only one has it."""
    return {
        f.path.replace('\\', '/').lower(): decode(f.content)
        for f in files
        if f.path.lower().endswith(MACRO_SUFFIX)
    }


def named_macros(text: str, macros: dict[str, str]) -> dict[str, str]:
    """The macros a workflow names by file name, and those they name in turn, so a workflow is not
    handed every macro of the repository."""
    found: dict[str, str] = {}
    pending = [text.lower()]
    while pending:
        lower = pending.pop()
        for key, body in macros.items():
            if key not in found and key.rsplit('/', 1)[-1] in lower:
                found[key] = body
                pending.append(body.lower())
    return found


class AlteryxInput:
    """Alteryx as an input in the plugin registry."""

    api_version = API_VERSION
    patterns: tuple[str, ...] = tuple(f'*{s}' for s in (*WORKFLOW_SUFFIXES, MACRO_SUFFIX))
    max_bytes = 128 << 20

    def read(self, files: Sequence[InputFile], context: InputContext) -> Fragment:
        fragment = Fragment()
        every = macro_texts(files)
        used: dict[str, int] = {}
        seen: set[str] = set()
        workflows = tools = 0
        for file in files:
            lower = file.path.lower()
            if not lower.endswith(WORKFLOW_SUFFIXES):
                continue
            task = ident('task', file.path)
            if task in seen:
                fragment.warnings.append(f'{file.path}: another workflow has the same id {task}; not read')
                continue
            seen.add(task)
            text = decode(file.content)
            macros = named_macros(text, every)
            digest = hashlib.sha256(jsonio.dumps(sorted(macros.items())).encode()).hexdigest()

            def compute(file: InputFile = file, text: str = text, macros: dict[str, str] = macros) -> Any:
                try:
                    return jsonio.loads(alteryx_read(file.path, text, macros))
                except ValueError as error:
                    return {'error': str(error)}

            flow = context.cached((hashlib.sha256(file.content).hexdigest(), file.path, digest), compute)
            if 'error' in flow:
                fragment.warnings.append(f'{file.path}: {flow["error"]}')
                fragment.sources.append(Source(file.path, f'not read: {flow["error"]}'))
                continue
            workflows += 1
            tools += flow['tools']
            for name in flow['macros']:
                used[name] = used.get(name, 0) + 1
            fragment.warnings += [f'{file.path}: {w}' for w in flow['warnings']]
            attrs: dict[str, Any] = {
                'operator': f'Alteryx {flow["kind"]}',
                'orchestrator': 'alteryx',
                'tools': flow['tools'],
            }
            if flow['dialect']:
                attrs['sql_dialect'] = flow['dialect']
            if flow['macros']:
                attrs['macros'] = flow['macros']
            if flow['opaque']:
                attrs['opaque_tools'] = [f'{o["tool"]} ({o["plugin"]})' for o in flow['opaque']]
            marked = [f'{s["target"]}.{c}' for s in flow['statements'] for c in s['row_dependent']]
            if marked:
                attrs['row_dependent'] = marked
            fragment.nodes.append(
                PluginNode(
                    id=task, kind='task', name=PurePosixPath(file.path).stem, path=file.path, attrs=attrs
                )
            )
            for statement in flow['statements']:
                fragment.sql.append(Sql(statement['sql'], file.path, task=task, dialect=flow['dialect']))
            written = len(flow['statements'])
            fragment.sources.append(
                Source(
                    file.path, f'{flow["tools"]} tool{"s" if flow["tools"] != 1 else ""}, {written} written'
                )
            )
        for file in files:
            if file.path.lower().endswith(MACRO_SUFFIX):
                count = used.get(file.path.replace('\\', '/').lower(), 0)
                fragment.sources.append(
                    Source(file.path, f'macro, used by {count} workflow{"s" if count != 1 else ""}')
                )
        if workflows:
            fragment.counts['workflows'] = workflows
            fragment.counts['tools'] = tools
        return fragment


INPUT = AlteryxInput()

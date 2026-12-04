"""A dbt project's manifest as its files are at a commit, made from the manifest as it is now.

dbt's artefacts (``target/manifest.json`` and ``catalog.json``) are not in git, and Konstruct never
runs dbt on someone's history, so the project's build at an earlier commit starts from today's
manifest and changes it to what the commit's files say:

- each model's SQL is its file at the commit, rendered with the commit's own macros (its
  ``macro-paths``) and today's refs, except that where the commit's macros are today's, a model
  whose file is today's keeps the SQL dbt compiled; a snapshot's is the body of its
  ``{% snapshot %}`` block, and one defined in YAML (dbt 1.9) keeps today's;
- a model, seed, snapshot or singular test whose file is gone is left out, and a model or seed
  whose file is new, or a snapshot whose block is, is added, with the dependencies its refs and
  sources name, but a model its ``config(enabled=...)``, its YAML or dbt_project.yml disables, or
  a snapshot dbt disables the same ways, as dbt leaves it out;
- documented columns, descriptions, constraints, configuration and generic tests are those of the
  commit's YAML, and a source is there only when the commit's YAML declares it;
- the semantic layer (``semantic_models:`` and ``metrics:``) and the exposures are those the
  commit's YAML declares, in the shape dbt's manifest gives them, with their refs resolved as a
  model's are;
- the catalog's entry for a model or snapshot whose file differs from today's is left out, so its
  columns are those its SQL at the commit gives rather than today's warehouse.

What it cannot know is listed in :attr:`ManifestAt.notes`.
"""

from __future__ import annotations

import ast
import contextlib
import copy
import csv
import functools
import hashlib
import io
import os
import re
import stat
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

import yaml

from konstruct.core import jsonio, yamlio
from konstruct.inputs import dbt

if TYPE_CHECKING:
    from konstruct.inputs.packages import Package

# A ref's package and name, then the version it asks for (``v=`` or ``version=``) where that is a
# literal, quoted or not; an expression only dbt can work out (``v=var('ver')``) gives no version.
_CALL_REF = re.compile(
    r"""\bref\(\s*['"]([^'"]+)['"](?:\s*,\s*['"]([^'"]+)['"])?"""
    r"""(?:\s*,\s*(?:v|version)\s*=\s*(?:['"]([^'"]*)['"](?=\s*\))|([\w.]+)(?=\s*\))|))?"""
)
_CALL_SOURCE = re.compile(r"""\bsource\(\s*['"]([^'"]+)['"]\s*,\s*['"]([^'"]+)['"]""")
_TO_REF = re.compile(r"""^\s*ref\(\s*['"]([^'"]+)['"]\s*(?:,\s*['"]([^'"]+)['"]\s*)?\)\s*$""")
_TO_SOURCE = re.compile(r"""^\s*source\(\s*['"]([^'"]+)['"]\s*,\s*['"]([^'"]+)['"]\s*\)\s*$""")
_RELATIONS = ('model', 'seed', 'snapshot')


@dataclass
class ManifestAt:
    """A project's manifest and catalog as its files are at one commit."""

    manifest: dict[str, Any]
    catalog: dict[str, Any] | None
    package_macros: list[str] = field(default_factory=list)
    """The models rendered here, rather than kept as dbt compiled them, that call a macro of an
    installed package, which is not in git: they are rendered without it."""
    uncatalogued: list[str] = field(default_factory=list)
    """The models and snapshots whose catalog entry was left out, as their files differ from
    today's: their columns come from their SQL alone."""
    package_compiled: list[str] = field(default_factory=list)
    """The models of installed packages that keep the SQL dbt compiled today, which inlines an
    ephemeral model of the project that the commit changed: packages are not in git."""
    moved: list[str] = field(default_factory=list)
    """The models the commit holds in another folder than today, which keep today's configuration:
    what dbt_project.yml configures for the commit's folder is not applied to them."""
    unsure_enabled: list[str] = field(default_factory=list)
    """The models kept although whether dbt enables them depends on what Konstruct does not know:
    their ``enabled`` config calls a macro or reads a name nothing defines, a var or env_var
    without a default, or the adapter's type, or is given inside a block; or their Jinja does not
    close, on which dbt fails."""
    notes: list[str] = field(default_factory=list)


def manifest_at(
    manifest: dict[str, Any],
    catalog: dict[str, Any] | None,
    project: dbt.DbtProject,
    keep: Callable[[Iterable[Path]], list[Path]],
    compiled_from: dict[str, str] | None = None,
    packages: Collection[str] = (),
    target: str = dbt.DEFAULT_TARGET,
    *,
    fetched: Sequence[Package] | None = None,
    vars: Mapping[str, Any] | None = None,
) -> ManifestAt:
    """The manifest and catalog of ``project``, whose files are as they are at a commit, from
    ``manifest`` and ``catalog`` as they are now. ``keep`` chooses which of the project's files
    may be read (the configuration's :meth:`~konstruct.engine.config.Config.inside`). Neither
    argument is changed.

    ``compiled_from`` is :func:`compile_inputs` as it is now: where the commit's are the same, a
    model whose own file is today's keeps today's compiled SQL, which dbt itself rendered, rather
    than being rendered again; otherwise every model is rendered with the commit's files.
    ``packages`` are the installed packages (:func:`installed_packages`), whose macros a model
    rendered here goes without, as they are not in git: those models are listed in
    :attr:`ManifestAt.package_macros`. ``target`` is what ``target.name`` gives the templates of
    the project's YAML (:func:`konstruct.inputs.dbt.target_name`), ``fetched`` the packages
    Konstruct fetched for a project without ``dbt_packages/``, whose macros those templates may
    call, and ``vars`` the vars given, over the project's own
    (:func:`konstruct.inputs.jinja.project_vars`)."""
    own = _own_package(manifest, project)
    nodes: dict[str, Any] = {k: dict(v) for k, v in (manifest.get('nodes') or {}).items()}
    sources: dict[str, Any] = {k: dict(v) for k, v in (manifest.get('sources') or {}).items()}
    written = {**manifest, 'nodes': nodes, 'sources': sources}
    result = ManifestAt(written, None)
    files = project_files(project, keep)
    compiled = compiled_from is not None and compile_inputs(project, keep) == compiled_from
    changed: set[str] = set()
    rewritten: list[str] = []
    gone: dict[str, dict[str, Any]] = {}
    covered: set[str] = set()
    headers: dict[str, dict[str, Any]] = {}
    for node_id in list(nodes):
        item = nodes[node_id]
        kind, path = item.get('resource_type'), item.get('original_file_path')
        if item.get('package_name', own) != own or not isinstance(path, str):
            continue
        if kind == 'test' and item.get('test_metadata'):
            del nodes[node_id]  # generic tests come from the commit's YAML below
            continue
        if kind not in (*_RELATIONS, 'test'):
            continue
        covered.add(Path(path).as_posix())
        text = files.get(Path(path).as_posix())
        if text is None:
            gone[node_id] = nodes.pop(node_id)
            continue
        if kind in ('model', 'snapshot') and not path.endswith(('.yml', '.yaml')):
            # dbt keeps a model's SQL without the whitespace around it.
            raw = _snapshot_body(text, str(item.get('name'))) if kind == 'snapshot' else text.strip()
            if raw is None:
                gone[node_id] = nodes.pop(node_id)
                continue
            if raw.strip() != str(item.get('raw_code') or '').strip():
                changed.add(node_id)
                rewritten.append(node_id)
                item['raw_code'] = raw
                item['config'] = {**(item.get('config') or {}), **_config_call(raw)}
        if kind in _RELATIONS:
            item['columns'] = {}
            item.pop('constraints', None)
        if kind == 'seed' and path.endswith('.csv'):
            # A seed's columns are its CSV's header, which a commit may change.
            headers[node_id] = _header(text)
            listed = ((catalog or {}).get('nodes') or {}).get(node_id)
            if isinstance(listed, dict) and {c.lower() for c in listed.get('columns') or {}} != {
                c.lower() for c in headers[node_id]
            }:
                changed.add(node_id)
    # dbt compiles an ephemeral model into the SQL of the models that read it, so a model keeps
    # the SQL dbt compiled only where no model upstream of it differs from today's either.
    today = manifest.get('nodes') or {}
    stale = _downstream(today, changed | gone.keys()) if compiled else set(nodes)
    ephemeral = {
        n
        for n in changed | gone.keys()
        if ((today.get(n) or {}).get('config') or {}).get('materialized') == 'ephemeral'
    }
    result.package_compiled = sorted(
        str(nodes[n].get('name'))
        for n in _downstream(today, ephemeral) & nodes.keys()
        if nodes[n].get('package_name', own) != own and 'compiled_code' in nodes[n]
    )
    for node_id in stale & nodes.keys():
        item = nodes[node_id]
        if (
            'compiled_code' in item
            and item.get('resource_type') in ('model', 'snapshot')
            and item.get('package_name', own) == own
            # A snapshot YAML declares has no SQL of its own to render: it keeps today's.
            and not str(item.get('original_file_path') or '').endswith(('.yml', '.yaml'))
        ):
            del item['compiled_code']
            macros = (item.get('depends_on') or {}).get('macros') or []
            if any(str(m).split('.')[1:2] and str(m).split('.')[1] in packages for m in macros):
                result.package_macros.append(str(item.get('name')))
    like = _typical(nodes, own) or _default(project, own)
    documents = _documents(project, files)
    adapter = (manifest.get('metadata') or {}).get('adapter_type')
    render = _template_renderer(project, keep, target, fetched, vars, adapter)
    # Where a node is written, target.schema and target.database are where the project's models
    # are read to be, as a model read from its file is put there whatever the profile says.
    place = _template_renderer(
        project, keep, target, fetched, vars, adapter, (like.get('schema'), like.get('database'))
    )
    declared, snapshots = _declared(documents, 'models'), _declared(documents, 'snapshots')
    enabled = _Enabled.of(project, own, render, vars, fetched)

    def built(kind: str, path: str, raw: str, name: str) -> bool:
        if kind == 'snapshot':
            return enabled.snapshot(path, raw, name, snapshots.get(name))
        return enabled.model(path, raw, declared.get(name))

    def configured(path: str, name: str, raw: str) -> dict[str, Any]:
        """Where a snapshot is written, as its ``config()`` says where only Jinja reads it, else its
        YAML, else dbt_project.yml, rendered."""
        given = snapshots.get(name)
        merged = {**enabled.settings('snapshots', path, name), **(given if isinstance(given, dict) else {})}
        found = {k: _rendered(merged[k], place, None) for k in _WRITTEN_TO if merged.get(k) is not None}
        return {**found, **_config_rendered(raw, place, _WRITTEN_TO)}

    _sources(sources, documents, own, like, render)
    rewritten += _new_nodes(nodes, project, files, covered, own, like, built, configured)
    # A model's dependencies once the commit's sources and new nodes are in, so that it depends on a
    # source or a model the commit adds, and on no source the commit's YAML no longer declares.
    _latest_versions(nodes, documents, own)
    refs = _Resolver(nodes, sources, own)
    for node_id in rewritten:
        item = nodes[node_id]
        # A model in another folder is new to the commit's files, but not to dbt: today's macros.
        today = item.get('depends_on') or (gone.get(node_id) or {}).get('depends_on')
        item['depends_on'] = _depends_on(item['raw_code'], refs, today)
    # A node whose file is today's keeps the dependencies dbt found, but where a call of its SQL
    # names another node at the commit (a seed for a model, the project's own model for a package's)
    # or none, the call's dependency follows the commit.
    before = _Resolver(manifest.get('nodes') or {}, manifest.get('sources') or {}, own)
    done = set(rewritten)
    for node_id, item in nodes.items():
        depends = item.get('depends_on')
        if node_id in done or not isinstance(depends, dict) or not depends.get('nodes'):
            continue
        raw = str(item.get('raw_code') or '')
        calls = list(zip(before.named(raw), refs.named(raw), strict=True))
        # A dependency is dropped when a call that named it names something else at the commit, and no
        # call names it there: two calls may name one node today and two at the commit.
        named = {new for _, new in calls}
        dropped = {old for old, new in calls if old != new} - named
        following = [n for n in depends['nodes'] if n not in dropped]
        following += [new for old, new in calls if old != new]
        now = [
            n
            for n in dict.fromkeys(following)
            if n is not None and (n in nodes or n in sources or not _referable(n))
        ]
        if now != depends['nodes']:
            item['depends_on'] = {**depends, 'nodes': now}
    result.unsure_enabled = sorted(enabled.unsure)
    for node_id in gone.keys() & nodes.keys():
        # The same model in another folder: still the model dbt configured today.
        old, item = gone[node_id], nodes[node_id]
        item.update({k: old[k] for k in ('database', 'schema', 'alias', 'relation_name') if k in old})
        item['config'] = {**(old.get('config') or {}), **_config_call(str(item.get('raw_code') or ''))}
        result.moved.append(str(item.get('name')))
    result.moved.sort()
    by_name = {
        (str(i.get('resource_type')), str(i.get('name'))): node_id
        for node_id, i in nodes.items()
        if i.get('package_name', own) == own
    }
    by_source = {(str(s.get('source_name')), str(s.get('name'))): k for k, s in sources.items()}
    for path, data in documents:
        for kind in _RELATIONS:
            for entry in data.get(f'{kind}s') or []:
                found = by_name.get((kind, str(entry.get('name')))) if isinstance(entry, dict) else None
                if found is not None:
                    _document(nodes[found], entry)
        for test in dbt.yaml_tests(data):
            if test.resource == 'source':
                source, _, table = test.owner.partition('.')
                attached = by_source.get((source, table))
            else:
                attached = by_name.get((test.resource, test.owner))
            # dbt lists a test its config disables apart from its nodes, and never runs it.
            if attached is not None and test.enabled(enabled.rendered):
                _test(nodes, own, path, attached, test, by_name, by_source)
    _semantic_layer(written, documents, own, files, nodes, sources, enabled)
    for node_id, header in headers.items():
        if node_id in nodes:
            nodes[node_id]['columns'] = {**header, **nodes[node_id].get('columns', {})}
    result.package_macros.sort()
    if catalog is not None:
        kept = copy.copy(catalog)
        kept['nodes'] = {
            k: v for k, v in (catalog.get('nodes') or {}).items() if k in nodes and k not in changed
        }
        result.catalog = kept
        result.uncatalogued = sorted(
            str(nodes[k].get('name')) for k in changed if k in (catalog.get('nodes') or {})
        )
    return result


def _downstream(nodes: dict[str, Any], changed: set[str]) -> set[str]:
    """``changed`` and every node of today's ``nodes`` that depends on one of them, however far
    down."""
    readers: dict[str, list[str]] = {}
    for node_id, item in nodes.items():
        for upstream in (item.get('depends_on') or {}).get('nodes') or []:
            readers.setdefault(str(upstream), []).append(node_id)
    found = set(changed)
    queue = list(changed)
    while queue:
        for reader in readers.get(queue.pop(), []):
            if reader not in found:
                found.add(reader)
                queue.append(reader)
    return found


def _own_package(manifest: dict[str, Any], project: dbt.DbtProject) -> str:
    """The project's package in today's manifest, which a commit may have named differently."""
    named = (manifest.get('metadata') or {}).get('project_name')
    if isinstance(named, str) and named:
        return named
    packages = Counter(
        str(i.get('package_name'))
        for i in (manifest.get('nodes') or {}).values()
        if i.get('resource_type') == 'model' and i.get('package_name')
    )
    return packages.most_common(1)[0][0] if packages else project.name


def project_files(
    project: dbt.DbtProject, keep: Callable[[Iterable[Path]], list[Path]], kind: str | None = None
) -> dict[str, str]:
    """Every file the project's paths hold (with ``kind``, only its paths of that kind; without,
    all but its macros), by its path in the project, read once: of a CSV file, such as a seed, only
    its header, which is all that is read of it. A link is not followed, so no file read is
    outside the project."""
    root = project.root.resolve()
    found: dict[str, str] = {}
    for name, paths in project.paths.items():
        if (name != kind) if kind is not None else name == 'macro':
            continue
        for base in paths:
            start = base.resolve()
            if not start.is_dir() or not start.is_relative_to(root):
                continue
            listed = []
            for folder, directories, names in os.walk(start):
                directories[:] = [d for d in directories if d not in dbt.SKIP_DIRS]
                # Only regular files (not a link, nor a pipe that would block a read) whose names
                # are UTF-8, as every name Konstruct writes or prints must be.
                listed += [Path(folder, n) for n in names if _readable(folder, n)]
            for file in keep(listed):
                try:
                    found[file.relative_to(root).as_posix()] = (
                        _csv_header(file)
                        if file.name.lower().endswith('.csv')
                        else file.read_text(encoding='utf-8', errors='replace')
                    )
                except (OSError, ValueError):
                    continue
    return found


_HEADER_MOST = 1 << 20
"""The most characters of a CSV file read for its header."""


def _csv_header(file: Path) -> str:
    """The first record of a CSV file (a seed's header, all that is read of a seed's file), not
    the rows after it, which may be large: the text up to the first line break outside quotes."""
    head = ''
    quoted = False
    with file.open(encoding='utf-8', errors='replace', newline='') as handle:
        while len(head) < _HEADER_MOST and (chunk := handle.read(1 << 16)):
            for at, char in enumerate(chunk):
                if char == '"':
                    quoted = not quoted
                elif char in '\r\n' and not quoted:
                    return head + chunk[:at]
            head += chunk
    return head


def _readable(folder: str, name: str) -> bool:
    try:
        name.encode('utf-8')
        return stat.S_ISREG(Path(folder, name).lstat().st_mode)
    except (OSError, UnicodeEncodeError):
        return False


def _snapshot_body(text: str, name: str) -> str | None:
    """The SQL of the snapshot ``name``: the body of its ``{% snapshot %}`` block, as dbt keeps it."""
    return next((body for found, body in _snapshots(text) if found == name), None)


def _snapshots(text: str) -> list[tuple[str, str]]:
    """The name and body of each ``{% snapshot %}`` block of a file, as dbt's block extractor
    (``extract_toplevel_blocks``) finds them among the file's tags (:func:`_block_tags`), which
    it reads by its own rules rather than as Jinja's lexer does: not one a comment, a raw block or
    a string holds, and not one whose tag carries the ``+`` marker (``{%+ snapshot s %}``). The
    name is the first after the tag's ``snapshot`` (``{% snapshot s() %}`` is ``s``), and each
    body is the text between the block's tags as dbt keeps it, but the whitespace a ``-`` marker
    trims. dbt fails on a file whose block is inside an ``if`` or a ``for``, or another block, or
    does not close, or that has an ``endif`` or ``endfor`` with no start: the blocks closed before
    are kept, and what follows is not read."""
    found: list[tuple[str, str]] = []
    opened: tuple[str | None, int] | None = None
    flow: list[str] = []
    for kind, name, start, end in _block_tags(text):
        if kind in _FLOW:
            flow.append(kind)
        elif kind in _FLOW_ENDS and (not flow or _FLOW[flow.pop()] != kind):
            return found
        if kind == 'snapshot':
            if flow or opened is not None:
                return found
            opened = (name, end)
        elif kind == 'endsnapshot' and opened is not None:
            if opened[0] is not None:  # dbt fails on a snapshot with no name
                found.append((opened[0], text[opened[1] : start]))
            opened = None
    return found


def _block_tags(text: str) -> Iterator[tuple[str, str | None, int, int]]:
    """The statements of ``text`` as dbt's block extractor finds them (dbt_common's
    ``TagIterator``): the tag's first name and the name after it, if any, and where the tag starts
    and ends. A tag opens with ``{%`` or ``{%-`` (the ``-`` takes the whitespace before it into the
    tag) and a name; it ends at the first ``%}`` outside its strings (``-%}`` takes the whitespace
    after it). A ``{{`` expression ends at the first ``}}`` outside its strings, a ``{#`` comment at
    the first ``#}``, and a ``raw`` tag at the first ``endraw`` after it. Where one does not close,
    dbt fails, and nothing more is found. The text is read once: each string looked for is looked
    for again only once the reading has passed where it was found."""
    ahead: dict[str, int] = {}

    def find(what: str, at: int) -> int:
        found = ahead.get(what, -2)
        if found == -2 or 0 <= found < at:
            found = ahead[what] = text.find(what, at)
        return found

    def first(*found: int) -> int:
        return min((f for f in found if f >= 0), default=-1)

    dead: set[str] = set()

    def string_end(at: int) -> int:
        # Where the first whole string from ``at`` ends, as dbt searches for it: a quote that no
        # quote of its kind closes starts none, and nor does any after it of its kind.
        while (quote := first(*(find(q, at) for q in '\'"' if q not in dead))) >= 0:
            if (string := _TOKEN.match(text, quote)) is not None and string.lastgroup == 'string':
                return string.end()
            dead.add(text[quote])
            at = quote + 1
        return -1

    at = 0
    while (match := _BLOCK_START.search(text, at)) is not None:
        opening = match[0][:2]
        if opening == '{#':
            close = find('#}', match.end())
            if close < 0:
                return
            at = close + 2
            continue
        if opening == '{{':
            at = match.end()
            while True:
                close, quote = find('}}', at), first(find("'", at), find('"', at))
                if quote < 0 or 0 <= close < quote:
                    break
                if (at := string_end(at)) < 0:
                    return
            if close < 0:
                return
            at = close + 2
            continue
        start = match.start()
        if text.startswith('{%-', start):
            while start > at and text[start - 1].isspace():
                start -= 1
        if match[1] == 'raw':
            raw = _BLOCK_RAW.search(text, start)
            endraw = _BLOCK_ENDRAW.search(text, raw.end()) if raw is not None else None
            if endraw is None:
                return
            at = endraw.end()
        else:
            at = match.end()
            while True:
                close, quote = find('%}', at), first(find("'", at), find('"', at))
                dash = close - 1 >= at and text[close - 1] == '-'
                if quote < 0 or 0 <= close - dash < quote:
                    break
                if (at := string_end(quote)) < 0:
                    return
            if close < 0:
                return
            at = close + 2
            if dash and (space := _SPACE.match(text, at)) is not None:
                at = space.end()
        yield match[1], match[2], start, at


class _Tag(NamedTuple):
    """A Jinja expression (``{{ x }}``) or statement (``{% if x %}``): where it starts and ends,
    and where its code does, inside its delimiters and their whitespace markers (``-`` or ``+``)."""

    start: int
    end: int
    statement: bool
    code_start: int
    code_end: int
    assigns: bool
    """Whether its code has an ``=`` outside its strings and brackets that is not part of ``==``,
    ``!=``, ``<=`` or ``>=``: a ``set`` statement that has one assigns (``{% set x = 1 %}``), and
    one that has none opens a block that ``endset`` closes (``{% set x | trim %}``)."""


class _Template(NamedTuple):
    """A template as Jinja's lexer reads it (:func:`_jinja`)."""

    tags: list[_Tag]
    """Its expressions and statements, but not its comments and raw blocks, which are not run."""
    calls: list[tuple[int, int, int, bool, bool]]
    """Each ``config(...)`` or ``config.set(...)`` call in the code of a tag that is not inside
    another's brackets: the tag's index, where the call starts and ends, after the bracket that
    closes it, whether it is ``config.set``, and whether another call is inside its brackets."""
    finished: bool
    """Whether it was read to its end: Jinja fails on a tag, a string, a bracket, a comment or a
    raw block that does not close, and nothing after one is read."""


def _jinja(text: str) -> _Template:
    """``text`` read once from the start as Jinja's lexer reads it, so in time linear in its length.
    Outside a tag, ``{#`` starts a comment that ends at the first ``#}``, and ``{% raw %}`` a raw
    block that ends at the first ``{% endraw %}``: what either holds is not read. Inside a tag, a
    string is a string whatever it holds (``'}}{#'``), and the tag ends at the first ``}}`` or
    ``%}`` outside its strings and brackets."""
    tags: list[_Tag] = []
    calls: list[tuple[int, int, int, bool, bool]] = []
    at = 0
    while (opening := _OPENING.search(text, at)) is not None:
        start, kind = opening.start(), opening[1]
        if kind == '#':
            close = text.find('#}', start + 2)
            if close < 0:
                # Jinja fails on a comment that does not close, unless nothing follows its opening.
                return _Template(tags, calls, opening.end() == len(text))
            at = close + 2
            continue
        raw = _RAW.match(text, start) if kind == '%' else None
        if raw is not None:
            endraw = _ENDRAW.search(text, raw.end())
            if endraw is None:
                return _Template(tags, calls, raw.end() == len(text))
            at = endraw.end()
            continue
        closing = '%}' if kind == '%' else '}}'
        # Each open bracket, with where the config() or config.set() call it opens starts, else -1,
        # and whether it is config.set().
        brackets: list[tuple[str, int, bool]] = []
        found: list[tuple[int, int, int, bool, bool]] = []
        named, setter, dotted, assigns = -1, False, False, False
        # How many calls are open, and whether one has closed inside the outermost: an inner call
        # is part of the outer one's arguments, so it is not a call of its own, and its text is
        # never taken apart from the outer one's, which would read the text again for each.
        calls_open, inner = 0, False
        # Where config starts, when the tokens before are config and a dot, else -1.
        config_dot = -1
        at = opening.end()
        while brackets or not text.startswith(closing, at):
            token = _TOKEN.match(text, at)
            if token is None:
                return _Template(tags, calls, False)
            at, group, char = token.end(), token.lastgroup, token[0]
            if group == 'space':
                continue
            if group != 'other':  # a name or a string
                # config is called where its name, not an attribute's (x.config), comes before a (,
                # and config.set where config, a dot and set do.
                if dotted:
                    named, setter = (config_dot, True) if char == 'set' and config_dot >= 0 else (-1, False)
                else:
                    named, setter = token.start() if char == 'config' else -1, False
                dotted, config_dot = False, -1
                continue
            if char in '([{':
                call = named if char == '(' else -1
                calls_open += call >= 0
                brackets.append((char, call, setter))
            elif char in ')]}':
                if not brackets or brackets[-1][0] != _PAIRS[char]:
                    return _Template(tags, calls, False)
                _, call, setting = brackets.pop()
                if call >= 0:
                    calls_open -= 1
                    if calls_open:
                        inner = True
                    else:
                        found.append((len(tags), call, at, setting, inner))
                        inner = False
            elif char in '\'"':
                return _Template(tags, calls, False)  # a string that does not close
            elif char == '=' and not brackets:
                assigns = assigns or (text[at - 2] not in '=!<>' and not text.startswith('=', at))
            config_dot = named if char == '.' and not setter else -1
            named, setter, dotted = -1, False, char == '.'
        code_end = at - 1 if at > opening.end() and text[at - 1] in '-+' else at
        tags.append(_Tag(start, at + 2, kind == '%', opening.end(), code_end, assigns))
        calls += found
        at += 2
    return _Template(tags, calls, True)


class _Calls(NamedTuple):
    """The ``config(...)`` calls of a model that dbt runs (:func:`_config_calls`)."""

    calls: list[tuple[str, bool]]
    """The text of each call with its arguments as keywords (:func:`_keyword_form`), with whether
    it may not run: a block (an ``if``, a ``for``, a macro) holds it, or it is part of a larger
    expression (``config(...) if x``)."""
    finished: bool
    """Whether what the calls give is known: the model's Jinja, and each hook a call that runs
    gives as a template, is read to its end, each block's end closes a block, and each call's
    arguments are keywords or one literal dict. dbt fails on Jinja that does not close, and a
    call given a name (``config(cfg)``) gives what the name holds, so what dbt does with the model
    is not known."""


def _config_calls(raw: str) -> _Calls:
    """The ``config(...)`` calls of a model, read with its Jinja (:func:`_jinja`): one in a Jinja
    comment, a raw block or a string is none, but one in a SQL comment is, as dbt renders the Jinja
    inside it. A call is the whole of an expression (``{{ config(...) }}``) or of a ``do`` or ``set``
    statement (``{% do config(...) %}``), else part of one, which may not run, as may one with
    another call inside its brackets (``config(materialized=config(enabled=false))``)."""
    read = _jinja(raw)
    blocks, open_before, finished = 0, [], read.finished
    for tag in read.tags:
        open_before.append(blocks)
        if tag.statement:
            word = found[1] if (found := _WORD.match(raw, tag.code_start, tag.code_end)) else ''
            if word in _BLOCKS or (word == 'set' and not tag.assigns):
                blocks += 1
            elif word.startswith('end') and (word[3:] in _BLOCKS or word == 'endset'):
                # An end with no block open is one Jinja fails on, so the count is not to be trusted.
                finished = finished and blocks > 0
                blocks = max(blocks - 1, 0)
    calls: list[tuple[str, bool]] = []
    heads: dict[int, int] = {}
    for index, start, end, setter, inner in read.calls:
        tag = read.tags[index]
        if index not in heads:
            head = (_STATEMENT_HEAD if tag.statement else _SPACE).match(raw, tag.code_start, tag.code_end)
            heads[index] = head.end() if head is not None else -1
        whole = start == heads[index] and _SPACE.fullmatch(raw, end, tag.code_end) is not None
        text = _keyword_form(raw[start:end], setter)
        if text is None:
            finished = False
            continue
        runs = whole and not inner and not open_before[index]
        if runs and not _hooks_read(text):
            finished = False
        calls.append((text, not runs))
    return _Calls(calls, finished)


def _keyword_form(call: str, setter: bool) -> str | None:
    """The ``config(...)`` call ``call``, or the ``config.set(...)`` call where ``setter``, as the
    ``config(...)`` call that gives the same with keyword arguments, as dbt reads it:
    ``config({'enabled': false})`` and ``config.set('enabled', false)`` give what
    ``config(enabled=false)`` does. None where what the call gives cannot be read: an argument that
    is not a keyword, or one literal dict whose keys are literal strings, such as a name
    (``config(cfg)``), or both kinds, on which dbt fails."""
    opening = call.index('(')
    arguments = _arguments(call[opening + 1 : -1])
    if len(arguments) > 1 and not arguments[-1].strip():
        arguments.pop()  # a trailing comma
    items: list[tuple[str, str]] | None
    if setter:
        key = _string_literal(arguments[0]) if len(arguments) == 2 else None
        items = None if key is None else [(key, arguments[1])]
    elif all(_KEYWORD.match(a) or a.lstrip().startswith('**') or not a.strip() for a in arguments):
        return call
    else:
        items = _dict_items(arguments[0]) if len(arguments) == 1 else None
    if items is None:
        return None
    # dbt reads a dict's pre-hook and post-hook as the keywords pre_hook and post_hook; a key that
    # is no keyword is not one Konstruct reads.
    keywords = [(_HOOK_KEYS.get(key, key), value) for key, value in items]
    return 'config(' + ', '.join(f'{key}={value}' for key, value in keywords if key.isidentifier()) + ')'


def _dict_items(text: str) -> list[tuple[str, str]] | None:
    """The keys and the text of the values of the dict literal ``text`` (``{'a': x, 'b': y}``),
    or None where it is not one whose keys are each a literal string."""
    text = text.strip()
    if not text.startswith('{') or not text.endswith('}') or not _balanced(text[1:-1]):
        return None
    items: list[tuple[str, str]] = []
    for item in _arguments(text[1:-1]):
        if not item.strip():
            continue  # a trailing comma
        parts = _arguments(item, ':')
        key = _string_literal(parts[0]) if len(parts) == 2 else None
        if key is None:
            return None
        items.append((key, parts[1]))
    return items


def _string_literal(text: str) -> str | None:
    try:
        value = _literal(text)
    except (ValueError, TypeError, SyntaxError, RecursionError):
        return None
    return value if isinstance(value, str) else None


def _balanced(text: str) -> bool:
    """Whether each bracket of ``text`` outside its strings closes in it, after it opens."""
    depth, quote, escaped = 0, '', False
    for char in text:
        if quote:
            if escaped:
                escaped = False
            elif char == '\\':
                escaped = True
            elif char == quote:
                quote = ''
        elif char in '\'"':
            quote = char
        elif char in '([{':
            depth += 1
        elif char in ')]}':
            depth -= 1
            if depth < 0:
                return False
    return depth == 0 and not quote


_HOOK_KEYS = {'pre-hook': 'pre_hook', 'post-hook': 'post_hook'}


def _hooks_read(call: str) -> bool:
    """Whether each hook the ``config(...)`` call ``call`` gives as a literal is a template Jinja
    reads to its end: dbt renders a model's hooks when it reads its ``config()``, and fails on one
    that does not close (``post_hook="{# x"``), even where the call disables the model."""
    for argument in _arguments(call[call.index('(') + 1 : -1]):
        keyword = _KEYWORD.match(argument)
        if keyword is None or keyword[1] not in ('pre_hook', 'post_hook'):
            continue
        try:
            value = _literal(keyword[2])
        except (ValueError, TypeError, SyntaxError, RecursionError):
            continue
        for hook in value if isinstance(value, list | tuple) else [value]:
            sql = hook.get('sql') if isinstance(hook, dict) else hook
            if isinstance(sql, str) and not _jinja(sql).finished:
                return False
    return True


_OPENING = re.compile(r'{([{%#])[-+]?')
_RAW = re.compile(r'{%[-+]?\s*raw\s*(?:-%}\s*|%})')
_ENDRAW = re.compile(r'{%[-+]?\s*endraw\s*[-+]?%}')
_TOKEN = re.compile(
    r"""(?P<space>\s+)|(?P<string>'[^'\\]*(?:\\.[^'\\]*)*'|"[^"\\]*(?:\\.[^"\\]*)*")|(?P<name>\w+)"""
    r'|(?P<other>.)',
    re.DOTALL,
)
_PAIRS = {')': '(', ']': '[', '}': '{'}
_BLOCK_START = re.compile(r'{%-?\s*([A-Za-z_][A-Za-z0-9_]*)(?:\s+([A-Za-z_][A-Za-z0-9_]*))?|{#|{{')
_BLOCK_RAW = re.compile(r'{%-?\s*raw\s*(?:-%}\s*|%})')
_BLOCK_ENDRAW = re.compile(r'{%-?\s*endraw\s*(?:-%}\s*|%})')
_FLOW = {'if': 'endif', 'for': 'endfor'}
_FLOW_ENDS = frozenset(_FLOW.values())
_WORD = re.compile(r'\s*(\w*)')
_SPACE = re.compile(r'\s*')
_STATEMENT_HEAD = re.compile(r'\s*(?:do\s+|set\s+[\w.]+\s*=\s*)?')
_BLOCKS = frozenset({'if', 'for', 'macro', 'call', 'filter', 'with'})
_GIVES_ENABLED = re.compile(r'\benabled\s*=|\*\*')
_VAR_READ = re.compile(r'\bvar\(\s*([\'"])(.+?)\1')


def _config_rendered(raw: str, render: Callable[[str], str], keys: Collection[str]) -> dict[str, Any]:
    """The arguments named ``keys`` of a model's ``config()`` that are not literals but an expression
    only Jinja reads (``target.schema ~ '_x'``), rendered; one that renders to nothing or fails is
    left out. :func:`_config_call` reads the literal ones."""
    found: dict[str, Any] = {}
    for text, _ in _config_calls(raw).calls:
        for argument in _arguments(text[text.index('(') + 1 : text.rindex(')')]):
            keyword = _KEYWORD.match(argument)
            if keyword is None or keyword[1] not in keys:
                continue
            try:
                _literal(keyword[2])
                continue
            except (ValueError, TypeError, SyntaxError, RecursionError):
                pass
            value = _rendered('{{ ' + keyword[2].strip() + ' }}', render, None)
            if value is not None:
                found[keyword[1]] = value
    return found


def _config_call(raw: str) -> dict[str, Any]:
    """The literal arguments of a model's ``{{ config(...) }}``, each read on its own, as a literal
    and never run, so that one only Jinja reads (``'a' ~ var('b')``) leaves the others. ``true``,
    ``false`` and ``none`` are Jinja's literals as their capitalised forms are."""
    found: dict[str, Any] = {}
    for text, _ in _config_calls(raw).calls:
        for argument in _arguments(text[text.index('(') + 1 : text.rindex(')')]):
            keyword = _KEYWORD.match(argument)
            if keyword is None:
                continue
            try:
                found[keyword[1]] = _literal(keyword[2])
            except (ValueError, TypeError, SyntaxError, RecursionError):
                continue
    return found


_KEYWORD = re.compile(r'\s*([A-Za-z_]\w*)\s*=(?!=)(.*)', re.DOTALL)
_JINJA_LITERALS = {'true': True, 'false': False, 'none': None, 'True': True, 'False': False, 'None': None}


def _arguments(text: str, separator: str = ',') -> list[str]:
    """The arguments of a call, split at each comma (or ``separator``) outside brackets and quotes."""
    found, depth, start, quote, escaped = [], 0, 0, '', False
    for at, char in enumerate(text):
        if quote:
            if escaped:
                escaped = False
            elif char == '\\':
                escaped = True
            elif char == quote:
                quote = ''
        elif char in '\'"':
            quote = char
        elif char in '([{':
            depth += 1
        elif char in ')]}':
            depth -= 1
        elif char == separator and depth == 0:
            found.append(text[start:at])
            start = at + 1
    return [*found, text[start:]]


class _JinjaLiterals(ast.NodeTransformer):
    def visit_Name(self, node: ast.Name) -> ast.AST:
        return ast.Constant(_JINJA_LITERALS[node.id]) if node.id in _JINJA_LITERALS else node


def _literal(text: str) -> Any:
    """A literal of Python or Jinja syntax, never run."""
    return ast.literal_eval(_JinjaLiterals().visit(ast.parse(text.strip(), mode='eval')))


def _config_enabled(raw: str) -> str | None:
    """A template that renders the ``enabled`` argument of a model's ``{{ config(...) }}``, or
    ``none`` when the call gives none; None when the model has no ``config()`` call outside a
    block. The call is read as Jinja, not as Python: its other arguments may use what only Jinja
    has, such as ``~``."""
    calls = [text for text, nested in _config_calls(raw).calls if not nested]
    if not calls:
        return None
    # The last call that gives enabled wins, as each call of dbt's config() updates the one before.
    # Only its enabled argument is rendered: the others may read the adapter or a name the file
    # sets before the call, which do not decide whether dbt enables the model. A call that passes
    # **kwargs may give enabled in them, so all of it is.
    return (
        _ENABLED
        + ''.join(
            '{%- set given = '
            + (enabled if (enabled := _enabled_argument(call)) is not None else 'konstruct_' + call)
            + ' -%}{%- if given is not none %}{% set found.value = given %}'
            '{% endif -%}'
            for call in calls
        )
        + '{{ found.value }}'
    )


def _enabled_argument(call: str) -> str | None:
    """The expression of the ``enabled`` argument of the ``config(...)`` call ``call``, in
    parentheses, ``none`` when the call gives none; None when the call cannot be split into its
    arguments or passes ``**kwargs``."""
    opening = call.find('(')
    if opening < 0 or not call.endswith(')'):
        return None
    arguments, depth, quote, start, at = [], 0, '', opening + 1, opening + 1
    body_end = len(call) - 1
    while at < body_end:
        char = call[at]
        if quote:
            if char == '\\':
                at += 1
            elif char == quote:
                quote = ''
        elif char in '\'"':
            quote = char
        elif char in '([{':
            depth += 1
        elif char in ')]}':
            depth -= 1
            if depth < 0:
                return None
        elif char == ',' and depth == 0:
            arguments.append(call[start:at])
            start = at + 1
        at += 1
    if quote or depth:
        return None
    arguments.append(call[start:body_end])
    found = 'none'
    for argument in arguments:
        if argument.strip().startswith('**'):
            return None
        match = _ENABLED_ARGUMENT.match(argument)
        if match:
            if not argument[match.end() :].strip():
                return None  # no value: left to the whole call, which cannot be rendered
            found = f'({argument[match.end() :]})'
    return found


_ENABLED_ARGUMENT = re.compile(r'\s*enabled\s*=(?!=)')


# Keeps the enabled argument of a config() call, the template's own value, apart from its text.
_ENABLED = (
    '{%- macro konstruct_config() -%}{{ return(kwargs.enabled if "enabled" in kwargs else none) }}'
    '{%- endmacro -%}{%- set found = namespace(value=none) -%}'
)


def _depends_on(raw: str, refs: _Resolver, today: Any) -> dict[str, Any]:
    """What a model's SQL refers to: the nodes its ``ref()`` calls and ``source()`` calls name, with
    the macros today's manifest says it calls."""
    macros = (today or {}).get('macros') if isinstance(today, dict) else None
    return {
        'nodes': [n for n in dict.fromkeys(refs.named(raw)) if n is not None],
        'macros': list(macros or []),
    }


class _Resolver:
    """The node a ``ref()`` call names and the source a ``source()`` call names among ``nodes`` and
    ``sources``, each looked up in an index made once, so that resolving every model of a large
    project costs as much as reading its calls."""

    def __init__(self, nodes: dict[str, Any], sources: dict[str, Any], own: str) -> None:
        self.own = own
        self.relations: dict[tuple[str, str], list[tuple[str, dict[str, Any]]]] = {}
        """The models, seeds and snapshots by package and name, each version of a model among them."""
        for node_id, item in nodes.items():
            if item.get('resource_type') in _RELATIONS:
                key = (str(item.get('package_name')), str(item.get('name')))
                self.relations.setdefault(key, []).append((node_id, item))
        self.packages: dict[str, str] = {}
        """The package a relation of each name is first in, for a ref that names no package and a name
        the project lacks."""
        for package, name in self.relations:
            self.packages.setdefault(name, package)
        self.sources: dict[tuple[str, str], str] = {}
        """The sources by source name and table: the project's own, where dbt looks first, else the
        first package's."""
        packaged = {k: s for k, s in sources.items() if s.get('package_name', own) != own}
        for source_id, item in packaged.items():
            self.sources.setdefault((str(item.get('source_name')), str(item.get('name'))), source_id)
        for source_id, item in sources.items():
            if source_id not in packaged:
                self.sources[(str(item.get('source_name')), str(item.get('name')))] = source_id

    def named(self, raw: str) -> list[str | None]:
        """The node each ``ref()`` call of ``raw`` names, then the source each ``source()`` call
        names, in the order they are written, None for one that names nothing here."""
        found = [
            self.ref(m[1], m[2], m[3] or m[4]) if m[2] else self.ref(None, m[1], m[3] or m[4])
            for m in _CALL_REF.finditer(raw)
        ]
        return found + [self.source(m[1], m[2]) for m in _CALL_SOURCE.finditer(raw)]

    def ref(self, package: str | None, name: str, version: str | None = None) -> str | None:
        """The node ``ref()`` names: in ``package`` when it names one; else in the project, else in
        the first package with a relation of that name. At the ``version`` asked for, or with none,
        the model's latest version, else its highest, as dbt resolves it."""
        found = self.relations.get((package or self.own, name))
        if found is None and package is None:
            found = self.relations.get((self.packages.get(name, ''), name))
        if not found:
            return None
        versions = {_version(i['version']): k for k, i in found if i.get('version') is not None}
        if not versions:
            return found[-1][0]
        if version is not None:
            return versions.get(_version(version))
        latest = next((i['latest_version'] for _, i in found if i.get('latest_version') is not None), None)
        if latest is not None and _version(latest) in versions:
            return versions[_version(latest)]
        return versions[max(versions, key=functools.cmp_to_key(_version_order))]

    def source(self, source_name: str, name: str) -> str | None:
        return self.sources.get((source_name, name))


def _latest_versions(nodes: dict[str, Any], documents: list[tuple[str, dict[str, Any]]], own: str) -> None:
    """Each version of a model of the project with the latest version the commit's YAML gives the
    model, or none where it names none, so that its highest version is the latest, as in dbt."""
    versions: dict[str, list[dict[str, Any]]] = {}
    for item in nodes.values():
        if item.get('version') is not None and item.get('package_name', own) == own:
            versions.setdefault(str(item.get('name')), []).append(item)
    for _, data in documents:
        for entry in data.get('models') or []:
            if isinstance(entry, dict) and isinstance(entry.get('versions'), list):
                for item in versions.get(str(entry.get('name')), []):
                    item['latest_version'] = entry.get('latest_version')


def _referable(node_id: str) -> bool:
    """Whether ``node_id`` is a relation or a source, which a ``ref()`` or ``source()`` names."""
    return node_id.split('.', 1)[0] in (*_RELATIONS, 'source')


def _version(value: Any) -> str:
    """A model's version as text, the same whether it is written as a number or quoted: ``1``,
    ``1.0`` and ``'1'`` are one version."""
    text = str(value).strip()
    try:
        number = float(text)
    except ValueError:
        return text
    return str(int(number)) if number.is_integer() else text


def _version_order(one: str, other: str) -> int:
    """The order of two versions of a model, as dbt's: by their value where both are numbers, else
    as text."""
    try:
        first, second = float(one), float(other)
    except ValueError:
        return (one > other) - (one < other)
    return (first > second) - (first < second)


def _typical(nodes: dict[str, Any], own: str) -> dict[str, Any] | None:
    """A model in the database and schema most of the project's models are in, for a new node."""
    models = [i for i in nodes.values() if i.get('resource_type') == 'model' and i.get('package_name') == own]
    if not models:
        return None
    schemas = Counter((m.get('database'), m.get('schema')) for m in models)
    common = schemas.most_common(1)[0][0]
    found: dict[str, Any] = next(m for m in models if (m.get('database'), m.get('schema')) == common)
    return found


def _default(project: dbt.DbtProject, own: str) -> dict[str, Any]:
    """Where a new model goes in a manifest that has none of the project's models, as when the
    project has no manifest at all: a database named after the project and its ``main`` schema,
    the same at every commit, so two commits read alike. The name is a plain one, in ASCII and
    starting with a letter or an underscore, so a database can be attached under it."""
    database = re.sub(r'[^A-Za-z0-9_]', '_', project.name or own) or 'project'
    database = f'_{database}' if database[0].isdigit() else database
    return {'database': database, 'schema': 'main', 'relation_name': f'"{database}"."main"."model"'}


FILES_ONLY = 'files only'
"""What the manifest made from a project's files alone (:func:`files_manifest`) says made it."""


def disabled(
    project: dbt.DbtProject,
    paths: Collection[str],
    keep: Callable[[Iterable[Path]], list[Path]],
    *,
    target: str = dbt.DEFAULT_TARGET,
    fetched: Sequence[Package] | None = None,
    vars: Mapping[str, Any] | None = None,
    adapter: str | None = None,
) -> set[str]:
    """The files among ``paths`` (from the project's root) that hold only what dbt disables: a
    model file of the model paths whose model it disables, or a file of the snapshot paths each of
    whose snapshots it disables, as a manifest made from the project's files for ``adapter``
    (:func:`files_manifest`) leaves them out."""
    files = project_files(project, keep)
    documents = _documents(project, files)
    render = _template_renderer(project, keep, target, fetched, vars, adapter)
    enabled = _Enabled.of(project, project.name, render, vars, fetched)
    models, snapshots = _declared(documents, 'models'), _declared(documents, 'snapshots')
    found = set()
    for path, kind in _read(project, files, paths).items():
        text = files[path]
        if kind == 'snapshot':
            if not any(
                enabled.snapshot(path, body, name, snapshots.get(name)) for name, body in _snapshots(text)
            ):
                found.add(path)
        elif not enabled.model(path, text, models.get(Path(path).stem)):
            found.add(path)
    return found


def read_from(
    project: dbt.DbtProject, paths: Collection[str], keep: Callable[[Iterable[Path]], list[Path]]
) -> set[str]:
    """The files among ``paths`` (from the project's root) that a manifest made from the project's
    files reads a model or snapshot from, whether dbt builds it or disables it: each model file of
    the model paths, and each file of the snapshot paths that holds a snapshot block."""
    return set(_read(project, project_files(project, keep), paths))


def _read(project: dbt.DbtProject, files: Mapping[str, str], paths: Collection[str]) -> dict[str, str]:
    """The files among ``paths`` that the project's ``files`` hold and a manifest made from them
    reads, each with what it is read as: ``snapshot`` or ``model``."""
    root = project.root.resolve()

    def under(path: str, kind: str) -> bool:
        return any((root / path).is_relative_to(b.resolve()) for b in project.paths.get(kind, []))

    found = {}
    for path in paths:
        text = files.get(path)
        if text is None:
            continue
        if under(path, 'snapshot'):
            if _snapshots(text):
                found[path] = 'snapshot'
        elif under(path, 'model'):
            found[path] = 'model'
    return found


def _declared(documents: list[tuple[str, dict[str, Any]]], section: str) -> dict[str, Any]:
    """The ``config`` of each entry of a section of the YAML (``models`` or ``snapshots``), by name."""
    return {
        str(entry['name']): entry.get('config')
        for _, data in documents
        for entry in data.get(section) or []
        if isinstance(entry, dict) and entry.get('name')
    }


def files_manifest(
    project: dbt.DbtProject,
    keep: Callable[[Iterable[Path]], list[Path]],
    *,
    target: str = dbt.DEFAULT_TARGET,
    unsure: list[str] | None = None,
    packages: Sequence[Package] | None = None,
    vars: Mapping[str, Any] | None = None,
    adapter: str | None = None,
) -> dict[str, Any]:
    """A manifest for ``project`` made from its files alone, for a project dbt has not parsed:
    each model dbt enables and each seed from its file, its dependencies from its refs and
    sources, the sources and tests its YAML declares, in a database named after the project.
    Rendered by Konstruct's own sandbox, as each commit's files are (:func:`manifest_at`), so two
    commits read alike, with the ``packages`` Konstruct fetched and the ``vars`` given, for
    ``adapter`` (its ``metadata.adapter_type``, which the renderer dispatches for) where one is
    given. The models kept although whether dbt enables them cannot be told
    (:attr:`ManifestAt.unsure_enabled`) are added to ``unsure``."""
    metadata = {'generated_by': FILES_ONLY, 'project_name': project.name}
    empty = {
        'metadata': {**metadata, 'adapter_type': adapter} if adapter else metadata,
        'nodes': {},
        'sources': {},
    }
    made = manifest_at(empty, None, project, keep, target=target, fetched=packages, vars=vars)
    if unsure is not None:
        unsure.extend(made.unsure_enabled)
    return made.manifest


def _relation_name(
    like: dict[str, Any], name: str, schema: str | None = None, database: str | None = None
) -> str | None:
    """``name`` quoted as ``like``'s relation name is, in its database and schema unless others
    are given."""
    relation = like.get('relation_name')
    if not isinstance(relation, str) or not relation:
        return None
    parts = relation.split('.')
    last = parts[-1]
    quote = last[0] if last[:1] in '"`[' else ''
    closing = {'[': ']'}.get(quote, quote)

    def quoted(value: str) -> str:
        return f'{quote}{value}{closing}'

    names = [database or like.get('database'), schema or like.get('schema'), name][-len(parts) :]
    return '.'.join(quoted(str(n)) for n in names if n)


def _new_nodes(
    nodes: dict[str, Any],
    project: dbt.DbtProject,
    files: dict[str, str],
    covered: set[str],
    own: str,
    like: dict[str, Any],
    built: Callable[[str, str, str, str], bool] = lambda kind, path, raw, name: True,
    configured: Callable[[str, str, str], dict[str, Any]] = lambda path, name, raw: {},
) -> list[str]:
    """A node for each model SQL file, seed CSV file and snapshot block of a snapshot SQL file the
    manifest has no node for, but the models and snapshots ``built`` (given the kind, the file's
    path, the SQL and the name) says dbt disables, which dbt's manifest leaves out. A snapshot's
    configuration is what ``configured`` (given its file's path and its name) says its YAML and
    dbt_project.yml give it, under what its ``config()`` gives (given its file's path, its name and
    its SQL, the arguments of its ``config()`` only Jinja reads, rendered). Returns the models and snapshots
    added, whose dependencies the caller gives them."""
    root = project.root.resolve()
    added: list[str] = []
    for kind, suffix in (('model', '.sql'), ('seed', '.csv'), ('snapshot', '.sql')):
        bases = [b.resolve() for b in project.paths.get(kind, [])]
        for relative, text in sorted(files.items()):
            path = root / relative
            base = next((b for b in bases if path.is_relative_to(b)), None)
            # A snapshot file may hold several blocks, so one of today's does not cover the others.
            if base is None or (relative in covered and kind != 'snapshot') or not relative.endswith(suffix):
                continue
            parts = path.relative_to(base).with_suffix('').parts
            # dbt's snapshot is the body of its block, named by the block, its file's name in its fqn.
            defined = (
                [(name, body, [own, *parts, name]) for name, body in _snapshots(text)]
                if kind == 'snapshot'
                else [(path.stem, text, [own, *parts])]
            )
            for name, raw, fqn in defined:
                unique_id = f'{kind}.{own}.{name}'
                if unique_id in nodes:
                    continue
                item: dict[str, Any] = {
                    'unique_id': unique_id,
                    'resource_type': kind,
                    'name': name,
                    'alias': name,
                    'package_name': own,
                    'database': like.get('database'),
                    'schema': like.get('schema'),
                    'relation_name': _relation_name(like, name),
                    'original_file_path': relative,
                    'fqn': fqn,
                    'config': {'materialized': kind if kind != 'model' else 'view'},
                    'columns': {},
                }
                if kind == 'seed':
                    item['columns'] = _header(raw)
                    nodes[unique_id] = item
                    continue
                if not built(kind, relative, raw, name):
                    continue
                given = configured(relative, name, raw) if kind == 'snapshot' else {}
                config = {**item['config'], **given, **_config_call(raw)}
                if kind == 'snapshot':
                    # A target_schema (before dbt 1.9) is the schema as written; a schema is put
                    # after the target's own, as dbt's default generate_schema_name does.
                    custom = config.get('schema')
                    schema = config.get('target_schema') or (
                        '_'.join(str(part) for part in (like.get('schema'), custom) if part)
                        if custom
                        else None
                    )
                    database = config.get('target_database') or config.get('database')
                    schema, database = (str(v) if v else None for v in (schema, database))
                    alias = str(config.get('alias') or name)
                    item.update(
                        alias=alias,
                        schema=schema or item['schema'],
                        database=database or item['database'],
                        relation_name=_relation_name(like, alias, schema, database),
                    )
                item.update(raw_code=raw, language='sql', config=config)
                nodes[unique_id] = item
                added.append(unique_id)
    return added


def _header(text: str) -> dict[str, Any]:
    """A seed's columns, from its CSV's header as a CSV reader reads it: quoted names unquoted, a
    comma inside quotes kept, and a byte order mark before it left out."""
    row = next(csv.reader(io.StringIO(text.removeprefix('\ufeff'))), [])
    return {c.strip(): {'name': c.strip()} for c in row if c.strip()}


def _documents(project: dbt.DbtProject, files: dict[str, str]) -> list[tuple[str, dict[str, Any]]]:
    found = []
    for relative, text in sorted(files.items()):
        if not relative.endswith(('.yml', '.yaml')) or relative == 'dbt_project.yml':
            continue
        data = _yaml(text)
        if isinstance(data, dict):
            found.append((relative, data))
    return found


@functools.lru_cache(maxsize=256)
def _yaml(text: str) -> Any:
    """A YAML file parsed, once for each text: most of the commits of a range share each file.
    What it gives is read, never changed."""
    try:
        return yamlio.load(text)
    except yaml.YAMLError:
        return None


class _TemplateRenderer:
    """A renderer of the short templates a source's YAML may hold (``{{ env_var('RAW', 'raw')
    }}``, ``{{ target.schema }}``) and a model's ``enabled``, by the sandbox with the project's
    macros, those of its ``packages`` and the ``vars`` given, made once it is needed.
    ``target.schema`` and ``target.database`` are those ``where`` gives, else the profile's, else
    unknown."""

    def __init__(
        self,
        project: dbt.DbtProject,
        keep: Callable[[Iterable[Path]], list[Path]],
        target: str,
        packages: Sequence[Package] | None = None,
        vars: Mapping[str, Any] | None = None,
        adapter: str | None = None,
        where: tuple[Any, Any] = (None, None),
    ) -> None:
        self.project, self.keep, self.target = project, keep, target
        self.packages, self.vars, self.adapter, self.where = packages, vars, adapter, where
        self.made: Any = None

    def _renderer(self) -> Any:
        from konstruct.inputs.jinja import Renderer

        if self.made is None:
            schema, database = dbt.target_location(self.project, self.target)
            schema = str(self.where[0]) if self.where[0] else schema
            database = str(self.where[1]) if self.where[1] else database
            self.made = Renderer(
                self.project.root,
                {'metadata': {'project_name': self.project.name}},
                macro_paths=self.project.macro_paths,
                adapter_type=self.adapter,
                keep=dbt.macro_keep(self.project, self.keep),
                target_name=self.target,
                packages=self.packages,
                vars=self.vars,
                target_schema=schema,
                target_database=database,
            )
        return self.made

    def __call__(self, text: str) -> str:
        found: str = self._renderer().render(text)
        return found

    def known(self, text: str) -> tuple[str, bool]:
        """``text`` rendered, and whether the render knew every value it used."""
        found: tuple[str, bool] = self._renderer().render_known(text)
        return found


def _template_renderer(
    project: dbt.DbtProject,
    keep: Callable[[Iterable[Path]], list[Path]],
    target: str,
    packages: Sequence[Package] | None = None,
    vars: Mapping[str, Any] | None = None,
    adapter: Any = None,
    where: tuple[Any, Any] = (None, None),
) -> _TemplateRenderer:
    """The renderer of a project's short templates (:class:`_TemplateRenderer`), for the adapter
    the manifest names (``adapter``), as its models are rendered."""
    return _TemplateRenderer(
        project, keep, target, packages, vars, adapter if isinstance(adapter, str) else None, where
    )


def _rendered(value: Any, render: Callable[[str], str], default: Any) -> Any:
    """``value`` with its Jinja rendered, or where it renders to nothing (``target.schema``, which
    only a profile gives) or fails, ``default``."""
    if not isinstance(value, str) or ('{{' not in value and '{%' not in value):
        return value
    try:
        found = ' '.join(render(value).split())
    except ValueError:
        found = ''
    return found or default


def _sources(
    sources: dict[str, Any],
    documents: list[tuple[str, dict[str, Any]]],
    own: str,
    like: dict[str, Any] | None,
    render: Callable[[str], str] = str,
) -> None:
    """Today's sources of the project kept only where the commit's YAML declares them, and a
    source for each table it declares that today's manifest does not have. A schema, database or
    identifier written as a template is rendered by the sandbox; one it renders to nothing is
    where the project's models are (a profile's schema, which dbt's ``target.schema`` gives)."""
    declared: dict[tuple[str, str], tuple[str, dict[str, Any], dict[str, Any]]] = {}
    for path, data in documents:
        for source in data.get('sources') or []:
            if not isinstance(source, dict) or not source.get('name'):
                continue
            for table in source.get('tables') or []:
                if isinstance(table, dict) and table.get('name'):
                    declared[(str(source['name']), str(table['name']))] = (path, source, table)
    present: set[tuple[str, str]] = set()
    for key in list(sources):
        item = sources[key]
        name = (str(item.get('source_name')), str(item.get('name')))
        if item.get('package_name', own) != own:
            continue
        if name not in declared:
            del sources[key]
            continue
        present.add(name)
        _, source, table = declared[name]
        # Where the table is, as the commit's YAML says, quoted as today's relation name is.
        identifier = str(_rendered(table.get('identifier'), render, None) or name[1])
        schema = str(_rendered(source.get('schema'), render, item.get('schema')) or name[0])
        database = _rendered(source.get('database'), render, item.get('database')) or item.get('database')
        relation = _relation_name(item, identifier, schema, database) if item.get('relation_name') else None
        item.update(
            identifier=identifier,
            schema=schema,
            database=database,
            relation_name=relation or (_relation_name(like, identifier, schema, database) if like else None),
            columns=_columns(table),
        )
    for (source_name, table_name), (path, source, table) in sorted(declared.items()):
        if (source_name, table_name) in present:
            continue
        identifier = str(_rendered(table.get('identifier'), render, None) or table_name)
        schema = str(_rendered(source.get('schema'), render, (like or {}).get('schema')) or source_name)
        database = _rendered(source.get('database'), render, (like or {}).get('database')) or (
            like or {}
        ).get('database')
        unique_id = f'source.{own}.{source_name}.{table_name}'
        sources[unique_id] = {
            'unique_id': unique_id,
            'resource_type': 'source',
            'source_name': source_name,
            'name': table_name,
            'identifier': identifier,
            'package_name': own,
            'database': database,
            'schema': schema,
            'relation_name': _relation_name(like, identifier, schema, database) if like else None,
            'original_file_path': path,
            'columns': _columns(table),
            'description': table.get('description') or '',
        }


# The sections of dbt's semantic layer and its exposures, each with the kind its ids start with.
_DECLARED = (('semantic_models', 'semantic_model'), ('metrics', 'metric'), ('exposures', 'exposure'))


def _semantic_layer(
    manifest: dict[str, Any],
    documents: list[tuple[str, dict[str, Any]]],
    own: str,
    files: dict[str, str],
    nodes: dict[str, Any],
    sources: dict[str, Any],
    enabled: _Enabled | None = None,
) -> None:
    """The project's semantic models, metrics and exposures as the commit's YAML declares them, in
    the shape of dbt's manifest, with each ``ref()`` and ``source()`` resolved as a model's are
    (:func:`_depends_on`), but those ``enabled`` says dbt disables. Today's of the project are
    kept only where the commit's YAML could declare them some other way: their file is there and
    has no list of its kind. An installed package's are today's."""
    on = enabled or _Enabled({}, own, [])
    declared: dict[str, dict[str, Any]] = {section: {} for section, _ in _DECLARED}

    def add(section: str, kind: str, path: str, item: dict[str, Any]) -> None:
        unique_id = f'{kind}.{own}.{item["name"]}'
        declared[section].setdefault(
            unique_id,
            {
                'unique_id': unique_id,
                'resource_type': kind,
                'package_name': own,
                'original_file_path': path,
                **item,
            },
        )

    resolver = _Resolver(nodes, sources, own)

    def refs(*texts: Any) -> list[str]:
        text = ' '.join(t for t in texts if isinstance(t, str))
        found = _depends_on(text, resolver, None)
        return list(found['nodes'])

    listing: dict[str, set[str]] = {section: set() for section, _ in _DECLARED}
    for path, data in documents:
        for section, _ in _DECLARED:
            if isinstance(data.get(section), list):
                listing[section].add(path)
        for entry in _named(data.get('semantic_models')):
            if not on('semantic_models', path, entry):
                continue
            model = _semantic_model(entry)
            model['depends_on'] = {'nodes': refs(entry.get('model')), 'macros': []}
            add('semantic_models', 'semantic_model', path, model)
            for measure in model['measures']:
                if measure.get('create_metric') is True:
                    # dbt makes a simple metric of a measure that asks for one.
                    add(
                        'metrics',
                        'metric',
                        path,
                        {
                            'name': measure['name'],
                            'label': measure.get('label'),
                            'description': measure.get('description')
                            or f'Metric created from measure {measure["name"]}',
                            'type': 'simple',
                            'type_params': {
                                'measure': _metric_input(measure['name']),
                                'expr': str(measure.get('expr') or measure['name']),
                            },
                            'filter': None,
                        },
                    )
        for entry in _named(data.get('metrics')):
            if on('metrics', path, entry):
                add('metrics', 'metric', path, _metric(entry))
        for entry in _named(data.get('models')):
            # dbt's newer spec: a model's own entry declares its semantic model, from its columns,
            # and the metrics over it.
            own_model = _own_semantic_model(entry)
            if own_model is None:
                continue
            listing['semantic_models'].add(path)
            own_model['depends_on'] = {'nodes': refs(own_model['model']), 'macros': []}
            add('semantic_models', 'semantic_model', path, own_model)
            for metric in _named(entry.get('metrics')):
                listing['metrics'].add(path)
                item = _metric(metric)
                if item['type'] == 'simple' and metric.get('agg'):
                    item['type_params']['metric_aggregation_params'] = {
                        'semantic_model': own_model['name'],
                        'agg': metric['agg'],
                        'agg_time_dimension': metric.get('agg_time_dimension')
                        or entry.get('agg_time_dimension'),
                        'non_additive_dimension': metric.get('non_additive_dimension'),
                    }
                add('metrics', 'metric', path, item)
        for entry in _named(data.get('exposures')):
            if not on('exposures', path, entry):
                continue
            listed = entry.get('depends_on')
            exposure: dict[str, Any] = {
                k: entry[k] for k in ('type', 'label', 'maturity', 'url', 'owner') if k in entry
            }
            exposure.update(
                name=str(entry['name']),
                description=entry.get('description') or '',
                depends_on={'nodes': refs(*(listed if isinstance(listed, list) else [])), 'macros': []},
            )
            add('exposures', 'exposure', path, exposure)
    for section, _ in _DECLARED:
        today = manifest.get(section)
        found = declared[section]
        for key, item in (today if isinstance(today, dict) else {}).items():
            if not isinstance(item, dict) or key in found:
                continue
            path = str(item.get('original_file_path') or '')
            # Declared some other way than a list in a YAML file (in a model's own entry, say):
            # what today's manifest has is what Konstruct can know of it.
            if item.get('package_name', own) != own or (path in files and path not in listing[section]):
                found[key] = item
        if found or isinstance(today, dict):
            manifest[section] = found


_PROJECT_KEYS = {
    'models': ('models',),
    'semantic_models': ('semantic-models', 'semantic_models'),
    'metrics': ('metrics',),
    'exposures': ('exposures',),
    'snapshots': ('snapshots',),
}


@dataclass
class _Enabled:
    """Whether dbt enables a semantic model, metric or exposure the commit's YAML declares: by the
    entry's own ``config: {enabled: ...}``, else by ``+enabled`` in the commit's dbt_project.yml,
    under the section, the project's name and the folders of the file (its fqn), the innermost
    setting winning. A value that is a template is rendered as dbt renders it, with every var
    (a list's or a mapping's too), the project's macros and its packages'; one that cannot be
    rendered here leaves the entry enabled."""

    config: dict[str, Any]
    own: str
    resource_paths: list[str]
    render: _TemplateRenderer | None = None
    """What renders a template ``enabled`` holds, as a model is rendered; without it, such a
    template leaves the entry enabled."""
    templated: set[str] = field(default_factory=set)
    """The vars dbt_project.yml sets to a template, whose value only dbt can render."""
    unsure: list[str] = field(default_factory=list)
    """The models kept because whether dbt enables them depends on what Konstruct does not know."""
    snapshot_paths: list[str] = field(default_factory=list)
    """The project's snapshot paths, under which a snapshot's fqn starts."""

    @classmethod
    def of(
        cls,
        project: dbt.DbtProject,
        own: str,
        render: _TemplateRenderer,
        vars: Mapping[str, Any] | None = None,
        fetched: Sequence[Package] | None = None,
    ) -> _Enabled:
        from konstruct.inputs.jinja import known_packages, templated_vars

        try:
            config = yamlio.read(project.root / 'dbt_project.yml')
        except (OSError, yaml.YAMLError):
            config = None
        root = project.root.resolve()

        def inside(kind: str) -> list[str]:
            return [
                p.resolve().relative_to(root).as_posix()
                for p in project.paths.get(kind, [])
                if p.resolve().is_relative_to(root)
            ]

        # A block of vars under a fetched package's name is that package's, as it is when the
        # project's models are rendered (konstruct.inputs.dbt.load).
        packages = known_packages(project.root, ()) | {p.name for p in fetched or ()}
        templated = templated_vars(project.root, own, packages, vars)
        return cls(
            config if isinstance(config, dict) else {},
            own,
            inside('model'),
            render,
            templated,
            snapshot_paths=inside('snapshot'),
        )

    def __call__(self, section: str, path: str, entry: dict[str, Any]) -> bool:
        given = entry.get('config')
        if isinstance(given, dict) and 'enabled' in given:
            return self.truth(given['enabled'])
        return self.truth(self.settings(section, path, str(entry['name'])).get('enabled', True))

    def settings(self, section: str, path: str, name: str) -> dict[str, Any]:
        """What dbt_project.yml configures under ``section`` for the entry ``name`` of the file
        ``path``: each setting (``+schema`` or ``schema``) as the innermost level of the entry's fqn
        that gives it says. A snapshot's fqn has its file's name among its folders, as in dbt."""
        snapshot = section == 'snapshots'
        paths = self.snapshot_paths if snapshot else self.resource_paths
        folder = next((path[len(p) + 1 :] for p in paths if p != '.' and path.startswith(p + '/')), path)
        parts = folder.split('/')
        fqn = [self.own, *parts[:-1], *([Path(parts[-1]).stem] if snapshot else []), name]
        found: dict[str, Any] = {}
        for key in _PROJECT_KEYS[section]:
            node = self.config.get(key)
            for part in [None, *fqn]:
                node = node if part is None else node.get(part) if isinstance(node, dict) else None
                if not isinstance(node, dict):
                    break
                # ``+enabled`` and ``enabled`` say the same; the one with the plus wins at a level.
                for setting in sorted(
                    (k for k in node if isinstance(k, str)), key=lambda k: k.startswith('+')
                ):
                    if not isinstance(node[setting], dict):
                        found[setting.removeprefix('+')] = node[setting]
        return found

    def model(self, path: str, raw: str, declared: Any) -> bool:
        """Whether dbt enables the model whose file is ``path`` and SQL ``raw``: by the ``enabled``
        its ``config()`` call gives, rendered by the sandbox with the project's vars (a Fivetran
        package enables one of two versions of a model by a var), else by ``declared``, its YAML
        entry's ``config``, else by dbt_project.yml. A value the sandbox cannot render, or renders
        only by standing in for what it does not know (a call of a package's macro that is not
        installed, a var with no default or set to a template, the adapter's type), a ``config()``
        in a block or part of a larger expression that gives ``enabled``, and Jinja that does not
        close, on which dbt fails, leave the model enabled, and add its name to :attr:`unsure`."""
        return self.node('models', path, raw, Path(path).stem, declared)

    def snapshot(self, path: str, raw: str, name: str, declared: Any) -> bool:
        """Whether dbt enables the snapshot ``name`` whose block in the file ``path`` has the body
        ``raw``, as :meth:`model` tells it for a model, by dbt_project.yml's ``snapshots:``."""
        return self.node('snapshots', path, raw, name, declared)

    def node(self, section: str, path: str, raw: str, name: str, declared: Any) -> bool:
        read = _config_calls(raw)
        giving = [(text, nested) for text, nested in read.calls if _GIVES_ENABLED.search(text)]
        reads = {m[2] for text, _ in giving for m in _VAR_READ.finditer(text)}
        # A config() in a block may give enabled or not, by what the block's condition says, and a
        # var the project sets to a template is what dbt renders it to, not its default. Jinja that
        # does not close is read no further, and dbt fails on it: a config() after it is not known.
        if not read.finished or reads & self.templated or any(nested for _, nested in giving):
            self.unsure.append(name)
            return True
        template = _config_enabled(raw)
        if template is not None:
            try:
                given, known = self.render.known(template) if self.render is not None else ('', False)
            except ValueError:
                known = False
            if not known:
                self.unsure.append(name)
                return True
            if given != 'None':
                return self.truth(given)
        entry: dict[str, Any] = {'name': name}
        if isinstance(declared, dict):
            entry['config'] = declared
        return self(section, path, entry)

    def truth(self, value: Any) -> bool:
        return dbt.truth(value, self.rendered)

    def rendered(self, text: str) -> str:
        """``text`` rendered as a model's templates are (:attr:`render`); ``true``, which reads as
        enabled, when it cannot be, or only by standing in for what Konstruct does not know."""
        if self.render is None:
            return 'true'
        try:
            found, known = self.render.known(text)
        except ValueError:
            return 'true'
        return found if known else 'true'


def _named(value: Any) -> list[dict[str, Any]]:
    """The named entries of a YAML list, but those its ``config`` disables, which dbt leaves out."""
    if not isinstance(value, list):
        return []
    return [
        e
        for e in value
        if isinstance(e, dict)
        and e.get('name')
        and not (isinstance(e.get('config'), dict) and e['config'].get('enabled') is False)
    ]


def _filter(value: Any) -> dict[str, Any] | None:
    """A semantic-layer ``filter`` as dbt's manifest has it: each template a ``where_filter``."""
    templates = [value] if isinstance(value, str) else value if isinstance(value, list) else []
    wheres = [{'where_sql_template': t} for t in templates if isinstance(t, str) and t.strip()]
    return {'where_filters': wheres} if wheres else None


def _metric_input(value: Any) -> dict[str, Any] | None:
    """A metric's input (a measure, a numerator, a metric a derived metric reads), named or given
    whole, with its filter as the manifest has it."""
    if isinstance(value, str):
        return {'name': value, 'filter': None, 'alias': None}
    if not isinstance(value, dict) or not value.get('name'):
        return None
    return {**value, 'name': str(value['name']), 'filter': _filter(value.get('filter'))}


def _semantic_model(entry: dict[str, Any]) -> dict[str, Any]:
    keys = ('label', 'primary_entity', 'defaults')
    return {
        **{k: entry[k] for k in keys if k in entry},
        'name': str(entry['name']),
        'description': entry.get('description') or '',
        'model': entry.get('model'),
        'entities': _named(entry.get('entities')),
        'dimensions': _named(entry.get('dimensions')),
        'measures': _named(entry.get('measures')),
    }


def _own_semantic_model(entry: dict[str, Any]) -> dict[str, Any] | None:
    """The semantic model a model's entry declares in dbt's newer spec (``semantic_model:``), its
    entities and dimensions its columns' ``entity`` and ``dimension``; None when it declares none."""
    config = entry.get('semantic_model')
    given = config if isinstance(config, dict) else {}
    if not config or given.get('enabled') is False:
        return None
    found: dict[str, list[dict[str, Any]]] = {'entity': [], 'dimension': []}
    for column in _named(entry.get('columns')):
        for kind, items in found.items():
            spec = column.get(kind)
            spec = {'type': spec} if isinstance(spec, str) else spec
            if not isinstance(spec, dict):
                continue
            item = {**spec, 'name': str(spec.get('name') or column['name']), 'expr': str(column['name'])}
            if kind == 'dimension' and column.get('granularity'):
                item['type_params'] = {'time_granularity': column['granularity']}
            items.append(item)
    time = entry.get('agg_time_dimension')
    return {
        'name': str(given.get('name') or entry['name']),
        'description': entry.get('description') or '',
        'model': f"ref('{entry['name']}')",
        'primary_entity': given.get('primary_entity') or entry.get('primary_entity'),
        'defaults': {'agg_time_dimension': time} if time else None,
        'entities': found['entity'],
        'dimensions': found['dimension'],
        'measures': [],
    }


# What dbt's newer spec writes on a metric itself, rather than under ``type_params``.
_PARAMS = ('measure', 'numerator', 'denominator', 'expr', 'metrics', 'window', 'grain_to_date')


def _metric(entry: dict[str, Any]) -> dict[str, Any]:
    given = entry.get('type_params')
    params = dict(given) if isinstance(given, dict) else {}
    for key in _PARAMS:
        if key not in params and key in entry:
            params[key] = entry[key]
    if 'metrics' not in params and isinstance(entry.get('input_metrics'), list):
        params['metrics'] = entry['input_metrics']
    if entry.get('input_metric') is not None:
        # A cumulative metric of the newer spec names the metric it accumulates.
        cumulative = params.get('cumulative_type_params')
        params['cumulative_type_params'] = {
            **(cumulative if isinstance(cumulative, dict) else {}),
            'metric': _metric_input(entry['input_metric']),
        }
    for key in ('measure', 'numerator', 'denominator'):
        if key in params:
            params[key] = _metric_input(params[key])
    if isinstance(params.get('metrics'), list):
        params['metrics'] = [i for i in map(_metric_input, params['metrics']) if i is not None]
    return {
        **{k: entry[k] for k in ('label', 'time_granularity', 'config') if k in entry},
        'name': str(entry['name']),
        'description': entry.get('description') or '',
        'type': str(entry.get('type') or '').lower(),
        'type_params': params,
        'filter': _filter(entry.get('filter')),
    }


def _columns(entry: dict[str, Any]) -> dict[str, Any]:
    return {
        str(c['name']): {k: c[k] for k in ('name', 'description', 'data_type', 'constraints') if k in c}
        for c in entry.get('columns') or []
        if isinstance(c, dict) and c.get('name')
    }


def _document(item: dict[str, Any], entry: dict[str, Any]) -> None:
    """A node's description, documented columns, constraints and configuration as the commit's
    YAML has them."""
    if isinstance(entry.get('description'), str):
        item['description'] = entry['description']
    if isinstance(entry.get('constraints'), list):
        item['constraints'] = entry['constraints']
    if isinstance(entry.get('config'), dict):
        item['config'] = {**(item.get('config') or {}), **entry['config']}
    item['columns'] = _columns(entry)


def _test(
    nodes: dict[str, Any],
    own: str,
    path: str,
    attached: str,
    test: dbt.TestDeclaration,
    by_name: dict[tuple[str, str], str],
    by_source: dict[tuple[str, str], str],
) -> None:
    """A generic test the commit's YAML declares, as dbt would list it in the manifest."""
    targets = [attached]
    target = test.kwargs.get('to')
    if isinstance(target, str):
        ref, source = _TO_REF.match(target), _TO_SOURCE.match(target)
        name = (ref[2] or ref[1]) if ref else None
        found = (
            next((by_name.get((k, name)) for k in _RELATIONS if (k, name) in by_name), None)
            if name
            else by_source.get((source[1], source[2]))
            if source
            else None
        )
        if found is not None:
            targets.append(found)
    title = '_'.join(p for p in (test.short, test.owner.replace('.', '_'), test.column) if p)
    digest = hashlib.sha256(
        jsonio.dumps([path, test.label, test.id_kwargs], sort_keys=True, default=str).encode()
    ).hexdigest()
    unique_id = f'test.{own}.{title}.{digest[:10]}'
    nodes[unique_id] = {
        'unique_id': unique_id,
        'resource_type': 'test',
        'name': test.custom_name or title,
        'package_name': own,
        'original_file_path': path,
        'test_metadata': {
            'name': test.short,
            'namespace': test.package,
            'kwargs': {**test.kwargs, **({'column_name': test.column} if test.column else {})},
        },
        'column_name': test.column,
        'attached_node': attached,
        'depends_on': {'nodes': targets, 'macros': []},
        'config': dict(test.config),
    }


def installed_packages(project: dbt.DbtProject) -> set[str]:
    """The packages installed in the project (under ``dbt_packages``), which are not in git."""
    installed = project.root / 'dbt_packages'
    return {p.name for p in installed.iterdir() if p.is_dir()} if installed.is_dir() else set()


@contextlib.contextmanager
def project_at(
    project: dbt.DbtProject,
    top: Path,
    ref: str,
    needed: Callable[[dbt.DbtProject, frozenset[str]], Callable[[str], bool]],
) -> Iterator[dbt.DbtProject | None]:
    """The dbt project as the commit ``ref`` holds it, in a temporary tree that holds its settings
    and the files ``needed`` chooses (given the project there and its settings), or None where
    the commit holds no dbt project there."""
    import shutil
    import tempfile

    from konstruct.engine import snapshot

    tree = Path(tempfile.mkdtemp(prefix='konstruct-review-'))
    try:
        prefix = project.root.resolve().relative_to(top)
        written: dict[str, bytes] = {}
        # The project's own settings first, which say where the rest of what is read lies.
        settings = settings_files(project)
        snapshot.write_tree(top, ref, prefix, tree / 'commit', written, only=settings.__contains__)
        there = dbt.read_project(tree / 'commit' / prefix, tree / 'commit')
        if there is not None:
            # The commit's profile is read as the project's is, with or without the user's settings.
            there.user_settings = project.user_settings
            snapshot.write_tree(top, ref, prefix, tree / 'commit', written, only=needed(there, settings))
        yield there
    finally:
        shutil.rmtree(tree, ignore_errors=True)


def write_macro_paths(
    project: dbt.DbtProject, there: dbt.DbtProject, top: Path, ref: str, trusted: bool
) -> None:
    """Write the macro files of the macro paths of ``there``, ``project`` as the commit ``ref``
    holds it in a tree of its own (:func:`project_at`), that lie in the repository outside the
    project's folder, as the build reads them: those in the folder built
    (:attr:`~konstruct.inputs.dbt.DbtProject.boundary`), and those above it only once the project
    is ``trusted``. The tree is the commit's repository, so every path in it stays in the
    repository at ``top``."""
    from konstruct.engine import snapshot

    commit = there.repository or there.root
    own = there.root.relative_to(commit)
    try:
        built = project.boundary.relative_to(top)
    except ValueError:
        built = own
    for folder in there.macro_paths or []:
        try:
            named = Path(os.path.normpath(folder)).relative_to(commit)
        except ValueError:
            continue
        if named.is_relative_to(own) or not (trusted or named.is_relative_to(built)):
            continue
        # A folder of its own, so writing it removes nothing the project's files wrote.
        snapshot.write_tree(top, ref, named, commit, {}, only=lambda name: name.endswith('.sql'))


SETTINGS = frozenset(
    {'dbt_project.yml', 'packages.yml', 'dependencies.yml', 'package-lock.yml', 'profiles.yml'}
)
"""The files at a dbt project's root that say how it is read: its settings, packages and profile."""


def settings_files(project: dbt.DbtProject) -> frozenset[str]:
    """The files of ``project`` (paths from its root) that say how it is read: :data:`SETTINGS`,
    and each profiles.yml in it that dbt reads the profile from (:func:`dbt.profile_paths`), such
    as the one in ``DBT_PROFILES_DIR``, which comes before the project's own."""
    root = Path(os.path.normpath(project.root.absolute()))
    found = set(SETTINGS)
    for path in dbt.profile_paths(project):
        written = Path(os.path.normpath(path.absolute()))
        if written.is_relative_to(root):
            found.add(written.relative_to(root).as_posix())
    return frozenset(found)


def compile_inputs(project: dbt.DbtProject, keep: Callable[[Iterable[Path]], list[Path]]) -> dict[str, str]:
    """Every file of the project besides its models' SQL that dbt's compiled SQL follows from, by
    path: dbt_project.yml, the package files, every YAML properties file and every macro. Where
    a commit's are byte for byte today's, today's compiled SQL is the commit's for each model
    whose own file is today's too."""
    found = {
        name: text for name, text in project_files(project, keep).items() if name.endswith(('.yml', '.yaml'))
    }
    found.update(project_files(project, keep, 'macro'))
    for name in _PACKAGE_FILES:
        path = project.root / name
        if path.is_file() and not path.is_symlink() and keep([path]):
            found[name] = path.read_text(encoding='utf-8', errors='replace')
    return found


_WRITTEN_TO = ('target_schema', 'target_database', 'schema', 'database', 'alias')
"""The settings that say where a snapshot is written."""

_PACKAGE_FILES = ('dbt_project.yml', 'packages.yml', 'dependencies.yml', 'package-lock.yml')

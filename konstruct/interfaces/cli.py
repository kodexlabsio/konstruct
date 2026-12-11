"""The Konstruct command line.

Exit status: 0 on success, 1 on an error (or, with ``build --strict``, on warnings, and when
``compile-metric`` refuses a query), 2 on a usage error, 3 when ``path`` or ``relate`` finds no
connection, ``joins`` finds no data to read, or ``define``, ``brief``, ``entity``, ``metric``,
``relate`` or ``compile-metric`` finds nothing by that name (``brief``: a term to hide).

"""

from __future__ import annotations

import argparse
import dataclasses
import json
import logging
import os
import re
import sys
import textwrap
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn

from konstruct import __version__
from konstruct.core.formats import FIELD, FIRST, FormatError, document
from konstruct.interfaces.console import Console, style_for
from konstruct.interfaces.layout import Style, Text, paragraph, wrap
from konstruct.interfaces.layout import command as command_lines
from konstruct.interfaces.project import OUT_DIR, Project, find_out_dir
from konstruct.interfaces.render import build_lines
from konstruct.interfaces.skill import AGENT_CHOICES
from konstruct.plugins.registry import BUILTINS

if TYPE_CHECKING:
    from konstruct.analysis.query import SearchMode
    from konstruct.analysis.release_notes import ReleaseNotes
    from konstruct.analysis.review import Review
    from konstruct.analysis.timeline import Timeline
    from konstruct.interfaces import github

__all__ = ['OUT_DIR', 'find_out_dir', 'main', 'parser']

BUILTIN_FORMATS = tuple(name for name, _ in BUILTINS['exports'])
NODE_KINDS = (
    'source',
    'table',
    'column',
    'model',
    'seed',
    'snapshot',
    'file',
    'dag',
    'task',
    'test',
    'exposure',
)


def _project(args: argparse.Namespace) -> Project:
    if getattr(args, 'graph', None):
        graph = Path(args.graph).resolve()
        return Project(graph.parent.parent, out_dir=graph.parent, plugins=not args.no_plugins)
    return Project(args.project, plugins=not args.no_plugins)


class UsageError(Exception):
    """A command line that does not say enough to be run: exit status 2, as argparse gives."""


def _ready(
    project: Project, args: argparse.Namespace, console: Console, *, warn_stale: bool = True
) -> Project:
    """Make sure a query command has a graph: build one if there is none, and refresh or warn
    when inputs changed since the last build. A directory with nothing to build and no graph of
    its own reads the graph of a repository built from GitHub into its konstruct-out instead
    (see :func:`_fetched`)."""
    if not project.has_graph() and not getattr(args, 'graph', None):
        project = _fetched(project, args, console)
    if not project.has_graph():
        if args.no_build:
            from konstruct.analysis.query import QueryError

            raise QueryError(f'no graph at {project.graph_path}; run `konstruct build` first')
        console.info(f'no graph yet; building {project.path}')
        with console.progress(f'Building {project.path}'):
            project.build()
        return project
    changed = project.changed_inputs()
    if changed and (warn_stale or args.refresh):
        shown = ', '.join(changed[:3]) + (f' and {len(changed) - 3} more' if len(changed) > 3 else '')
        if args.refresh:
            console.info(f'{len(changed)} input(s) changed ({shown}); updating the graph')
            with console.progress('Updating the graph'):
                project.build(update=True)
        else:
            console.warn(
                f'the graph is older than {len(changed)} changed input(s) ({shown})',
                'results may be out of date: add --refresh, or run `konstruct build --update`',
            )
    return project


def _fetched(project: Project, args: argparse.Namespace, console: Console) -> Project:
    """The project whose graph a query command reads when ``project`` has none: for a directory
    with nothing to build (no ``konstruct.toml`` and no input discovery finds), the graph
    ``konstruct build OWNER/REPO`` wrote into its konstruct-out, read as ``--graph`` reads it and
    named in a warning; otherwise ``project``, which the command builds. Several such graphs are
    a usage error, as the command cannot tell which was meant."""
    from konstruct.interfaces.status import fetched_graphs, inspect

    found = fetched_graphs(project.out_dir)
    if not found or inspect(project.path, follow=False, plugins=False).has_inputs:
        return project
    if len(found) > 1:
        raise UsageError(
            '; '.join(
                [
                    f'{project.path} has nothing to build, and {_relative(project.out_dir)} holds the '
                    f'graphs of {len(found)} repositories',
                    'name the one to read with --graph:',
                    *(f'`--graph {_relative(f.path)}` for {f.repository}, built {f.age}' for f in found),
                ]
            )
        )
    graph = found[0]
    console.warn(
        f'reading {_relative(graph.path)}, the graph of {graph.repository} built {graph.age}: '
        f'{project.path} has nothing to build',
        '--graph reads another graph',
    )
    return Project(graph.path.parent.parent, out_dir=graph.path.parent, plugins=not args.no_plugins)


def _emit(console: Console, result: Any, as_json: bool) -> None:
    if as_json:
        console.print(json.dumps(document(result), indent=2))
    else:
        console.print(result.text(console.ui))


def _relative(path: Path) -> str:
    try:
        return str(path.relative_to(Path.cwd()))
    except ValueError:
        return str(path)


# build


def cmd_build(args: argparse.Namespace, console: Console) -> int:
    from konstruct.engine.build import build
    from konstruct.engine.config import load_config

    if args.path and not Path(args.path).is_dir():
        from konstruct.interfaces import github, pull_request

        if pull_request.parse(args.path) is not None:
            console.error(f'{args.path} is a pull request; review it with `konstruct review {args.path}`')
            return 2
        repository = github.parse(args.path)
        if repository is not None:
            return _build_repository(repository, args, console)
    for given, option in (
        (args.project_dir, '--project-dir'),
        (args.max_size is not None, '--max-size'),
        (args.timeout is not None, '--timeout'),
    ):
        if given:
            console.error(f'{option} is for a repository on GitHub; give its URL')
            return 2
    root = Path(args.path or args.project)
    if not root.is_dir():
        console.error(f'{root} is not a directory')
        return 1
    config = load_config(root, Path(args.out) if args.out else None)
    config.override(
        run_dbt=False if args.no_dbt else None,
        warehouses=not args.no_warehouse,
        dialect=args.dialect,
        plugins=not args.no_plugins,
        packages=False if args.no_packages else None,
        vars=args.vars,
    )
    progress = console.progress(f'Building {config.root}')
    if not args.json and not progress.enabled:
        console.info(f'building {config.root}')
    with progress:
        result = build(config, update=args.update, conflicts=True)
    return _built(console, args, config.root, str(config.root), result)


def _build_repository(repository: github.Repository, args: argparse.Namespace, console: Console) -> int:
    """`build OWNER/REPO`: the repository's dbt project fetched into a temporary clone and built
    there, untrusted, into ``konstruct-out/OWNER-REPO`` (or ``--out``)."""
    from contextlib import ExitStack

    from konstruct.engine.build import build
    from konstruct.engine.config import ConfigError, load_config
    from konstruct.interfaces import github

    given = [
        option
        for value, option in (
            (args.project != '.', '-C'),
            (args.trust_config, '--trust-config'),
            (args.update, '--update'),
        )
        if value
    ]
    if given:
        console.error(
            f'{repository.name} is built afresh in a temporary clone and is never trusted; '
            f'drop {" and ".join(given)}'
        )
        return 2
    for value, option in ((args.max_size, '--max-size'), (args.timeout, '--timeout')):
        if value is not None and value <= 0:
            console.error(f'{option} must be more than 0')
            return 2
    out = Path(args.out or Path(OUT_DIR) / f'{repository.owner}-{repository.repo}').resolve()
    timeout = args.timeout or github.TIMEOUT
    try:
        # The time allowed covers the build too: the repository is not trusted, and its build
        # could otherwise run as long as its files make it.
        with github.time_limit(timeout, repository.name), ExitStack() as stack:
            progress = console.progress(f'Fetching {repository.name}')
            if not args.json and not progress.enabled:
                console.info(f'fetching {repository.name}')
            with progress:
                checkout = stack.enter_context(
                    github.fetch(
                        repository,
                        project=args.project_dir,
                        max_size=args.max_size or github.MAX_SIZE,
                        timeout=timeout,
                    )
                )
            if checkout.others:
                shown = ', '.join(checkout.others[:5]) + (
                    f' and {len(checkout.others) - 5} more' if len(checkout.others) > 5 else ''
                )
                console.info(
                    f'{repository.owner}/{repository.repo} also has dbt projects in {shown}; '
                    'build one with --project-dir DIR'
                )
            name = f'{repository.owner}/{repository.repo}'
            inside = f'/{checkout.project}' if checkout.project != '.' else ''
            shown_root = f'{name}{inside} at {checkout.commit[:7]}'
            # The repository's own connections, paths and plugins are never used, and dbt never runs.
            config = load_config(checkout.root, out, trusted=False)
            config.override(
                run_dbt=False,
                warehouses=False,
                dialect=args.dialect,
                plugins=False,
                packages=not args.no_packages,
                vars=args.vars,
            )
            config.repository = {
                'url': f'{repository.url}/tree/{checkout.commit}{inside}',
                'name': name,
                'ref': repository.ref,
                'commit': checkout.commit,
                'project': checkout.project,
            }
            progress = console.progress(f'Building {shown_root}')
            if not args.json and not progress.enabled:
                console.info(f'building {shown_root}')
            with progress:
                result = build(config, conflicts=True)
            return _built(console, args, config.root, shown_root, result, config.repository)
    except github.Unreadable as error:
        url = 'github.com' in args.path
        console.error(str(error) if url else f'there is no directory {args.path}, and on GitHub {error}')
    except (github.FetchError, ConfigError) as error:
        console.error(str(error))
    return 1


def _built(
    console: Console,
    args: argparse.Namespace,
    root: Path,
    shown: str,
    result: Any,
    repository: dict[str, Any] | None = None,
) -> int:
    """The summary of a build: ``shown`` names what was built, and ``repository`` the repository
    on GitHub it was fetched from (see :attr:`konstruct.engine.config.Config.repository`)."""
    from konstruct.analysis.findings import point_at, top_findings
    from konstruct.outputs.report import analyse

    graph = result.graph
    findings = analyse(graph)
    # The build makes the findings for REPORT.md, already pointed at the graph; without one, here.
    leads = result.findings
    if leads is None:
        leads = top_findings(graph, result.outputs[0].parent, root)
        point_at(leads, result.outputs[0], repository is not None)
    stats = graph.stats()
    outputs = [_relative(p) for p in result.outputs]
    if args.json:
        summary = {
            FIELD: FIRST,
            'root': repository['url'] if repository else str(root),
            'outputs': outputs,
            'seconds': round(result.seconds, 2),
            'inputs': graph.meta.get('sources', []),
            'nodes': {k: v for k, v in stats.items() if not k.startswith('edge:')},
            'edges': {k[5:]: v for k, v in stats.items() if k.startswith('edge:')},
            'lineage': {'covered': findings.lineage_covered, 'columns': findings.lineage_total},
            'dialect': {
                'name': graph.meta.get('dialect'),
                'source': graph.meta.get('dialect_source'),
                'evidence': graph.meta.get('dialect_evidence', []),
            },
            'cache': {'hits': result.cache_hits, 'misses': result.cache_misses},
            'warnings': graph.warnings,
            'findings': [f.to_dict() for f in leads.findings],
        }
        if leads.next is not None:
            summary['next'] = leads.next.to_dict()
        if repository is not None:
            summary['repository'] = repository
        console.print(json.dumps(summary, indent=2))
    else:
        _print_build(console, shown, result, findings, outputs, args.update, leads)
    return 1 if args.strict and graph.warnings else 0


def _print_build(
    console: Console,
    root: str,
    result: Any,
    findings: Any,
    outputs: list[str],
    update: bool,
    leads: Any = None,
) -> None:
    from konstruct.inputs.dialect import described

    graph = result.graph
    folder = _relative(result.outputs[0].parent)
    names = ', '.join(path.name for path in result.outputs)
    lines = build_lines(
        console.ui,
        root,
        graph.meta.get('sources', []),
        graph.stats(),
        findings.lineage_covered,
        findings.lineage_total,
        (result.cache_hits, result.cache_hits + result.cache_misses) if update else None,
        graph.warnings,
        f'{names} to {folder} in {result.seconds:.1f}s',
        outputs[1],
        leads,
        described(graph.meta),
    )
    console.print(console.ui.render(lines))


# trust


def cmd_trust(args: argparse.Namespace, console: Console) -> int:
    result = Project(args.path or args.project).trust(revoke=args.revoke)
    _emit(console, result, args.json)
    return 0


# status and init


def cmd_status(args: argparse.Namespace, console: Console) -> int:
    from konstruct.interfaces.status import inspect

    status = inspect(Path(args.project), plugins=not args.no_plugins)
    _emit(console, status, args.json)
    return 0


def cmd_init(args: argparse.Namespace, console: Console) -> int:
    from konstruct.engine.config import discover_warehouses, load_config
    from konstruct.inputs import dbt
    from konstruct.interfaces.status import inspect, render_config

    root = Path(args.project).resolve()
    target = root / 'konstruct.toml'
    if target.exists() and not args.force and not args.stdout:
        console.error(f'{_relative(target)} already exists; add --force to replace it')
        return 1
    config = load_config(root)
    text = render_config(config, inspect(root), discover_warehouses(config, dbt.find_projects(root)))
    if args.stdout:
        console.print(text.rstrip())
        return 0
    target.write_text(text, encoding='utf-8')
    console.print(f'konstruct: wrote {_relative(target)}; edit it if needed, then run `konstruct build`')
    return 0


# Questions


def cmd_impact(args: argparse.Namespace, console: Console) -> int:
    project = _ready(_project(args), args, console)
    _emit(console, project.impact(args.ref, args.depth), args.json)
    return 0


def cmd_trace(args: argparse.Namespace, console: Console) -> int:
    project = _ready(_project(args), args, console)
    _emit(console, project.trace(args.ref, args.depth), args.json)
    return 0


def cmd_path(args: argparse.Namespace, console: Console) -> int:
    project = _ready(_project(args), args, console)
    result = project.path_between(args.start, args.end)
    _emit(console, result, args.json)
    return 0 if result.found else 3


def cmd_search(args: argparse.Namespace, console: Console) -> int:
    project = _ready(_project(args), args, console)
    mode: SearchMode = 'semantic' if args.meaning else 'keyword'
    _emit(console, project.search(' '.join(args.text), args.limit, args.kind, mode), args.json)
    return 0


def cmd_describe(args: argparse.Namespace, console: Console) -> int:
    project = _ready(_project(args), args, console)
    _emit(console, project.describe(args.ref), args.json)
    return 0


def cmd_conflicts(args: argparse.Namespace, console: Console) -> int:
    project = _ready(_project(args), args, console)
    result = project.conflicts(args.limit, write=not args.no_write)
    result.every = args.all
    if args.format == 'markdown':
        console.print(result.markdown().rstrip())
    else:
        _emit(console, result, args.json)
    if not args.no_write:
        console.info(f'wrote CONFLICTS.md and conflicts.json to {project.out_dir}')
    if args.fail_on_measure_conflict and result.measures:
        return 1
    if args.fail_on_conflict and result.conflicts:
        if not result.measures:
            console.warn(
                f'exit status 1: --fail-on-conflict counts every pair, and {len(result.conflicts)} share only '
                'a name or are one measure at another grain; --fail-on-measure-conflict counts the '
                'conflicting definitions alone'
            )
        return 1
    return 0


def cmd_conform(args: argparse.Namespace, console: Console) -> int:
    if not args.paths and not args.warehouse:
        console.error('give a file or folder of semantic layers, or --warehouse')
        return 2
    if args.view and not args.warehouse:
        console.error('--view names a view in the warehouse: add --warehouse')
        return 2
    project = _ready(_project(args), args, console)
    with console.progress('Checking the semantic layers'):
        result = project.conform(
            args.paths, warehouse=args.warehouse, views=args.view, write=not args.warehouse
        )
    _emit(console, result, args.json)
    # Nothing read at all (every file failed) is not a pass.
    return 1 if result.failing or not result.documents else 0


def cmd_define(args: argparse.Namespace, console: Console) -> int:
    project = _ready(_project(args), args, console)
    result = project.define(' '.join(args.ref))
    _emit(console, result, args.json)
    return 0 if result.terms else 3


def cmd_check_sql(args: argparse.Namespace, console: Console) -> int:
    as_json = args.json or args.format == 'json'
    for option, value in (('--days', args.days), ('--limit', args.limit)):
        if value is not None and value < 1:
            console.error(f'{option} must be at least 1')
            return 2
    if args.history:
        if args.file is not None:
            console.error('give a file of SQL or --history, not both')
            return 2
        if args.format == 'markdown':
            console.error('--format markdown is for a check of SQL; --history prints text or json')
            return 2
        project = _ready(_project(args), args, console)
        with console.progress('Checking the query history'):
            history = project.check_history(days=args.days, limit=args.limit, pseudonymise=args.pseudonymise)
        _emit(console, history, as_json)
        return 1 if args.strict and history.approved_shadow else 0
    if args.file is None:
        console.error('give a file of SQL, - for standard input, or --history')
        return 2
    if args.file == '-':
        sql = sys.stdin.read()
    else:
        try:
            sql = Path(args.file).read_text(encoding='utf-8')
        except OSError as error:
            console.error(f'cannot read {args.file}: {error.strerror or error}')
            return 1
    project = _ready(_project(args), args, console)
    result = project.check_sql(sql)
    if args.format == 'markdown':
        console.print(result.markdown().rstrip())
    else:
        _emit(console, result, as_json)
    return 1 if result.failed(strict=args.strict) else 0


def cmd_ontology(args: argparse.Namespace, console: Console) -> int:
    project = _ready(_project(args), args, console)
    result = project.ontology()
    if args.format == 'yaml':
        console.print(result.to_yaml().rstrip())
    else:
        _emit(console, result, args.json)
    return 1 if args.strict and result.violations else 0


def cmd_contract(args: argparse.Namespace, console: Console) -> int:
    from konstruct.analysis.query import QueryError

    try:
        text = sys.stdin.read() if args.file == '-' else Path(args.file).read_text(encoding='utf-8')
    except (OSError, UnicodeDecodeError) as error:
        raise QueryError(f'cannot read {args.file}: {getattr(error, "strerror", None) or error}') from error
    project = _ready(_project(args), args, console)
    result = project.check_contract(text)
    _emit(console, result, args.json)
    return 0 if result.ok and not (args.strict and result.findings) else 1


def cmd_handshake(args: argparse.Namespace, console: Console) -> int:
    from konstruct.analysis import handshake
    from konstruct.analysis.handshake import HandshakeError, Source
    from konstruct.analysis.query import QueryError

    def project_for(source: Source) -> Project | None:
        """The project, with its graph built, only when the ontology has to name the data or
        the warehouse is the project's own."""
        if source.file or (source.table and source.column and source.warehouse):
            return None
        return _ready(_project(args), args, console, warn_stale=False)

    try:
        if args.action == 'finish':
            result: Any = handshake.finish(
                args.file,
                state=args.state,
                receipt=args.output,
                deadline=args.deadline,
            )
        else:
            source = Source(args.table, args.column, args.sum_column, args.file, args.warehouse)
            project = project_for(source)
            if args.action == 'start':
                result = handshake.start(
                    source,
                    entity=args.entity,
                    key=args.key,
                    output=args.output,
                    state=args.state,
                    sum=args.sum,
                    normaliser=args.normalise,
                    pad=args.pad,
                    min_overlap=args.min_overlap,
                    valid_for=handshake.duration(args.valid_for),
                    deadline=args.deadline,
                    project=project,
                )
            else:
                result = handshake.answer(
                    args.offer,
                    source,
                    output=args.output,
                    key=args.key,
                    state=args.state,
                    no_sum=args.no_sum,
                    sum_metric=args.sum,
                    scale=args.scale,
                    normaliser=args.normalise,
                    pad=args.pad,
                    min_overlap=args.min_overlap,
                    deadline=args.deadline,
                    project=project,
                )
    except HandshakeError as error:
        console.error(str(error))
        # A usage or input error is 2; anything that fails while the step runs is 1.
        return 2 if error.code == 'input' else 1
    except QueryError as error:
        console.error(str(error))
        return 1
    _emit(console, result, args.json)
    return 0


def cmd_pledge(args: argparse.Namespace, console: Console) -> int:
    from konstruct.analysis import pledge
    from konstruct.analysis.handshake import HandshakeError

    def schedule(file: str | None = None) -> pledge.Schedule:
        return pledge.Schedule(
            file or args.schedule,
            args.key or [],
            advanced=args.advanced,
            kind=args.kind,
            kind_column=args.kind_column,
            scale=args.scale,
        )

    status = 0
    try:
        if args.action == 'check':
            result: Any = pledge.check(schedule())
            status = 0 if result.clean else 1
        elif args.action == 'offer':
            options: dict[str, Any] = {
                'borrower': args.borrower,
                'facility': args.facility,
                'sum': not args.no_sum,
                'reveal_matches': args.reveal_matches,
                'pad': args.pad,
                'min_overlap': args.min_overlap,
                'valid_for': pledge.duration(args.valid_for),
                'deadline': args.deadline,
                'sign_key': args.sign_key,
            }
            if args.counterparty:
                result = pledge.round_offer(schedule(), args.counterparty, directory=args.round, **options)
            elif args.round != pledge.DEFAULT_ROUND:
                raise pledge.PledgeError('--round goes with --counterparty, once for each lender', 'input')
            else:
                result = pledge.offer(schedule(), output=args.output, state=args.state, **options)
        elif args.action == 'answer':
            result = pledge.answer(
                args.offer,
                schedule(),
                output=args.output,
                state=args.state,
                facility=args.facility,
                no_sum=args.no_sum,
                reveal_matches=args.reveal_matches,
                pad=args.pad,
                min_overlap=args.min_overlap,
                deadline=args.deadline,
            )
        elif args.action == 'finish':
            if args.round:
                if args.file or args.output:
                    raise pledge.PledgeError(
                        '--round finishes every answer in the round: name no FILE or -o', 'input'
                    )
                if not args.sign_key:
                    raise pledge.PledgeError(
                        'a round signs each receipt: name your key with --sign-key', 'input'
                    )
                result = pledge.round_finish(args.round, sign_key=args.sign_key, deadline=args.deadline)
            elif not args.file:
                raise pledge.PledgeError(
                    'name the answer or receipt to finish, or a --round directory', 'input'
                )
            else:
                result = pledge.finish(
                    args.file,
                    state=args.state,
                    receipt=args.output,
                    sign_key=args.sign_key,
                    deadline=args.deadline,
                )
        else:
            result = pledge.verify(
                args.receipt,
                starter_key=args.starter_key,
                answerer_key=args.answerer_key,
                schedule=schedule(args.with_schedule) if args.with_schedule else None,
                opening=args.opening,
                allow_key_file=True,
            )
            status = 0 if result.ok else 1
    except (pledge.PledgeError, HandshakeError) as error:
        console.error(str(error))
        # A usage or input error is 2; anything that fails while the step runs is 1.
        return 2 if error.code == 'input' else 1
    _emit(console, result, args.json)
    return status


def cmd_attest(args: argparse.Namespace, console: Console) -> int:
    from konstruct.analysis import attest

    project = _project(args)
    try:
        if args.action == 'build':
            result: Any = attest.build(
                project,
                args.start,
                args.end,
                receipts=args.receipts,
                sign_key=args.sign_key,
                output=args.output,
                deadline=args.deadline,
            )
        elif args.action == 'verify':
            result = attest.verify(
                args.file,
                public_key=args.public_key,
                receipts=args.receipts,
                project=project,
                allow_key_file=True,
                seed=args.seed,
                ledger=args.ledger,
                deadline=args.deadline,
            )
            _emit(console, result, args.json)
            # A ledger that holds but is not pinned to a key may be anyone's: a script that reads
            # only the exit status must not take it for a checked one.
            if not result.ok:
                return 1
            return 0 if result.trusted or args.allow_unpinned else 3
        else:
            result = attest.sample(
                args.ledger,
                size=args.size,
                selection=args.by,
                seed=args.seed,
                full=args.full,
                receipts=args.receipts,
                project=project,
                output=args.output,
                deadline=args.deadline,
            )
    except attest.AttestError as error:
        console.error(str(error))
        # A usage or input error is 2; a ledger that does not hold, or a file that cannot be read
        # or written, is 1.
        return 2 if error.code == 'input' else 1
    _emit(console, result, args.json)
    return 0


def _found(console: Console, question: Any) -> Any:
    """``question()``'s answer, or None after saying what it did not find: like ``define``, a
    name that matches nothing exits with status 3."""
    from konstruct.analysis.query import QueryError

    try:
        return question()
    except QueryError as error:
        console.error(str(error), hint=error.hint, suggestions=error.suggestions)
        return None


def cmd_entity(args: argparse.Namespace, console: Console) -> int:
    project = _ready(_project(args), args, console)
    result = _found(console, lambda: project.entity(' '.join(args.name)))
    if result is None:
        return 3
    _emit(console, result, args.json)
    return 0


def cmd_brief(args: argparse.Namespace, console: Console) -> int:
    project = _ready(_project(args), args, console)
    result = _found(console, lambda: project.brief(' '.join(args.question), args.hide))
    if result is None:
        return 3
    _emit(console, result, args.json)
    return 0


def cmd_metric(args: argparse.Namespace, console: Console) -> int:
    project = _ready(_project(args), args, console)
    name = ' '.join(args.name) if args.name else None
    result = _found(console, lambda: project.metric(name, limit=args.limit))
    if result is None:
        return 3
    _emit(console, result, args.json)
    return 0


def cmd_benchmark(args: argparse.Namespace, console: Console) -> int:
    from konstruct.analysis.atlas import AtlasError

    project = _ready(_project(args), args, console)
    name = ' '.join(args.name) if args.name else None
    try:
        result = _found(console, lambda: project.benchmark(name, atlas=args.atlas))
    except AtlasError as error:
        console.error(str(error))
        return 1
    if result is None:
        return 3
    _emit(console, result, args.json)
    if name is not None and not result.metrics:
        return 3
    return 0


def cmd_compile_metric(args: argparse.Namespace, console: Console) -> int:
    project = _ready(_project(args), args, console)
    result = _found(
        console,
        lambda: project.compile_metric(
            ' '.join(args.name),
            by=args.by or [],
            where=args.where or [],
            since=args.since,
            until=args.until,
            time=args.time,
            dialect=args.dialect,
        ),
    )
    if result is None:
        return 3
    if args.format == 'sql' and not args.json:
        if result.sql is None:
            for refusal in result.refused:
                console.error(f'refused {refusal.item}: {refusal.reason}')
        else:
            console.print(result.sql)
    else:
        _emit(console, result, args.json or args.format == 'json')
    return 0 if result.compiled else 1


def cmd_relate(args: argparse.Namespace, console: Console) -> int:
    project = _ready(_project(args), args, console)
    result = _found(console, lambda: project.relate(args.start, args.end))
    if result is None:
        return 3
    _emit(console, result, args.json)
    return 0 if result.found else 3


def cmd_joins(args: argparse.Namespace, console: Console) -> int:
    from konstruct.analysis.joins import check_options
    from konstruct.analysis.query import QueryError

    try:
        check_options(
            rows=args.rows,
            timeout=args.timeout,
            budget=args.budget,
            min_containment=args.min_containment,
            sketch_size=args.sketch_size,
            min_confidence=args.min_confidence,
        )
    except QueryError as error:
        console.error(str(error))
        return 2
    project = _ready(_project(args), args, console)
    result = _found(
        console,
        lambda: project.joins(
            warehouse=args.warehouse,
            rows=args.rows,
            timeout=args.timeout,
            budget=args.budget,
            min_containment=args.min_containment,
            sketch_size=args.sketch_size,
            names=not args.no_names,
            min_confidence=args.min_confidence,
        ),
    )
    if result is None:
        return 3
    _emit(console, result.only(args.status, args.limit), args.json)
    return 0


def cmd_sensitivity(args: argparse.Namespace, console: Console) -> int:
    project = _ready(_project(args), args, console)
    result = project.sensitivity(args.ref)
    _emit(console, result, args.json)
    return 1 if args.strict and (result.unheld or result.unheld_exposures or result.unmasked) else 0


def cmd_erasure(args: argparse.Namespace, console: Console) -> int:
    project = _ready(_project(args), args, console)
    _emit(console, project.erasure(args.ref, levels=args.levels), args.json)
    return 0


def cmd_twin(args: argparse.Namespace, console: Console) -> int:
    from konstruct.analysis.query import QueryError

    project = _ready(_project(args), args, console)
    counts: dict[str, int] = {}
    for item in args.table_rows:
        name, _, value = item.partition('=')
        if not value.isdigit() or int(value) < 1:
            console.error(f'--table-rows is TABLE=N with N at least 1, as in orders=5000; got {item!r}')
            return 2
        counts[name.strip()] = int(value)
    clips: dict[str, float] = {}
    for item in args.clip:
        name, _, value = item.partition('=')
        try:
            clips[name.strip()] = float(value)
        except ValueError:
            console.error(f'--clip is TABLE.COLUMN=MAX, as in orders.amount=500; got {item!r}')
            return 2
        if not 0 < clips[name.strip()] < float('inf'):
            console.error(
                f'--clip is a finite number above 0 for the largest value a row holds; got {item!r}'
            )
            return 2
    if args.epsilon is not None and not args.like_warehouse:
        console.error('--epsilon adds noise to what --like-warehouse reads; add --like-warehouse')
        return 2
    if args.clip and args.epsilon is None:
        console.error('--clip bounds the sums read under --epsilon; add --epsilon')
        return 2
    try:
        with console.progress('Making the twin'):
            result = project.twin(
                targets=args.target,
                out=args.out,
                fmt=args.format,
                rows=args.rows,
                row_counts=counts,
                seed=args.seed,
                run=args.run,
                tolerance=args.tolerance,
                like_warehouse=args.like_warehouse or False,
                epsilon=args.epsilon,
                clips=clips,
                start=args.start,
                days=args.days,
                overwrite=args.force,
                progress=logging.getLogger('konstruct.twin').info,
            )
    except QueryError as error:
        console.error(str(error))
        return 2
    _emit(console, result, args.json)
    return 1 if result.failed or not all(t.met for t in result.targets) else 0


def cmd_simulate(args: argparse.Namespace, console: Console) -> int:
    from konstruct.analysis.query import QueryError

    project = _ready(_project(args), args, console)
    counts: dict[str, int] = {}
    for item in args.table_rows:
        name, _, value = item.partition('=')
        if not value.isdigit() or int(value) < 1:
            console.error(f'--table-rows is TABLE=N with N at least 1, as in orders=5000; got {item!r}')
            return 2
        counts[name.strip()] = int(value)
    clips: dict[str, float] = {}
    for item in args.clip:
        name, _, value = item.partition('=')
        try:
            clips[name.strip()] = float(value)
        except ValueError:
            console.error(f'--clip is TABLE.COLUMN=MAX, as in orders.amount=500; got {item!r}')
            return 2
    if args.epsilon is not None and not args.like_warehouse:
        console.error('--epsilon adds noise to what --like-warehouse reads; add --like-warehouse')
        return 2
    if args.clip and args.epsilon is None:
        console.error('--clip bounds the sums read under --epsilon; add --epsilon')
        return 2
    if args.twin and (args.like_warehouse or args.target or args.rows != 1000 or counts):
        console.error(
            '--twin is a twin already made; --target, --rows, --table-rows and --like-warehouse shape a new one'
        )
        return 2
    try:
        with console.progress('Simulating'):
            result = project.simulate(
                args.intervention,
                twin=args.twin,
                metrics=args.metric,
                runs=args.runs,
                targets=args.target,
                out=args.out,
                seed=args.seed,
                rows=args.rows,
                row_counts=counts,
                like_warehouse=args.like_warehouse or False,
                epsilon=args.epsilon,
                clips=clips,
                tolerance=args.tolerance,
                start=args.start,
                days=args.days,
                progress=logging.getLogger('konstruct.simulate').info,
            )
    except QueryError as error:
        console.error(str(error))
        return 2
    _emit(console, result, args.json)
    return 1 if result.findings else 0


def _patch_target(target: str, root: Path) -> tuple[Path | None, str | None]:
    """Where ``--patch`` writes, or why it cannot: the directory must exist, be one the owner may
    write to and be outside the project, so that the next heal does not read the patch. Nothing is
    created or removed."""
    path = Path(target).expanduser()
    try:
        parent = path.parent.resolve(strict=True)
        parent.relative_to(root.resolve())
        return (
            None,
            f'{target} is inside the project; give a path outside it, so the next heal does not read it',
        )
    except FileNotFoundError:
        return None, f'the directory of {target} does not exist'
    except ValueError:
        pass
    if not os.access(parent, os.W_OK | os.X_OK):
        return None, f'{target} cannot be written: the directory is not writable'
    if (parent / path.name).is_dir():
        return None, f'{target} is a directory'
    return parent / path.name, None


def _write_patch(path: Path, diff: str) -> str | None:
    """Puts ``diff`` at ``path`` as a file only its owner reads, in place of whatever a link or an
    earlier heal left there (a link is replaced, never followed), or removes that file when there is
    no patch. It is written beside the target and renamed over it, so that a failure leaves what was
    there. Gives why it cannot, or None."""
    temporary: Path | None = None
    try:
        if not diff:
            if path.is_symlink() or path.exists():
                path.unlink()
            return None
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0)
        temporary = path.with_name(f'.{path.name}.{os.getpid()}.tmp')
        with os.fdopen(os.open(temporary, flags, 0o600), 'w', encoding='utf-8') as handle:
            handle.write(diff)
        temporary.replace(path)
        temporary = None
    except OSError as error:
        return f'{path} cannot be written: {error.strerror or error}'
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return None


def cmd_heal(args: argparse.Namespace, console: Console) -> int:
    from konstruct.analysis.query import QueryError

    project = _ready(_project(args), args, console)
    patch_path: Path | None = None
    if args.patch:
        # Before the work: a path that cannot be written is told at once, and nothing is touched.
        patch_path, refusal = _patch_target(args.patch, project.root)
        if refusal is not None:
            console.error(refusal)
            return 2
    try:
        with console.progress('Healing'):
            result = project.heal(
                args.change,
                runs=args.runs,
                seed=args.seed,
                rows=args.rows,
                out=args.out,
                progress=logging.getLogger('konstruct.heal').info,
            )
    except QueryError as error:
        console.error(str(error))
        return 2
    except Exception as error:  # a failure of the twin's database is a message, not a traceback
        console.error(
            f'the heal could not run: {type(error).__name__}: {str(error).strip().splitlines()[0] if str(error).strip() else ""}'
        )
        return 2
    if patch_path is not None:
        failure = _write_patch(patch_path, result.diff)
        if failure is not None:
            console.error(failure)
            return 2
    _emit(console, result, args.json)
    if args.patch and not args.json:
        if result.diff:
            console.print(f'\nWrote the patch to {args.patch}; apply it with `git apply {args.patch}`.')
        else:
            console.print(f'\nNo patch written to {args.patch}: nothing was proved.')
    # A statement that was refused is a change nothing was proved for: the same status as a change
    # that cannot be run.
    if result.refused:
        return 2
    return 0 if result.proved else 1


def cmd_history(args: argparse.Namespace, console: Console) -> int:
    project = _ready(_project(args), args, console)
    _emit(console, project.history(args.ref, limit=args.limit), args.json)
    return 0


def cmd_explain(args: argparse.Namespace, console: Console) -> int:
    project = _ready(_project(args), args, console)
    result = project.explain(args.ref)
    if not args.english:
        _emit(console, result, args.json)
        return 0
    english = project.english(args.ref)
    if args.json:
        console.print(json.dumps({**document(result), 'english': english.to_dict()}, indent=2))
    else:
        from konstruct.interfaces.render import english_section, show

        console.print(result.text(console.ui) + '\n\n' + show(english_section, english, console.ui))
    return 0


def cmd_redefine(args: argparse.Namespace, console: Console) -> int:
    from konstruct.analysis.redefine import RedefineError

    if (args.where is None) == (args.formula is None):
        raise UsageError('give the new meaning as --where or as --formula, one of the two')
    project = _ready(_project(args), args, console)
    with console.progress(f'Redefining {args.term} in every tool and proving it'):
        result = project.redefine(args.term, where=args.where, formula=args.formula)
    # A patch is a promise that the edits compute the new definition: only a proved one is written.
    if args.patch and result.proved:
        Path(args.patch).write_text(result.diff, encoding='utf-8')
    _emit(console, result, args.json)
    if args.patch and not args.json:
        if result.proved:
            console.print(f'\nWrote the patch to {args.patch}; apply it with `git apply {args.patch}`.')
        else:
            console.print(f'\nNo patch written to {args.patch}: the certificate is not proved.')
    if args.apply:
        if not result.proved:
            console.error('not applied: the certificate is not proved')
            return 1
        try:
            written = result.apply()
        except RedefineError as error:
            console.error(str(error))
            return 1
        if not args.json:
            console.print(f'\nWrote {len(written)} file(s): ' + ', '.join(written))
    return 0 if result.proved else 1


def _claude_options(command: argparse.ArgumentParser, what: str) -> None:
    from konstruct.interfaces.claude import DEFAULT_EFFORT, DEFAULT_MODEL, EFFORTS, Limits

    limits = Limits()
    command.add_argument(
        '--model', default=DEFAULT_MODEL, metavar='MODEL', help='the Claude model (default: %(default)s)'
    )
    command.add_argument(
        '--effort',
        default=DEFAULT_EFFORT,
        choices=EFFORTS,
        help='how much the model thinks (default: %(default)s)',
    )
    command.add_argument(
        '--rounds',
        type=int,
        default=limits.rounds,
        metavar='N',
        help=f'times {what} the checks refused goes back to the model (default: %(default)s)',
    )
    command.add_argument(
        '--max-requests',
        type=int,
        default=limits.requests,
        metavar='N',
        help='requests to the model (default: %(default)s)',
    )
    command.add_argument(
        '--max-tool-calls',
        type=int,
        default=limits.tool_calls,
        metavar='N',
        help='tool calls (default: %(default)s)',
    )
    command.add_argument(
        '--max-tokens',
        type=int,
        default=limits.tokens,
        metavar='N',
        help='tokens, all requests together (default: %(default)s)',
    )
    command.add_argument(
        '--timeout',
        type=float,
        default=limits.seconds,
        metavar='SECONDS',
        help='time for the whole run (default: %(default)s)',
    )
    command.add_argument(
        '--no-fallback',
        action='store_true',
        help='do not let the API answer a request the model declines with its fallback model',
    )


def _limits(args: argparse.Namespace) -> Any:
    from konstruct.interfaces.claude import Limits

    if args.rounds < 0:
        raise UsageError('--rounds must be at least 0')
    for name in ('max_requests', 'max_tool_calls', 'max_tokens', 'timeout'):
        if getattr(args, name) <= 0:
            raise UsageError(f'--{name.replace("_", "-")} must be positive')
    return Limits(
        requests=args.max_requests,
        tool_calls=args.max_tool_calls,
        tokens=args.max_tokens,
        seconds=args.timeout,
        rounds=args.rounds,
    )


def cmd_ask(args: argparse.Namespace, console: Console) -> int:
    from konstruct.interfaces.claude import ClaudeError, ClaudeUnavailable

    limits = _limits(args)
    project = _ready(_project(args), args, console)
    try:
        with console.progress('Asking Claude; Konstruct computes and checks every number'):
            answer = project.ask(
                args.question,
                model=args.model,
                effort=args.effort,
                limits=limits,
                warehouse=args.warehouse,
                fallback=not args.no_fallback,
            )
    except ClaudeUnavailable as error:
        console.error(str(error))
        return 2
    except ClaudeError as error:
        console.error(str(error))
        return 1
    if args.json:
        console.print(json.dumps(answer.to_dict(), indent=2, default=str))
    else:
        console.print(answer.text(receipt=not args.no_receipt))
    return 0 if answer.verified else 1


def cmd_agent(args: argparse.Namespace, console: Console) -> int:
    from konstruct.interfaces.claude import ClaudeError, ClaudeUnavailable

    limits = _limits(args)
    project = _ready(_project(args), args, console)
    try:
        with console.progress('Claude is making the change in a copy; Konstruct verifies it'):
            change = project.agent(
                args.task,
                model=args.model,
                effort=args.effort,
                limits=limits,
                fallback=not args.no_fallback,
                intend=args.intend,
            )
    except ClaudeUnavailable as error:
        console.error(str(error))
        return 2
    except ClaudeError as error:
        console.error(str(error))
        return 1
    if args.patch and change.passed:
        Path(args.patch).write_text(change.patch, encoding='utf-8')
    if args.json:
        console.print(json.dumps(change.to_dict(), indent=2, default=str))
    else:
        console.print(change.text())
        if change.passed:
            console.print('\n' + change.description())
        if args.patch:
            console.print(
                f'\nWrote the patch to {args.patch}.'
                if change.passed
                else f'\nNo patch written to {args.patch}.'
            )
    if args.apply:
        if not change.passed:
            console.error('not applied: the change did not pass')
            return 1
        written = change.apply()
        if not args.json:
            console.print(f'\nWrote {len(written)} file(s), uncommitted: ' + ', '.join(written))
    return 0 if change.passed else 1


def _budget(args: argparse.Namespace) -> Any:
    from konstruct.interfaces.crew_bus import Budget

    if args.rounds < 0:
        raise UsageError('--rounds must be at least 0')
    for name in (
        'max_requests',
        'max_tool_calls',
        'max_tokens',
        'max_dollars',
        'timeout',
        'max_files',
        'max_delegations',
    ):
        if getattr(args, name) <= 0:
            raise UsageError(f'--{name.replace("_", "-")} must be positive')
    return Budget(
        requests=args.max_requests,
        tool_calls=args.max_tool_calls,
        tokens=args.max_tokens,
        dollars=args.max_dollars,
        seconds=args.timeout,
        files=args.max_files,
        delegations=args.max_delegations,
        rounds=args.rounds,
    )


def cmd_crew(args: argparse.Namespace, console: Console) -> int:
    from konstruct.analysis.query import QueryError
    from konstruct.interfaces.claude import ClaudeError, ClaudeUnavailable
    from konstruct.interfaces.crew import crew_memory, replayed

    if args.action == 'memory':
        project = _ready(_project(args), args, console)
        found = crew_memory(project, args.text or '', statuses=args.status or None, limit=args.limit)
        if args.json:
            console.print(json.dumps(found, indent=2, default=str))
            return 0
        counts = ', '.join(f'{n} {k}' for k, n in sorted(found['counts'].items())) or 'empty'
        console.print(f'Memory: {counts}.')
        for item in found['items']:
            console.print(f'\n{item["id"][:8]} {item["kind"]}, {item["status"]}: {item["summary"]}')
            for why in item.get('why_stale') or []:
                console.print(f'  changed: {why}')
        return 0
    budget = _budget(args)
    project = _ready(_project(args), args, console)
    client = None
    if getattr(args, 'replay', None):
        try:
            client = replayed(Path(args.replay))
        except (OSError, ValueError, QueryError) as error:
            console.error(f'cannot replay {args.replay}: {error}')
            return 2
    try:
        if args.action == 'ask':
            with console.progress(
                'The crew is working; Konstruct computes every number and the Auditor checks every claim'
            ):
                run = project.crew_ask(
                    args.question,
                    client=client,
                    model=args.model,
                    effort=args.effort,
                    budget=budget,
                    warehouse=args.warehouse,
                    fallback=not args.no_fallback,
                    intend=args.intend,
                )
            if args.json:
                console.print(json.dumps(run.to_dict(), indent=2, default=str))
            else:
                console.print(run.text())
            return 0 if run.status == 'briefed' and all(c.status == 'passed' for c in run.briefing) else 1
        if args.interval <= 0 or args.max_events <= 0:
            raise UsageError('--interval and --max-events must be positive')
        watch = project.crew_watch(
            client=client,
            model=args.model,
            effort=args.effort,
            budget=budget,
            warehouse=args.warehouse,
            fallback=not args.no_fallback,
            once=args.once,
            interval=args.interval,
            max_events=args.max_events,
            progress=console.info,
        )
    except ClaudeUnavailable as error:
        console.error(str(error))
        return 2
    except ClaudeError as error:
        console.error(str(error))
        return 1
    if args.json:
        console.print(json.dumps(watch.to_dict(), indent=2, default=str))
    else:
        console.print(
            f'{watch.passes} pass(es), {len(watch.events)} event(s), {len(watch.runs)} run(s): {watch.reason}.'
        )
        for run in watch.runs:
            console.print(f'- {run.status}: {run.reason or run.request.splitlines()[0]}')
    return 0


def cmd_release_notes(args: argparse.Namespace, console: Console) -> int:
    # The notes read each version from git, so changed inputs since the build do not matter.
    project = _ready(_project(args), args, console, warn_stale=False)
    with console.progress(f'Reading the changes since {args.since or "the latest tag"}'):
        result = project.release_notes(args.since, until=args.until, limit=args.limit)
    _notes(console, result, args)
    return 0


def cmd_timeline(args: argparse.Namespace, console: Console) -> int:
    # Each commit's world is built from its own files, so changed inputs since the build do not matter.
    project = _ready(_project(args), args, console, warn_stale=False)
    with console.progress(f'Building the world at each commit since {args.since or "the first"}'):
        result = project.timeline(args.since, until=args.until, paths=args.file or (), limit=args.limit)
    _notes(console, result, args)
    return 0


def cmd_whymoved(args: argparse.Namespace, console: Console) -> int:
    from konstruct.analysis.query import QueryError

    if args.base and args.to:
        console.error(
            '--base compares two definitions on the same data: give --from to limit it to a period, not --to'
        )
        return 2
    if not args.base and not (args.from_ and args.to):
        console.error('give both periods with --from and --to, or a commit to compare with --base')
        return 2
    project = _ready(_project(args), args, console, warn_stale=False)
    try:
        with console.progress(f'Tracing why {args.metric} moved'):
            result = project.whymoved(
                args.metric,
                args.from_,
                args.to,
                warehouse=args.warehouse,
                time=args.time,
                agg=args.agg,
                base=args.base,
                segments=args.segments,
                depth=args.depth,
                budget=args.budget,
                max_rows=args.rows,
            )
    except QueryError as error:
        console.error(str(error))
        return 1
    _emit(console, result, args.json)
    return 0


def _notes(console: Console, result: ReleaseNotes | Timeline, args: argparse.Namespace) -> None:
    if getattr(args, 'json_file', None):
        Path(args.json_file).write_text(json.dumps(document(result), indent=2) + '\n', encoding='utf-8')
    if args.format == 'markdown':
        console.print(result.markdown().rstrip())
    else:
        _emit(console, result, args.json or args.format == 'json')


def _singular(kind: str) -> str:
    kind = kind.lower()
    return kind[:-1] if kind.endswith('s') and kind[:-1] in NODE_KINDS else kind


def cmd_list(args: argparse.Namespace, console: Console) -> int:
    kinds = [_singular(k) for k in args.kinds]
    unknown = [k for k in kinds if k not in NODE_KINDS]
    if unknown:
        console.error(f'unknown kind {unknown[0]!r}; choose from {", ".join(NODE_KINDS)}')
        return 2
    project = _ready(_project(args), args, console)
    _emit(console, project.list(kinds or None), args.json)
    return 0


def cmd_query(args: argparse.Namespace, console: Console) -> int:
    project = _ready(_project(args), args, console)
    _emit(console, project.query(' '.join(args.question), depth=args.depth), args.json)
    return 0


def cmd_verify(args: argparse.Namespace, console: Console) -> int:
    if args.conflicts:
        others = [f'--{m}' for m in ('mutate', 'why', 'effect', 'laws') if getattr(args, m)]
        if others:
            console.error(f'--conflicts and {" and ".join(others)} are separate modes of verify; give one')
            return 2
    # --mutate with --why runs the mutation tests, as it always has; --effect is new, so it refuses both.
    others = [f'--{m}' for m in ('mutate', 'why') if getattr(args, m)]
    if args.effect and others:
        console.error(f'--effect and {" and ".join(others)} are separate modes of verify; give one')
        return 2
    if args.format != 'text' and not args.effect:
        console.error('--format picks how --effect prints the release notes; add --effect, or use --json')
        return 2
    for given, what in (
        (args.base, '--base picks the change --effect reviews'),
        (args.seeds, '--seeds is the data --effect runs on'),
        (args.synthesise, '--synthesise makes the data --effect runs on'),
        (args.json_file, '--json-file keeps what --effect prints'),
        (args.comment, '--comment writes what --effect finds as a pull request comment'),
        (
            args.gate or args.summary_url,
            '--gate and --summary-url say what goes in the comment --effect writes',
        ),
    ):
        if given and not args.effect:
            console.error(f'{what}; add --effect')
            return 2
    if args.base and (args.timeline or args.since or args.until or args.model):
        other = next(f'--{o}' for o in ('timeline', 'since', 'until', 'model') if getattr(args, o))
        console.error(f'--base reviews one change from its base, and {other} reads the commits; give one')
        return 2
    if args.seeds and not args.base:
        console.error('--seeds runs the change a pull request makes; add --base')
        return 2
    if args.seeds and args.warehouse:
        console.error('--seeds and --warehouse both say what to run on; give one')
        return 2
    if args.synthesise and not args.base:
        console.error('--synthesise runs the change a pull request makes; add --base')
        return 2
    if args.synthesise and (args.seeds or args.warehouse):
        other = '--seeds' if args.seeds else '--warehouse'
        console.error(f'--synthesise and {other} both say what to run on; give one')
        return 2
    if args.laws and (args.mutate or args.why or args.effect):
        other = '--mutate' if args.mutate else '--why' if args.why else '--effect'
        console.error(f'--laws and {other} are separate modes of verify; give one at a time')
        return 2
    if not args.laws and (args.propose or args.tolerance is not None):
        console.error(f'{"--propose" if args.propose else "--tolerance"} is for the data laws; add --laws')
        return 2
    if args.laws and args.model:
        console.error('--model does not apply to --laws: a law follows its total through every model')
        return 2
    project = _ready(_project(args), args, console)
    if args.mutate:
        return _mutate(project, args, console)
    if args.conflicts:
        return _conflicts(project, args, console)
    if args.why:
        return _why(project, args, console)
    if args.effect:
        return _effect(project, args, console)
    if args.timeline:
        console.error('--timeline picks how --effect reads the changes; add --effect')
        return 2
    if args.since or args.until:
        console.error('--since and --until pick the commits for --effect; add --effect')
        return 2
    if args.laws:
        return _laws(project, args, console)
    if args.where:
        console.error('--where picks the row for --why; give the column with --why COLUMN')
        return 2
    if not args.json:
        console.info(
            'perturbing inputs and rerunning models; this reads the warehouse but never writes to it'
        )
    with console.progress('Verifying the lineage against the data'):
        result = project.verify(
            warehouse=args.warehouse,
            seed=args.seed,
            max_rows=args.rows or 10000,
            models=args.model,
            ontology=not args.no_ontology,
        )
    _emit(console, result, args.json)
    if not args.json:
        wrote = Text(
            (f'Wrote VERIFY.md and verify.json to {_relative(project.out_dir)}; ', 'dim'),
            ('graph.json now marks confirmed edges.', 'dim'),
        )
        console.print('\n' + console.ui.line(wrote))
    if not result.checked:
        return 1
    return 1 if args.strict and result.totals()['unexplained'] else 0


def _mutate(project: Project, args: argparse.Namespace, console: Console) -> int:
    """`verify --mutate`: mutation test the dbt tests of each model."""
    operators = [o.strip() for o in args.operators.split(',') if o.strip()] if args.operators else None
    if not args.json:
        console.info(
            'running mutants of each model and its dbt tests; this reads the warehouse but never writes to it'
        )
    with console.progress('Mutation testing the dbt tests'):
        result = project.mutate(
            warehouse=args.warehouse,
            seed=args.seed,
            max_rows=_rows(args, 1000),
            max_mutants=args.max_mutants,
            operators=operators,
            models=args.model,
            suggest=not args.no_suggest,
        )
    _emit(console, result, args.json)
    if args.markdown:
        Path(args.markdown).write_text(result.markdown(), encoding='utf-8')
    if not args.json:
        wrote = f'Wrote MUTATION.md and mutation.json to {_relative(project.out_dir)}'
        extra = f', and the report to {args.markdown}' if args.markdown else ''
        console.print('\n' + console.ui.line(Text((f'{wrote}{extra}.', 'dim'))))
    return 0 if result.checked else 1


def _conflicts(project: Project, args: argparse.Namespace, console: Console) -> int:
    """`verify --conflicts`: each conflicting pair run on the same rows."""
    if not args.json:
        console.info(
            'running both sides of each conflicting pair; this reads the warehouse but never writes to it'
        )
    with console.progress('Running the conflicting definitions on the data'):
        result = project.verify_conflicts(
            warehouse=args.warehouse,
            limit=args.limit,
            max_rows=_rows(args, 1_000_000),
            models=args.model,
            every=args.all,
        )
    _emit(console, result, args.json)
    if not args.json:
        wrote = f'Wrote conflict_data.json to {_relative(project.out_dir)}.'
        console.print('\n' + console.ui.line(Text((wrote, 'dim'))))
    return 1 if args.strict and result.counts()['disagree'] else 0


def _why(project: Project, args: argparse.Namespace, console: Console) -> int:
    """`verify --why`: the source rows behind one value."""
    from konstruct.analysis.why import parse_where

    where = parse_where(args.where or [])
    with console.progress(f'Tracing the rows behind {args.why}'):
        result = project.why(
            args.why, where, warehouse=args.warehouse, limit=args.limit, max_rows=_rows(args, 1_000_000)
        )
    _emit(console, result, args.json)
    return 0


def _effect(project: Project, args: argparse.Namespace, console: Console) -> int:
    """`verify --effect`: the release notes, with each change run before and after on today's data."""
    if not args.json:
        console.info(
            'making small source tables and running each changed model as it was before and after on them; '
            'no warehouse is read'
            if args.synthesise
            else 'running each changed model as it was before and after; this reads the warehouse but never '
            'writes to it'
        )
    if args.base:
        from konstruct.analysis.diff import DiffError

        data = (
            "the project's seeds"
            if args.seeds
            else 'the smallest data that shows each change'
            if args.synthesise
            else "today's data"
        )
        try:
            with console.progress(f'Running the change from {args.base} on {data}'):
                reviewed = project.review_effect(
                    args.base,
                    warehouse=args.warehouse,
                    seeds=args.seeds,
                    synthesise=args.synthesise,
                    max_rows=_rows(args, 1_000_000),
                )
        except DiffError as error:
            console.error(str(error))
            return 1
        _reviewed(console, reviewed, args)
        return 0
    if args.timeline:
        with console.progress(
            f"Running each metric's changes since {args.since or 'the first commit'} on today's data"
        ):
            timeline = project.timeline_effect(
                args.since, until=args.until, warehouse=args.warehouse, max_rows=_rows(args, 1_000_000)
            )
        _notes(console, timeline, args)
        return 0
    with console.progress(f"Running the changes since {args.since or 'the latest tag'} on today's data"):
        result = project.effect(
            args.since,
            until=args.until,
            warehouse=args.warehouse,
            models=args.model,
            max_rows=_rows(args, 1_000_000),
        )
    _notes(console, result, args)
    return 0


def _laws(project: Project, args: argparse.Namespace, console: Console) -> int:
    """`verify --laws`: propose the data laws from the SQL and check them against the data."""
    confirm = not args.propose
    if confirm and not args.json:
        console.info(
            'comparing totals and probing additivity; this reads the warehouse but never writes to it'
        )
    with console.progress('Checking the data laws' if confirm else 'Proposing the data laws'):
        result = project.laws(
            confirm=confirm, warehouse=args.warehouse, tolerance=args.tolerance, max_rows=_rows(args, 10000)
        )
    _emit(console, result, args.json)
    if confirm and not args.json:
        console.print(
            '\n' + console.ui.line(Text((f'Wrote laws.json to {_relative(project.out_dir)}.', 'dim')))
        )
    return 1 if args.strict and result.totals()['broken'] else 0


def cmd_lock(args: argparse.Namespace, console: Console) -> int:
    if args.check and (args.reads or args.update is not None or args.no_write):
        console.error(
            '--check compares the lockfile with the build; it takes no names, --update or --no-write'
        )
        return 2
    if not args.check and (args.format == 'markdown' or args.no_history):
        console.error(
            f'{"--format markdown" if args.format == "markdown" else "--no-history"} is for --check'
        )
        return 2
    project = _ready(_project(args), args, console)
    if args.check:
        with console.progress('Checking the pinned upstream columns'):
            result = project.check_lock(history=not args.no_history)
        if args.format == 'markdown':
            console.print(result.markdown().rstrip())
        else:
            _emit(console, result, args.json or args.format == 'json')
        return 0 if result.passed else 1
    update: bool | list[str] = (args.update or True) if args.update is not None else False
    with console.progress('Pinning the upstream columns'):
        written = project.lock(args.reads or None, update=update, write=not args.no_write)
    _emit(console, written, args.json or args.format == 'json')
    return 0


def cmd_gate(args: argparse.Namespace, console: Console) -> int:
    from konstruct.analysis.diff import DiffError

    project = _project(args)
    options: dict[str, Any] = {
        'run_dbt': False if args.no_dbt else None,
        'warehouses': not args.no_warehouse,
        'vars': args.vars,
    }
    update = not args.no_update
    try:
        with console.progress(f'Checking the change against {args.base or "the merge base with main"}'):
            if not project.has_graph():
                # One build, with the gate's options, rather than a default build and then an update.
                project.build(**options)
                update = False
            result = project.gate(
                base=args.base,
                update=update,
                measure_conflicts_only=args.measure_conflicts_only,
                only_new=args.only_new,
                name_only_listed=args.name_only_listed,
                **options,
            )
    except DiffError as error:
        console.error(str(error))
        return 1
    if args.json_file:
        Path(args.json_file).write_text(json.dumps(document(result), indent=2) + '\n', encoding='utf-8')
    if args.format == 'json' or args.json:
        console.print(json.dumps(document(result), indent=2))
    elif args.format == 'markdown':
        console.print(result.markdown().rstrip())
    else:
        console.print(result.text(console.ui))
    return 0 if result.passed else 1


def cmd_diff(args: argparse.Namespace, console: Console) -> int:
    from konstruct.analysis.diff import DiffError

    # Changed inputs are what diff is about: it reads the current SQL itself, so no stale warning.
    project = _project(args)
    if args.dialect:
        # Both sides are read in the dialect the graph is built in.
        _rebuild(project, console, dialect=args.dialect)
    project = _ready(project, args, console, warn_stale=False)
    try:
        with console.progress(f'Comparing with {args.base or "the merge base with main"}'):
            result = project.diff(base=args.base, head=args.head)
    except DiffError as error:
        console.error(str(error))
        return 1
    if args.json_file:
        Path(args.json_file).write_text(json.dumps(document(result), indent=2) + '\n', encoding='utf-8')
    if args.format == 'json' or args.json:
        console.print(json.dumps(document(result), indent=2))
    elif args.format == 'markdown':
        console.print(result.markdown().rstrip())
    elif args.format == 'selector':
        console.print(result.selection.selector)
    else:
        console.print(result.text(console.ui))
    if args.fail_on_breaking and result.unread_at_head and not result.breaking:
        names = ', '.join(r.path for r in result.unread_at_head)
        console.error(f'could not read {names} at the head, so whether it breaks anything is not known')
    if args.fail_on_breaking and result.unread_at_both:
        names = ', '.join(r.path for r in result.unread_at_both)
        them = 'it is' if len(result.unread_at_both) == 1 else 'they are'
        console.warn(
            f'could not read {names} at the base or the head, so {them} not checked for breaking changes'
        )
    return 1 if args.fail_on_breaking and (result.breaking or result.unread_at_head) else 0


def cmd_review(args: argparse.Namespace, console: Console) -> int:
    from konstruct.analysis.diff import DiffError

    if (args.gate or args.summary_url) and not args.comment:
        console.error('--gate and --summary-url say what goes in the pull request comment; add --comment')
        return 2
    if args.pull_request:
        return _review_pull_request(args, console)
    for given, option in (
        (args.project_dir, '--project-dir'),
        (args.max_size is not None, '--max-size'),
        (args.timeout is not None, '--timeout'),
        (args.no_packages, '--no-packages'),
    ):
        if given:
            console.error(f'{option} is for a pull request on GitHub; give its URL')
            return 2
    # Each side's meaning is built from its own files, so changed inputs since the build do not matter.
    project = _project(args)
    if args.vars or args.dialect or ((args.no_dbt or args.no_warehouse) and not project.has_graph()):
        # Both sides are read with the vars and in the dialect the graph is built with.
        _rebuild(
            project,
            console,
            vars=args.vars,
            dialect=args.dialect,
            run_dbt=False if args.no_dbt else None,
            warehouses=not args.no_warehouse,
        )
    project = _ready(project, args, console, warn_stale=False)
    try:
        with console.progress(f'Comparing the meaning with {args.base or "the merge base with main"}'):
            result = project.review(base=args.base, head=args.head)
    except DiffError as error:
        console.error(str(error))
        return 1
    _reviewed(console, result, args)
    return 0


def _rebuild(project: Project, console: Console, **options: Any) -> None:
    """Build the graph again, as a comparison reads both sides with what it is built with."""
    if not project.has_graph():
        console.info(f'no graph yet; building {project.path}')
    with console.progress(f'Building {project.path}'):
        project.build(update=True, **options)


def _review_pull_request(args: argparse.Namespace, console: Console) -> int:
    """`review URL`: the pull request fetched into a temporary clone and reviewed there, untrusted."""
    from konstruct.analysis.diff import DiffError
    from konstruct.analysis.review import review
    from konstruct.engine.config import load_config
    from konstruct.inputs import packages
    from konstruct.interfaces import github, pull_request

    pull = pull_request.parse(args.pull_request)
    if pull is None:
        console.error(
            f'{args.pull_request} is not a pull request; give https://github.com/OWNER/REPO/pull/N or OWNER/REPO#N'
        )
        return 2
    given = [
        option
        for value, option in (
            (args.base, '--base'),
            (args.head, '--head'),
            (args.project != '.', '-C'),
            (args.trust_config, '--trust-config'),
        )
        if value
    ]
    if given:
        console.error(
            f'{pull.name} names its own repository, base and head, and is never trusted; '
            f'drop {" and ".join(given)}'
        )
        return 2
    for value, option in ((args.max_size, '--max-size'), (args.timeout, '--timeout')):
        if value is not None and value <= 0:
            console.error(f'{option} must be more than 0')
            return 2
    timeout = args.timeout or pull_request.TIMEOUT
    try:
        with (
            # The time allowed covers the build and the review too, as for `build OWNER/REPO`.
            github.time_limit(timeout, pull.name),
            console.progress(f'Fetching {pull.name}'),
            pull_request.fetch(
                pull,
                project=args.project_dir,
                max_size=args.max_size or pull_request.MAX_SIZE,
                timeout=timeout,
            ) as fetched,
            # The packages the build fetches are kept until the review has rendered both sides.
            packages.held() as held,
        ):
            for note in fetched.notes:
                console.warn(note)
            for other in fetched.others:
                console.info(f'{pull.name} also changes SQL in {other}; review it with --project-dir {other}')
            # The repository's own connections, paths and plugins are never used, and dbt never runs.
            project = Project(fetched.root, plugins=False)
            config = load_config(fetched.root, trusted=False)
            # As for `build OWNER/REPO`, the machine's own dbt settings do not choose the dialect.
            config.user_settings = False
            with console.progress(f'Building {fetched.project} at {fetched.head[:7]}'):
                project.build(
                    run_dbt=False,
                    warehouses=False,
                    packages=not args.no_packages,
                    config=config,
                    vars=args.vars,
                    dialect=args.dialect,
                )
            with console.progress(f'Comparing the meaning with {fetched.base[:7]}'):
                result = review(
                    project.graph,
                    project.root,
                    base=fetched.base,
                    head=fetched.head,
                    cache=False,
                    packages={root: found.packages for root, found in held.fetched.items()},
                    user_settings=False,
                )
            _reviewed(console, result, args)
    except (pull_request.FetchError, DiffError) as error:
        console.error(str(error))
        return 1
    return 0


def _dialect_option(parser: argparse.ArgumentParser, more: str = '') -> None:
    """``--dialect``, which means the same to each command that builds the graph."""
    parser.add_argument(
        '--dialect',
        help='SQL dialect for sqlglot, and the dbt adapter models are rendered for where no profile names '
        'one (default: the dbt adapter, then the warehouse, then the dbt profile, then the adapter the '
        f"repository's files name){more}",
    )


def _comment_options(parser: argparse.ArgumentParser | argparse._ArgumentGroup, effect: bool = False) -> None:
    """The options that write the pull request comment, as the GitHub Action posts it."""
    prefix, given = (
        ('with --effect: ', 'with --effect and --comment: ') if effect else ('', 'with --comment: ')
    )
    parser.add_argument(
        '--comment',
        metavar='FILE',
        help=f'{prefix}also write the pull request comment to FILE: the markdown within 10,000 characters',
    )
    parser.add_argument(
        '--gate',
        metavar='FILE',
        help=f"{given}the gate's result, as `konstruct gate --json-file` wrote it, after the review",
    )
    parser.add_argument(
        '--summary-url',
        metavar='URL',
        help=f'{given}where the whole review is, which the comment links when it is cut',
    )


def _reviewed(console: Console, result: Review, args: argparse.Namespace) -> None:
    if args.json_file:
        Path(args.json_file).write_text(json.dumps(document(result), indent=2) + '\n', encoding='utf-8')
    if args.comment:
        from konstruct.analysis.gate import Gate

        gate = Gate.from_dict(json.loads(Path(args.gate).read_text(encoding='utf-8'))) if args.gate else None
        Path(args.comment).write_text(result.comment(gate, more=args.summary_url), encoding='utf-8')
    if args.format == 'markdown':
        console.print(result.markdown().rstrip())
    else:
        _emit(console, result, args.json or args.format == 'json')


def cmd_export(args: argparse.Namespace, console: Console) -> int:
    project = _ready(_project(args), args, console)
    text = project.export(args.format, select=args.select, columns=args.columns, namespace=args.namespace)
    if args.output:
        Path(args.output).write_text(text, encoding='utf-8')
        console.info(f'wrote {args.output}')
    else:
        sys.stdout.write(text)
    return 0


def cmd_open(args: argparse.Namespace, console: Console) -> int:
    project = _ready(_project(args), args, console)
    page = project.out_dir / 'graph.html'
    if not page.is_file():
        console.error(f'no viewer at {page}; run `konstruct build`')
        return 1
    console.print(page.as_uri())
    if not args.print_only:
        import webbrowser

        webbrowser.open(page.as_uri())
    return 0


# Agents


def cmd_receipts(args: argparse.Namespace, console: Console) -> int:
    if args.action == 'show':
        # A receipt is read as it was recorded: no graph is needed, and none is built.
        _emit(console, _project(args).receipts([args.id])[0], args.json)
        return 0
    # check refreshes a graph older than its inputs itself, and says so if told not to.
    project = _ready(_project(args), args, console, warn_stale=args.action == 'issue')
    if args.action == 'issue':
        receipt = project.receipt(args.ref, question=args.question, answer=args.answer)
        _emit(console, receipt, args.json)
        if not args.json:
            where = _relative(project.out_dir / 'receipts')
            console.print('\n' + console.ui.line(Text((f'Recorded in {where}.', 'dim'))))
        return 0
    result = project.check_receipts(args.id, history=not args.no_history, refresh=not args.no_refresh)
    _emit(console, result, args.json)
    return 0 if result.passed else 1


class _StoreGiven(argparse._StoreAction):
    """An option whose default depends on the mode it is used in: setting it records its name in
    ``given``, so a mode with another default (see :func:`_rows`) knows it was not given."""

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: str | Sequence[Any] | None,
        option_string: str | None = None,
    ) -> None:
        super().__call__(parser, namespace, values, option_string)
        namespace.given = {*getattr(namespace, 'given', ()), self.dest}


def _rows(args: argparse.Namespace, default: int) -> int:
    """``verify --rows`` as given, or ``default``, the mode's own."""
    return int(args.rows) if 'rows' in getattr(args, 'given', ()) else default


class _ExtendDefault(argparse._ExtendAction):
    """An ``extend`` option whose values replace its default, rather than add to it, the first
    time it is given."""

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: str | Sequence[Any] | None,
        option_string: str | None = None,
    ) -> None:
        if getattr(namespace, self.dest, None) is self.default:
            setattr(namespace, self.dest, None)
        super().__call__(parser, namespace, values, option_string)


def cmd_prove(args: argparse.Namespace, console: Console) -> int:
    from konstruct.analysis.proofs import ProofError
    from konstruct.analysis.why import parse_where

    if args.open:
        project = _project(args)
        opened = project.open_proof(args.open, args.data, args.output)
        _emit(console, opened, args.json)
        return 0
    if not args.metric:
        raise ProofError(
            'name the metric to prove, such as revenue.total_revenue, or answer a request with --open'
        )
    project = _ready(_project(args), args, console)
    with console.progress(f'Proving {args.metric}'):
        proved = project.prove(
            args.metric,
            parse_where(args.where) if args.where else {},
            as_of=args.as_of,
            sign_key=args.sign_key,
            warehouse=args.warehouse,
            out=args.output,
            max_rows=args.rows,
        )
    _emit(console, proved, args.json)
    return 0


def cmd_audit(args: argparse.Namespace, console: Console) -> int:
    project = _project(args)
    if args.code:
        project = _ready(project, args, console)
    result = project.audit(
        args.proof,
        public_key=args.public_key,
        sample=args.sample,
        method=args.method,
        data=args.data,
        seed=args.seed,
        accept_unchecked=args.accept_unchecked,
        accept=[c for c in (args.accept or '').split(',') if c.strip()],
        key_file=True,
        code=args.code,
    )
    _emit(console, result, args.json)
    return 0 if result.passed else 1


def _pairs(given: Sequence[str] | None, what: str) -> dict[str, str]:
    """``LINE=VALUE`` options as a mapping."""
    found: dict[str, str] = {}
    for item in given or []:
        line, sep, value = item.partition('=')
        if not sep or not line or not value:
            raise UsageError(f'{what} is LINE=VALUE, as cash_receipts=receipt.kh')
        found[line.strip()] = value.strip()
    return found


def cmd_assure(args: argparse.Namespace, console: Console) -> int:
    from konstruct.analysis.assure import AssureError
    from konstruct.interfaces.claude import ClaudeError, ClaudeUnavailable

    if args.action == 'verify':
        try:
            result: Any = _project(args).assure_verify(
                args.audit,
                public_key=args.public_key,
                accept=[c for c in (args.accept or '').split(',') if c.strip()],
                allow_unsigned=args.allow_unsigned,
                key_file=True,
                seed=args.seed,
            )
        except AssureError as error:
            console.error(str(error))
            return 2
        _emit(console, result, args.json)
        # A file that holds but is not pinned to the auditor's key may be anyone's: a script that
        # reads only the exit status must not take it for a checked audit.
        if not result.passed:
            return 1
        return 0 if result.complete or args.allow_unpinned else 3
    if args.action == 'confirm':
        project = (
            _ready(_project(args), args, console, warn_stale=False) if not args.warehouse else _project(args)
        )
        try:
            result = project.assure_confirm(
                args.offer,
                table=args.table,
                key=args.key,
                amount=args.amount,
                output=args.output,
                state=args.state,
                warehouse=args.warehouse,
                min_overlap=args.min_overlap,
            )
        except AssureError as error:
            console.error(str(error))
            return 2
        _emit(console, result, args.json)
        return 0
    receipts = _pairs(args.confirm, '--confirm')
    states = _pairs(args.confirm_state, '--confirm-state')
    totals = _pairs(args.counterparty_total, '--counterparty-total')
    missing = sorted(set(receipts) - set(states))
    if missing:
        raise UsageError(f'--confirm-state names no state for {", ".join(missing)}')
    confirmations = {
        line: {'receipt': receipt, 'state': states[line], 'total': totals.get(line)}
        for line, receipt in receipts.items()
    }
    journal = None
    if args.journal:
        from konstruct.analysis.assure import read_request

        journal = read_request(args.journal)
    project = _ready(_project(args), args, console)
    try:
        with console.progress('Proving the statement lines and running the procedures'):
            result = project.assure_run(
                period=args.period,
                materiality=args.materiality,
                period_end=args.period_end,
                confidence=args.confidence,
                expected=args.expected,
                request=args.request,
                journal=journal,
                confirmations=confirmations,
                seed=args.seed,
                sign_key=args.sign_key,
                out=args.output,
                private=args.private,
                warehouse=args.warehouse,
                model=not args.no_model,
                claude_model=args.model,
                limits=_limits(args),
            )
    except AssureError as error:
        console.error(str(error))
        return 2
    except ClaudeUnavailable as error:
        console.error(str(error))
        return 2
    except ClaudeError as error:
        console.error(str(error))
        return 1
    _emit(console, result, args.json)
    return 0


def cmd_diligence(args: argparse.Namespace, console: Console) -> int:
    from konstruct.analysis import diligence
    from konstruct.analysis.handshake import HandshakeError, Source
    from konstruct.interfaces.claude import ClaudeError, ClaudeUnavailable

    if args.action == 'verify':
        result: Any = diligence.verify(
            args.pack,
            public_key=args.public_key,
            sample=args.sample,
            method=args.method,
            seed=args.seed,
            data=args.data,
            accept=[c for c in (args.accept or '').split(',') if c.strip()],
            allow_unsigned=args.allow_unsigned,
            allow_key_file=True,
        )
        _emit(console, result, args.json)
        return 0 if result.passed else 1
    if args.action == 'open':
        project = _project(args)
        opened = project.diligence_open(args.requests, args.private)
        if args.json:
            console.print(json.dumps([o.to_dict() for o in opened], indent=2))
        else:
            for one in opened:
                console.print(f'Opened {len(one.leaves)} row(s) for {one.request}: {one.openings}')
            console.print('Send the .kopen files back to the counterparty.')
        return 0
    if args.action == 'match':
        try:
            if args.step == 'offer':
                source = Source(args.table, args.column, None, args.file, args.warehouse)
                needs = not (args.file or args.warehouse)
                starter = _ready(_project(args), args, console, warn_stale=False) if needs else None
                result = handshake_start(source, args, starter)
            elif args.step == 'answer':
                source = Source(args.table, args.column, args.sum_column, args.file, args.warehouse)
                needs = not (args.file or args.warehouse)
                answerer = _ready(_project(args), args, console, warn_stale=False) if needs else None
                from konstruct.analysis import handshake

                result = handshake.answer(
                    args.offer,
                    source,
                    output=args.output,
                    key=args.column,
                    state=args.state,
                    no_sum=args.sum_column is None,
                    min_overlap=args.min_overlap,
                    project=answerer,
                )
            else:
                from konstruct.analysis import handshake

                finished = handshake.finish(args.file, state=args.state, receipt=args.output)
                result = (
                    diligence.compare_match(finished, args.pack) if finished.role == 'answerer' else finished
                )
        except HandshakeError as error:
            console.error(str(error))
            return 2 if error.code == 'input' else 1
        _emit(console, result, args.json)
        return 0
    project = _ready(_project(args), args, console)
    try:
        with console.progress('Computing and proving each KPI'):
            result = project.diligence_pack(
                request=args.request,
                as_of=args.as_of,
                periods=args.periods,
                count=args.count,
                sign_key=args.sign_key,
                out=args.output,
                private=args.private,
                warehouse=args.warehouse,
                model=not args.no_model,
                claude_model=args.model,
                limits=_limits(args),
            )
    except ClaudeUnavailable as error:
        console.error(str(error))
        return 2
    except ClaudeError as error:
        console.error(str(error))
        return 1
    _emit(console, result, args.json)
    return 0


def handshake_start(source: Any, args: argparse.Namespace, project: Any) -> Any:
    """The company's offer of its customers, for the counterparty to match against its records."""
    from konstruct.analysis import handshake

    return handshake.start(
        source,
        entity='customer',
        key=args.column,
        output=args.output,
        state=args.state,
        sum=args.sum,
        min_overlap=args.min_overlap,
        pad=args.pad,
        project=project,
    )


def cmd_install(args: argparse.Namespace, console: Console) -> int:
    from konstruct.interfaces.skill import DEFAULT_AGENTS, install

    target = Path(args.target).resolve() if args.target else None
    agents = args.agent or DEFAULT_AGENTS
    for line in install(
        agents=agents, project=target, mcp=args.mcp, force=args.force, brief=not args.no_brief
    ):
        console.print(f'konstruct: {line}')
    return 0


def cmd_hook(args: argparse.Namespace, console: Console) -> int:
    from konstruct.interfaces import hook

    return hook.main(args.event, remind=args.remind)


def cmd_serve(args: argparse.Namespace, console: Console) -> int:
    from konstruct.interfaces.serve import run

    return run(args, console)


def cmd_mcp(args: argparse.Namespace, console: Console) -> int:
    from konstruct.interfaces.mcp_server import serve

    serve(Path(args.project), plugins=not args.no_plugins, prompts=not args.no_prompts)
    return 0


def cmd_plugins(args: argparse.Namespace, console: Console) -> int:
    _emit(console, _project(args).plugins().load_all(), args.json)
    return 0


class _ExportFormats:
    """The export formats, Konstruct's own and those of installed plugins. Installed plugins are
    looked up only for a name that is not Konstruct's, so other commands, and exports in
    Konstruct's own formats, do not read the installed distributions here."""

    def _names(self) -> list[str]:
        from konstruct.plugins.registry import Plugins

        return Plugins.discover().names('exports')

    def __contains__(self, name: object) -> bool:
        return name in BUILTIN_FORMATS or name in self._names()

    def __iter__(self) -> Iterator[str]:
        return iter(self._names())


# Parser

GROUPS = (
    ('Build', ('build', 'status', 'trust', 'init', 'open', 'serve')),
    ('Lineage', ('impact', 'trace', 'path', 'explain', 'history')),
    ('Explore', ('search', 'describe', 'list', 'query', 'export')),
    (
        'Business meaning',
        (
            'define',
            'brief',
            'ontology',
            'entity',
            'metric',
            'benchmark',
            'relate',
            'joins',
            'compile-metric',
            'redefine',
            'conflicts',
            'check-sql',
            'conform',
            'contract',
        ),
    ),
    ('Sensitive data', ('sensitivity', 'erasure')),
    ('Test data', ('twin', 'simulate', 'heal')),
    ('Changes', ('diff', 'review', 'gate', 'release-notes', 'timeline', 'whymoved', 'verify', 'lock')),
    ('Proofs', ('assure', 'diligence', 'prove', 'audit', 'attest')),
    ('Agents', ('ask', 'agent', 'crew', 'install', 'mcp', 'receipts', 'hook')),
    ('Partners', ('handshake', 'pledge')),
    ('Plugins', ('plugins',)),
)
"""The commands in ``konstruct --help``, grouped by what they are for."""

EXAMPLES: dict[str, tuple[tuple[str, str], ...]] = {
    '': (
        ('konstruct build', 'build the graph for the current directory'),
        ('konstruct status', 'what Konstruct finds here; is the graph current?'),
        ('konstruct impact orders.amount', 'what breaks if orders.amount changes'),
        ('konstruct trace customers.lifetime_value', 'where a value comes from'),
        ('konstruct explain customers.lifetime_value', 'its formula, down to source columns'),
        ('konstruct diff --base origin/main', 'what this branch changes and breaks, column by column'),
        ('konstruct gate', 'the check to pass before opening a pull request'),
        ('konstruct install', 'add the Konstruct skills to Claude Code and Cursor'),
    ),
    'build': (
        ('konstruct build', 'build the graph for the current directory'),
        ('konstruct build -u', 'reuse the analyses of unchanged inputs'),
        ('konstruct build --no-dbt --strict', 'never run dbt, and fail on any warning'),
        ('konstruct build https://github.com/OWNER/REPO', "a public repository's dbt project, fetched"),
    ),
    'status': (
        ('konstruct status', 'what Konstruct finds here, and whether the graph is current'),
        ('konstruct status --json', 'the same as JSON'),
    ),
    'trust': (
        ('konstruct trust', 'after reviewing the project: use its connections, run its dbt'),
        ('konstruct trust --revoke', 'stop trusting it'),
        ('konstruct build --trust-config', 'trust it for one command, in CI on a reviewed branch'),
    ),
    'init': (
        ('konstruct init', 'write konstruct.toml from what discovery finds'),
        ('konstruct init --stdout', 'print it instead'),
    ),
    'impact': (
        ('konstruct impact orders.amount', 'what breaks if orders.amount changes'),
        ('konstruct impact stg_orders --depth 2', 'two hops downstream of a model'),
        ('konstruct impact orders.amount --json', 'the same as JSON, for scripts'),
    ),
    'trace': (
        ('konstruct trace customers.lifetime_value', 'the source columns a value comes from'),
        ('konstruct trace orders --depth 1', 'the direct inputs of a model'),
    ),
    'path': (('konstruct path raw_payments customer_dashboard', 'how a seed reaches a dashboard'),),
    'search': (
        ('konstruct search lifetime value', 'names and descriptions that match'),
        ('konstruct search -k column -n 5 amount', 'the five best matching columns'),
        ('konstruct search --meaning revenue', 'columns that mean revenue, whatever their names'),
    ),
    'describe': (
        ('konstruct describe orders', 'columns, tests and neighbours of a model'),
        ('konstruct describe orders.amount', 'one column, with its formula'),
        ('konstruct describe my_dag.load_orders', 'a DAG task'),
    ),
    'conflicts': (
        ('konstruct conflicts', 'columns that compute one idea in different ways'),
        ('konstruct conflicts --format markdown --no-write', 'as markdown, writing nothing'),
        ('konstruct conflicts --fail-on-conflict', 'exit 1 on a conflict, for CI'),
    ),
    'conform': (
        ('konstruct conform semantic_views/', 'check the layers in a folder against what the code computes'),
        (
            'konstruct conform --warehouse',
            'also read the semantic views and metric views the warehouse serves',
        ),
        ('konstruct conform sales.sql --json', 'as JSON, exit 1 when a layer differs from the code'),
    ),
    'check-sql': (
        ('konstruct check-sql query.sql', 'check a query against the definitions before it runs'),
        ('konstruct check-sql - --strict < query.sql', 'from standard input; exit 1 on a warning too'),
        ('konstruct check-sql --history --days 30', 'shadow metrics in the warehouse query history'),
    ),
    'define': (
        ('konstruct define lifetime value', 'a term, by name or synonym'),
        ('konstruct define orders.amount', 'the terms bound to a column'),
    ),
    'ontology': (
        ('konstruct ontology', 'entities, measures and relationships'),
        ('konstruct ontology --format yaml', 'the ontology.yml the build writes'),
        ('konstruct ontology --strict', 'exit 1 on a rule violation'),
    ),
    'entity': (
        ('konstruct entity customer', 'its key, properties, relationships and metrics'),
        ('konstruct entity customer --json', 'the same as JSON, for an agent'),
    ),
    'brief': (
        ('konstruct brief "average SNQI by channel"', 'the terms, tables and joins the question needs'),
        ('konstruct brief "average SNQI by channel" --hide SNQI --json', 'with a term hidden, as JSON'),
    ),
    'metric': (
        ('konstruct metric', 'every metric, defined and proposed'),
        ('konstruct metric lifetime value', 'one metric: definition, formula, grain and trust'),
        ('konstruct metric orders.amount', 'the metric a column holds'),
    ),
    'benchmark': (
        ('konstruct benchmark', 'every metric the public projects also define, and where yours stands'),
        ('konstruct benchmark churn', 'one metric: the variants, how yours differs and the nearest projects'),
        ('konstruct benchmark churn --json', 'the same as JSON'),
    ),
    'relate': (
        ('konstruct relate customer payment', 'the relationships between them and the joins'),
        ('konstruct relate order customer --json', 'the same as JSON'),
    ),
    'joins': (
        ('konstruct joins', 'the joins the data supports, with containment and confidence'),
        ('konstruct joins --status new --json', 'only those the graph lacks, as JSON'),
        ('konstruct joins --min-confidence low', 'every pair whose values nest, weakest too'),
        ('konstruct joins --warehouse dev.duckdb --rows 0', 'read a named warehouse in full'),
    ),
    'compile-metric': (
        ('konstruct compile-metric lifetime value --by customer', 'the SQL of a metric by an entity'),
        (
            'konstruct compile-metric order amount --by customer.first_name --by month',
            'by a property and a month',
        ),
        (
            'konstruct compile-metric order amount --where "status = \'completed\'" --since 2024-01-01',
            'on some rows, from a date',
        ),
        ('konstruct compile-metric order amount --format sql --dialect snowflake', 'only the SQL'),
    ),
    'sensitivity': (
        ('konstruct sensitivity', 'sensitive columns, where the lineage takes them and what stops it'),
        ('konstruct sensitivity customers.email', 'why one column is sensitive, or what stopped it'),
        (
            'konstruct sensitivity --strict',
            'exit 1 when sensitive data reaches a model not marked to hold it',
        ),
    ),
    'erasure': (
        (
            'konstruct erasure customer',
            "every relation holding one customer's rows, and what to do with each",
        ),
        ('konstruct erasure customers.customer_id --json', 'the same from a key column, as JSON'),
    ),
    'explain': (
        ('konstruct explain customers.lifetime_value', 'its formula, down to source columns'),
        ('konstruct explain orders.credit_card_amount --english', 'the same formula in plain English'),
    ),
    'redefine': (
        (
            'konstruct redefine "active customers" --where "order_date >= current_date - 30"',
            'every implementation, rewritten and proved',
        ),
        (
            'konstruct redefine "order amount" --formula "sum(amount) - sum(refunds)" --patch r.diff',
            'the same for a formula, as a patch',
        ),
        ('konstruct redefine "active customers" --where "..." --apply', 'write the files, on a clean tree'),
    ),
    'ask': (
        ('konstruct ask "What was revenue in March?"', 'an answer whose every number Konstruct computed'),
        (
            'konstruct ask "Which region has the most customers?" --json',
            'the answer and its receipt, as JSON',
        ),
    ),
    'agent': (
        (
            'konstruct agent "Count only settled payments in order amount" --intend "Order amount"',
            'a change that may move one metric, verified in a copy',
        ),
        (
            'konstruct agent "Add distinct orders per region" --apply',
            'write it to the working tree if it passes',
        ),
    ),
    'crew': (
        ('konstruct crew ask "Why did revenue fall in March?"', 'run the team on a question'),
        ('konstruct crew watch --once', 'brief on what changed since the last look'),
        ('konstruct crew memory --status stale', 'what the crew remembered that has gone stale'),
    ),
    'crew ask': (
        (
            'konstruct crew ask "Why did revenue fall in March?"',
            'a briefing whose every claim the Auditor checked',
        ),
        ('konstruct crew ask "What was revenue?" --replay konstruct-out/crew/crew.json', 'replay a run'),
        (
            'konstruct crew ask "Count only settled payments in order amount" --intend "Order amount"',
            'a change the Engineer may make to order amount only',
        ),
    ),
    'crew watch': (
        ('konstruct crew watch --once', 'look once, and brief on what changed since the last look'),
        ('konstruct crew watch --interval 600 --max-events 5', 'keep watching, every ten minutes'),
    ),
    'crew memory': (
        ('konstruct crew memory', "the crew's memory, each item fresh or stale"),
        ('konstruct crew memory revenue --status stale', 'the stale items about revenue, with the change'),
    ),
    'history': (
        ('konstruct history customers.lifetime_value', 'formula changes and approvals'),
        ('konstruct history orders.amount -n 200', 'read further back'),
    ),
    'list': (
        ('konstruct list', 'tables, models, sources, seeds and snapshots'),
        ('konstruct list tasks dags', 'the orchestration'),
    ),
    'query': (
        ('konstruct query what breaks if I change payment_method', 'impact, from a question'),
        ('konstruct query where does lifetime value come from', 'lineage, from a question'),
    ),
    'export': (
        ('konstruct export mermaid -s orders --columns', 'a Mermaid diagram of one model'),
        ('konstruct export openlineage -o lineage.json', 'OpenLineage events for a catalogue'),
        ('konstruct export ossie -o model.yml', 'the ontology as an Apache Ossie model'),
        ('konstruct export semantic-view -o semantic_view.sql', 'the ontology as a Snowflake semantic view'),
        ('konstruct export odcs -o contracts.yml', 'the ontology as ODCS 3.2 data contracts'),
    ),
    'diff': (
        ('konstruct diff', 'this branch against its merge base with main'),
        ('konstruct diff --base origin/main --format markdown', 'for a pull request comment'),
        ('dbt build --select $(konstruct diff --format selector)', 'build only what the change needs'),
    ),
    'review': (
        ('konstruct review --base origin/main', 'which business numbers this branch gives a new meaning'),
        ('konstruct review --base origin/main --format markdown', 'for a pull request comment'),
        (
            'konstruct review https://github.com/OWNER/REPO/pull/N',
            'a public pull request, with no clone of your own',
        ),
        (
            'konstruct verify --effect --base origin/main --seeds --format markdown',
            "the same, with what each change does on the project's seeds",
        ),
    ),
    'gate': (
        ('konstruct gate', 'the check to pass before opening a pull request'),
        ('konstruct gate --base origin/main --json-file gate.json', 'in CI, keeping the result'),
    ),
    'release-notes': (
        ('konstruct release-notes', 'what changed in each formula since the latest tag, in plain English'),
        ('konstruct release-notes --since 2026-10-01 --format markdown', 'to post to a wiki or a channel'),
    ),
    'whymoved': (
        (
            'konstruct whymoved order_revenue.revenue --from 2026-01-05..2026-01-11 --to 2026-01-12..2026-01-18',
            'why revenue moved week on week: the waterfall, with the path of each part',
        ),
        (
            'konstruct whymoved daily_summary.avg_payment --from 2026-01-05 --to 2026-01-12 --json',
            'a ratio, as JSON',
        ),
        (
            'konstruct whymoved order_revenue.revenue --base v1.4',
            "what a change to the definition did, on today's data",
        ),
    ),
    'timeline': (
        ('konstruct timeline', "how the business's meaning changed, commit by commit, in plain English"),
        ('konstruct timeline --since v1.4 --format markdown', 'the changes since a release, to post'),
        ('konstruct timeline --file models/marts', 'only the commits that changed the marts'),
    ),
    'verify': (
        ('konstruct verify', 'check every model in the discovered warehouse'),
        ('konstruct verify -m orders --strict', 'one model; exit 1 on an unexplained influence'),
        ('konstruct verify --warehouse snowflake --rows 2000', 'a sample of the configured Snowflake'),
        ('konstruct verify --mutate -m orders', "would orders' dbt tests catch a wrong change to it?"),
        (
            'konstruct verify --why customer_ltv.lifetime_value --where customer_id=3',
            'the source rows behind one value, each with its share',
        ),
        (
            'konstruct verify --effect --since v1.4',
            "what each formula change since v1.4 does on today's data",
        ),
        (
            'konstruct verify --effect --timeline --since v1.4',
            "the timeline, with what each metric's change does on today's data",
        ),
        ('konstruct verify --conflicts', 'do the conflicting definitions disagree on the data, and where?'),
        ('konstruct verify --laws', 'the totals the lineage says must agree, checked per day'),
        ('konstruct verify --laws --propose', 'the laws alone, reading no warehouse'),
    ),
    'twin': (
        ('konstruct twin', 'a synthetic copy of the raw tables the project reads, in konstruct-out/twin'),
        (
            'konstruct twin --target orders.amount=125000 --target customers=1800 --run',
            'calibrated so the models make those numbers, then the models and tests run over it',
        ),
        (
            'konstruct twin --like-warehouse --epsilon 1 --clip orders.amount=500',
            'shaped by noisy aggregates',
        ),
        ('konstruct twin --rows 1000000 --seed 7 --format parquet', 'a larger twin as Parquet files'),
    ),
    'simulate': (
        (
            'konstruct simulate "raw.orders.amount *= 1.05 where status = \'completed\'"',
            'a price rise, run through the models on five twins, each metric before and after',
        ),
        (
            'konstruct simulate "drop 10% of raw.customers where segment = \'smb\'" --runs 10',
            'churn: the customers and the rows that refer to them, with an interval over ten twins',
        ),
        (
            'konstruct simulate "shift raw.orders.order_date +7 days" --metric orders.amount --json',
            'a delay, for one metric, as JSON',
        ),
        (
            'konstruct simulate "raw.orders.amount *= 0.9" --twin konstruct-out/twin/twin.duckdb',
            'on a twin made earlier',
        ),
    ),
    'heal': (
        (
            'konstruct heal "rename raw.orders.amount to total"',
            'every model that reads the column rewritten, and proved to give the same numbers',
        ),
        (
            'konstruct heal "raw.orders.amount = amount_cents / 100" --runs 5',
            'the column replaced by another, proved on five twins',
        ),
        (
            "konstruct heal \"recode raw.orders.status 'completed' -> 'done'\" --patch heal.patch",
            'a value recoded, with the patch written where git apply can read it',
        ),
        (
            'konstruct heal "move raw.orders.email to raw.customers.email via customer_id" --json',
            'a column moved to the table the rows join, as JSON',
        ),
    ),
    'lock': (
        ('konstruct lock', 'pin what each upstream column this project reads means'),
        ('konstruct lock --check', 'exit 1 when a pinned column means something else, and say what'),
        ('konstruct lock --update main.ltv.total', 'accept a reviewed change to one pinned column'),
        ('konstruct lock --check --format markdown', 'the check for a pull request comment'),
    ),
    'assure': (
        (
            'konstruct assure run --period FY2026 --materiality 100000 --sign-key audit.key',
            'the auditor: prove, sample, test and reconcile, then give an opinion',
        ),
        (
            'konstruct assure run --period FY2026 --materiality 100000 --no-model',
            'the deterministic audit, no model',
        ),
        (
            'konstruct assure confirm offer.kh --table raw.cash_receipts --key bank_ref --amount amount',
            "the auditor: answer the bank's confirmation offer",
        ),
        ('konstruct assure verify audit/ --public-key KEY', 'anyone: check every conclusion'),
    ),
    'diligence': (
        (
            'konstruct diligence pack --as-of 2026-09-30 --sign-key company.key',
            'the company: a pack of proven KPIs',
        ),
        (
            'konstruct diligence pack --no-model --request request.yml',
            'the KPIs a counterparty asked for, no model',
        ),
        (
            'konstruct diligence verify pack/ --public-key KEY --sample 20',
            'the counterparty: check every number',
        ),
        ('konstruct diligence open pack/proofs', "the company: answer the counterparty's sample requests"),
        ('konstruct diligence verify pack/ --data pack/proofs', 'the counterparty: check the rows opened'),
        (
            'konstruct diligence match offer --table top_customers --column email',
            'the company: offer customers',
        ),
    ),
    'prove': (
        ('konstruct prove revenue.total_revenue', 'prove a metric over the rows it is computed from'),
        (
            'konstruct prove revenue.total_revenue --sign-key audit.key --as-of 2026-09-30',
            'signed with your own ed25519 key',
        ),
        ('konstruct prove daily_revenue.revenue --where day=2026-09-30', 'one row of a grouped model'),
        ('konstruct prove --open revenue.krequest', "the holder's answer to an auditor's sample request"),
    ),
    'audit': (
        ('konstruct audit revenue.kproof', 'check a proof: no warehouse and no rows needed'),
        ('konstruct audit revenue.kproof --sample 30', 'ask the holder for 30 random rows'),
        ('konstruct audit revenue.kproof --data answers/', 'check the rows the holder opened'),
        ('konstruct audit revenue.kproof --code', 'does the formula still match the code?'),
        ('konstruct audit revenue.kproof --public-key auditor.pub', 'only if signed by this key'),
    ),
    'open': (
        ('konstruct open', 'graph.html in the default browser'),
        ('konstruct open --print-only', 'print its file URL'),
    ),
    'install': (
        ('konstruct install', 'the skills for Claude Code and Cursor, in your home directory'),
        ('konstruct install --target . --mcp', 'into this repository, with the MCP server'),
        ('konstruct install --target . --agent all', 'for every agent: Codex, Copilot, Gemini CLI too'),
    ),
    'serve': (
        ('konstruct serve', 'build, then serve the viewer and the HTTP API on 127.0.0.1:8000'),
        ('konstruct serve --watch --open', 'rebuild as inputs change, and open the browser'),
        ('konstruct serve --no-build --port 0', 'the graph as it is, on any free port'),
    ),
    'mcp': (('konstruct mcp', 'run by an agent from its configuration, not by hand'),),
    'receipts': (
        (
            'konstruct receipts issue customer_ltv.lifetime_value --question "LTV of customer 3?"',
            'record what an answer rests on',
        ),
        ('konstruct receipts show r-7f3a', 'one receipt, by its id or the start of it'),
        ('konstruct receipts check', 'which answers rest on something that has changed since'),
    ),
    'receipts issue': (
        ('konstruct receipts issue customers.customer_lifetime_value', 'what an answer about it rests on'),
        ('konstruct receipts issue "Customer lifetime value" --json', 'a term and its columns, as JSON'),
    ),
    'receipts show': (('konstruct receipts show r-7f3a', 'one receipt, by its id or the start of it'),),
    'receipts check': (
        ('konstruct receipts check', 'every receipt; exit 1 when one does not hold'),
        ('konstruct receipts check r-7f3a --json', 'one receipt, as JSON'),
    ),
    'handshake': (
        ('konstruct handshake start --entity customer --key email -o offer.kh', 'make an offer to send'),
        ('konstruct handshake answer offer.kh -o answer.kh', 'answer an offer you received'),
        ('konstruct handshake finish answer.kh', 'learn how many customers are shared'),
    ),
    'attest': (
        (
            'konstruct attest build --from 2026-10-01 --to 2026-12-31 --sign-key ledger.key',
            "sign a quarter's agent runs into one ledger",
        ),
        ('konstruct attest verify ledger.json --public-key KEY', 'anyone: check the ledger without the data'),
        (
            'konstruct attest sample ledger.json --size 25 --seed "committee 2027-01"',
            'draw runs by money at stake, each with its record and path',
        ),
        ('konstruct attest verify sample.json --public-key KEY', 'anyone: check a sample alone'),
    ),
    'attest build': (
        (
            'konstruct attest build --from 2026-10-01 --to 2026-12-31 --sign-key ledger.key',
            'the runs in konstruct-out/runs/, signed',
        ),
        (
            'konstruct attest build --from 2026-10-01 --to 2026-12-31 --receipts archive/runs/ --json',
            'measure another directory of records; nothing is written without --sign-key',
        ),
    ),
    'attest verify': (
        ('konstruct attest verify ledger.json --public-key KEY', 'the form, counts, totals, root and signer'),
        (
            'konstruct attest verify ledger.json --public-key KEY --receipts konstruct-out/runs/',
            'and every leaf and measure again from the records',
        ),
        ('konstruct attest verify sample.json --public-key KEY', 'a sample, with nothing else'),
    ),
    'attest sample': (
        ('konstruct attest sample ledger.json --size 25 --seed "my own words"', 'by money at stake'),
        ('konstruct attest sample ledger.json --size 10 --by uniform --seed 7f3a', 'runs drawn uniformly'),
    ),
    'pledge': (
        (
            'konstruct pledge check book.csv --key vin --kind vehicle',
            'which keys of a schedule can be matched',
        ),
        (
            'konstruct pledge offer book.csv --key vin --advanced advanced --borrower "Borrower Ltd" '
            '--sign-key lender.key -o offer.kp',
            'make an offer to send to another lender',
        ),
        ('konstruct pledge answer offer.kp book.csv --key vin --advanced advanced', 'answer an offer'),
        ('konstruct pledge finish answer.kp --sign-key lender.key -o receipt.kp', 'learn the shared count'),
        ('konstruct pledge verify receipt.kp --starter-key KEY', 'anyone: check a receipt'),
    ),
    'pledge offer': (
        (
            'konstruct pledge offer book.csv --key vin --advanced advanced --sign-key lender.key -o offer.kp',
            'one kind of key',
        ),
        (
            'konstruct pledge offer ledger.parquet --key invoice=debtor,number,face,issued --kind invoice '
            '--sign-key lender.key',
            'invoices by a fingerprint of their fields',
        ),
        (
            'konstruct pledge offer book.csv --key vin --reveal-matches --sign-key lender.key '
            '--counterparty "Lender B" --counterparty "Lender C" --round round/',
            'several lenders, one pair at a time',
        ),
    ),
    'pledge answer': (
        ('konstruct pledge answer offer.kp book.csv --key vin --advanced advanced', 'count and sum'),
        (
            'konstruct pledge answer offer.kp book.csv --key vin --reveal-matches',
            'consent to them learning which of their assets you hold',
        ),
    ),
    'pledge finish': (
        ('konstruct pledge finish answer.kp --sign-key lender.key -o receipt.kp', 'the lender that offered'),
        ('konstruct pledge finish receipt.kp --sign-key lender.key -o receipt.kp', 'the other: countersign'),
        ('konstruct pledge finish --round round/ --sign-key lender.key', 'every answer of a round'),
    ),
    'pledge verify': (
        (
            'konstruct pledge verify receipt.kp --starter-key KEY --answerer-key KEY',
            'each signer pinned to its role',
        ),
        (
            'konstruct pledge verify receipt.kp --schedule book.csv --key vin --advanced advanced --opening HEX',
            'and the schedule used, read as it was',
        ),
    ),
    'handshake start': (
        ('konstruct handshake start --entity customer --key email -o offer.kh', 'by the ontology'),
        (
            'konstruct handshake start --entity customer --table customers --column email --warehouse wh.duckdb',
            'any table, no dbt',
        ),
        (
            'konstruct handshake start --entity customer --file crm.csv --column email --sum revenue',
            'ask for a sum',
        ),
    ),
    'handshake answer': (
        ('konstruct handshake answer offer.kh -o answer.kh', 'by the ontology'),
        ('konstruct handshake answer offer.kh --file crm.parquet --column email --no-sum', 'a file, no sum'),
    ),
    'handshake finish': (
        ('konstruct handshake finish answer.kh', 'the starter learns the count'),
        (
            'konstruct handshake finish answer.kh -o receipt.kh',
            'and tells the answerer, with the encrypted sum',
        ),
        ('konstruct handshake finish receipt.kh', 'the answerer learns the sum of its own values'),
    ),
    'contract': (
        ('konstruct contract check contracts/orders.yml', "test a contract's claims against the graph"),
    ),
    'contract check': (
        ('konstruct contract check contracts/orders.yml', 'exit 1 when a claim is contradicted'),
        ('konstruct contract check contracts.yml --strict', 'a claim nothing supports fails too'),
        (
            'konstruct export odcs -o c.yml && konstruct contract check c.yml',
            "Konstruct's own, as a round trip",
        ),
    ),
    'plugins': (
        ('konstruct plugins', 'installed plugins, and whether each runs for this project'),
        ('konstruct plugins --json', 'the same as JSON'),
    ),
    'hook': (('konstruct hook post-edit', "run by a Claude Code hook, with the hook's event on stdin"),),
}

NAMES = """\
Names can be a table (orders, main.orders), a column (orders.amount), a dbt unique id or a
DAG task (dag_id.task_id). Query commands build the graph first if it does not exist yet."""

DOCS = 'https://kodexlabsio.github.io/konstruct/'

_help_style = Style()
"""How help and usage errors are drawn: set from stdout when the command line is read."""


def _examples(name: str) -> str:
    """A command's examples, aligned, for its help and the documentation. The heading ends in
    ``::`` so that the reference renders them as a literal block; help shows ``Examples:``."""
    rows = EXAMPLES.get(name, ())
    width = max((len(command) for command, _ in rows), default=0)
    lines = [f'  {command.ljust(width)}  {comment}' for command, comment in rows]
    return 'Examples::\n\n' + '\n'.join(lines)


class _Help(argparse.RawDescriptionHelpFormatter):
    """argparse's layout with capitalised, bold section headings and a wider option column."""

    def __init__(self, prog: str) -> None:
        # argparse can run one column past the width it is given.
        width = min(_help_style.width or 100, 100) - 1
        super().__init__(prog, max_help_position=min(32, width // 3), width=width)

    def start_section(self, heading: str | None) -> None:
        shown = heading[:1].upper() + heading[1:] if heading else heading
        super().start_section(_help_style.paint(shown, 'title') if shown else shown)

    def add_usage(self, usage: Any, actions: Any, groups: Any, prefix: str | None = None) -> None:
        # The prefix stays plain here: argparse measures it to indent the usage lines, and escape
        # codes would count as columns. format_help colours it afterwards.
        super().add_usage(usage, actions, groups, 'Usage: ' if prefix is None else prefix)

    def format_help(self) -> str:
        text = super().format_help()
        if text.startswith('Usage: '):
            text = _help_style.paint('Usage:', 'title') + text[len('Usage:') :]
        return text

    def _fill_text(self, text: str, width: int, indent: str) -> str:
        # Example blocks: the heading bold, the comments dim.
        out = []
        lines = text.splitlines()
        for index, line in enumerate(lines):
            if line == 'Examples::':
                out.append(indent + _help_style.paint('Examples:', 'title'))
            elif not line and index and lines[index - 1] == 'Examples::':
                continue
            elif line.startswith('  konstruct') or line.startswith('  dbt '):
                command, _, comment = line[2:].partition('  ')
                shown = f'{indent}  {_help_style.paint(command, "accent")}'
                if len(indent) + len(line) <= width:
                    out.append(f'{shown}  {_help_style.paint(comment, "dim")}')
                else:
                    # Too narrow for both: the comment goes under its command, and a command too
                    # long for the line breaks between words, as a shell continues it.
                    style = Style(width=width)
                    out += [
                        indent + _help_style.paint(part.plain, 'accent')
                        for part in command_lines(style, command)
                    ]
                    out += [
                        _help_style.paint(part, 'dim')
                        for part in textwrap.wrap(
                            comment.strip(),
                            width,
                            initial_indent=indent + '      ',
                            subsequent_indent=indent + '      ',
                        )
                    ]
            else:
                out += textwrap.wrap(line, width, initial_indent=indent, subsequent_indent=indent) or ['']
        return '\n'.join(out) + '\n'


def _whole(low: int) -> Callable[[str], int]:
    """An argparse type for a whole number of at least ``low``, so a sign or a size the engine cannot
    hold is a usage error and not a traceback."""

    def parse(text: str) -> int:
        try:
            number = int(text)
        except ValueError:
            raise argparse.ArgumentTypeError(f'{text!r} is not a whole number') from None
        if number < low:
            raise argparse.ArgumentTypeError(f'{text!r} is below {low}')
        return number

    # argparse names the type in its messages, and a whole number is an int to a reader.
    parse.__name__ = 'int'
    return parse


class _Parser(argparse.ArgumentParser):
    """A parser whose usage errors say what is wrong, suggest a near name, and point to help."""

    def error(self, message: str) -> NoReturn:
        import difflib

        hint = None
        choice = re.search(r"invalid choice: '([^']*)' \(choose from (.*)\)", message)
        if choice:
            given = choice.group(1)
            # Python 3.12.8 and later list the choices without quotes.
            options = [option.strip().strip("'") for option in choice.group(2).split(',')]
            close = difflib.get_close_matches(given, options, n=3, cutoff=0.5)
            what = 'command' if self.prog == 'konstruct' else 'choice'
            message = f'unknown {what} {given!r}'
            hint = f'did you mean {" or ".join(close)}?' if close else f'choose from {", ".join(options)}'
        prog = self.prog
        if message.startswith('unrecognized arguments') and prog == 'konstruct':
            # argparse reports an unknown option from the top-level parser; the help that lists
            # the options is the command's own.
            named = next((a for a in _given if a in _COMMANDS), None)
            prog = f'konstruct {named}' if named else prog
        ui = style_for(sys.stderr, False if _no_colour() else None)
        lines = [f'{ui.paint("konstruct: error:", "error+strong")} {message}']
        if hint:
            lines.append(f'  {hint}')
        lines.append(f'  run {ui.paint(f"{prog} --help", "accent")} for its options and examples')
        self.exit(2, '\n'.join(lines) + '\n')


class _Root(_Parser):
    """The top-level parser, whose help lists the commands by group."""

    def format_help(self) -> str:
        ui = _help_style
        choices: dict[str, str] = {}
        for action in self._actions:
            if isinstance(action, argparse._SubParsersAction):
                choices = {a.dest: a.help or '' for a in action._choices_actions}
        lines = [
            Text(('Konstruct', 'title'), ' ', (__version__, 'dim')),
            *paragraph(
                ui,
                'The ontology and column-level lineage of a data stack, checked against the data, for people '
                'and coding agents.',
                indent=0,
            ),
            Text(),
            Text(('Usage:', 'title'), ' konstruct ', ('<command>', 'accent'), ' [options]'),
        ]
        width = max(len(n) for n in choices)
        for title, names in GROUPS:
            lines += [Text(), Text((title, 'title'))]
            for name in names:
                if name in choices:
                    lead = Text('  ', (name.ljust(width), 'accent'), '  ')
                    lines += wrap(ui, Text(choices[name]), first=lead, hanging=width + 4)
        options = [
            ('-C, --project DIR', 'project directory (default: the current directory)'),
            ('--no-color', 'never colour the output (NO_COLOR is also respected)'),
            ('-q, --quiet', 'no progress messages on stderr'),
            ('-v, --verbose', 'log progress to stderr'),
            ('-h, --help', "show this help, or a command's with konstruct <command> --help"),
            ('--version', 'print the version'),
        ]
        lines += [Text(), Text(('Options', 'title'))]
        flags = max(len(flag) for flag, _ in options)
        for flag, about in options:
            lines += wrap(
                ui, Text(about), first=Text('  ', (flag.ljust(flags), 'accent'), '  '), hanging=flags + 4
            )
        lines += [Text(), Text(('Examples', 'title'))]
        commands = max(len(c) for c, _ in EXAMPLES[''])
        for example, about in EXAMPLES['']:
            if ui.width is None or 4 + commands + len(about) <= ui.width:
                lines.append(Text('  ', (example.ljust(commands), 'accent'), '  ', (about, 'dim')))
            else:
                lines.append(Text('  ', (example, 'accent')))
                lines += paragraph(ui, Text((about, 'dim')), indent=6)
        lines += [Text(), *paragraph(ui, ' '.join(NAMES.split()), indent=0)]
        lines += [Text(), Text('Documentation: ', (DOCS, 'accent'), whole=True)]
        return ui.render(lines) + '\n'


_given: list[str] = []
"""The command line being read, for usage errors, which argparse raises before it is parsed."""

_COMMANDS = frozenset(name for _, names in GROUPS for name in names)


def dbt_vars(text: str) -> dict[str, Any]:
    """``--vars``: dbt vars as YAML or JSON, as ``dbt build --vars`` takes them."""
    from konstruct.engine.config import ConfigError, parse_vars

    try:
        return parse_vars(text)
    except ConfigError as error:
        raise argparse.ArgumentTypeError(str(error)) from None


def _vars_option(command: argparse.ArgumentParser | argparse._ArgumentGroup, building: str) -> None:
    command.add_argument(
        '--vars',
        type=dbt_vars,
        metavar='YAML',
        help=f"dbt vars for {building}, as YAML or JSON as dbt's --vars takes them, such as "
        "'{claims_enabled: true}': what var() gives, over [dbt] vars and dbt_project.yml",
    )


def _no_colour() -> bool:
    return any(a in ('--no-color', '--no-colour') for a in _given)


def _common() -> _Parser:
    """Options every command accepts, before or after its name."""
    common = _Parser(add_help=False)
    common.add_argument(
        '-C',
        '--project',
        '--path',
        dest='project',
        default=argparse.SUPPRESS,
        metavar='DIR',
        help='project directory (default: the current directory)',
    )
    common.add_argument(
        '--no-color',
        '--no-colour',
        dest='no_color',
        action='store_true',
        default=argparse.SUPPRESS,
        help='never colour the output (NO_COLOR is also respected)',
    )
    common.add_argument(
        '--trust-config',
        action='store_true',
        default=argparse.SUPPRESS,
        help='trust the project for this command, as KONSTRUCT_TRUST_CONFIG=1 does',
    )
    common.add_argument(
        '-v', '--verbose', action='store_true', default=argparse.SUPPRESS, help='log progress to stderr'
    )
    common.add_argument(
        '-q', '--quiet', action='store_true', default=argparse.SUPPRESS, help='no progress messages on stderr'
    )
    common.add_argument(
        '--no-plugins',
        action='store_true',
        default=argparse.SUPPRESS,
        help='run no plugins, whatever konstruct.toml enables (KONSTRUCT_NO_PLUGINS=1 also does)',
    )
    return common


def _query_options(command: argparse.ArgumentParser) -> None:
    command.add_argument('--json', action='store_true', help='print JSON instead of text')
    command.add_argument(
        '--graph', metavar='FILE', help='use this graph.json instead of finding konstruct-out'
    )
    command.add_argument(
        '--refresh', action='store_true', help='update the graph first if its inputs changed'
    )
    command.add_argument('--no-build', action='store_true', help='fail rather than build a missing graph')


EPILOG = f"""\
{_examples('')}

{NAMES}
Run ``konstruct <command> --help`` for a command's options and examples.
"""


def parser() -> argparse.ArgumentParser:
    common = _common()
    root = _Root(
        prog='konstruct',
        description='Derive an ontology and column-level lineage from a data stack (dbt, SQL, Airflow, '
        'Dagster, Looker, Power BI and the warehouse), check them against the data, and check each change, '
        'for people and coding agents.',
        epilog=EPILOG,
        formatter_class=_Help,
        parents=[common],
    )
    root.add_argument('--version', action='version', version=f'konstruct {__version__}')
    commands = root.add_subparsers(
        dest='command', metavar='<command>', title='commands', parser_class=_Parser
    )

    def add(name: str, help_text: str) -> argparse.ArgumentParser:
        description = help_text[:1].upper() + help_text[1:] + '.'
        return commands.add_parser(
            name,
            help=help_text,
            description=description,
            epilog=_examples(name) if name in EXAMPLES else None,
            formatter_class=_Help,
            parents=[common],
        )

    build = add('build', 'build konstruct-out/graph.json, REPORT.md, graph.html and ontology.yml')
    build.add_argument(
        'path',
        nargs='?',
        help='project directory (default: -C or the current directory), or a public repository on GitHub '
        'to fetch and build, as https://github.com/OWNER/REPO or OWNER/REPO, with @REF for a branch, tag '
        'or commit',
    )
    build.add_argument(
        '-u', '--update', action='store_true', help='reuse cached analyses of unchanged inputs'
    )
    build.add_argument(
        '--out',
        metavar='DIR',
        help='output directory (default: <project>/konstruct-out, or konstruct-out/OWNER-REPO for a repository)',
    )
    build.add_argument('--no-dbt', action='store_true', help='never run dbt; use the artefacts in target/')
    build.add_argument('--no-warehouse', action='store_true', help='do not connect to any warehouse')
    build.add_argument(
        '--no-packages',
        action='store_true',
        help='do not fetch the dbt packages a project without dbt_packages/ names (fetched for a '
        'repository, and where [dbt] fetch_packages asks)',
    )
    _dialect_option(build)
    _vars_option(build, 'the build')
    build.add_argument('--strict', action='store_true', help='exit with status 1 if there are warnings')
    build.add_argument('--json', action='store_true', help='print a JSON summary instead of text')
    build.add_argument(
        '--project-dir',
        metavar='DIR',
        help="with a repository: the dbt project's directory in it (default: the one with the most SQL files)",
    )
    build.add_argument(
        '--max-size',
        type=int,
        metavar='MB',
        help='with a repository: the most the temporary clone may take on disk (default: 500)',
    )
    build.add_argument(
        '--timeout',
        type=int,
        metavar='SECONDS',
        help='with a repository: the most time fetching and building it may take (default: 600)',
    )
    build.set_defaults(func=cmd_build)

    trust = add('trust', "after review, use the project's own connections and run its dbt")
    trust.add_argument('path', nargs='?', help='project directory (default: -C or the current directory)')
    trust.add_argument('--revoke', action='store_true', help='stop trusting it')
    trust.add_argument('--json', action='store_true', help='print JSON instead of text')
    trust.set_defaults(func=cmd_trust)

    status = add('status', 'show what Konstruct finds here and whether the graph is up to date')
    status.add_argument('--json', action='store_true', help='print JSON instead of text')
    status.set_defaults(func=cmd_status)

    init = add('init', 'write a konstruct.toml that records what discovery found')
    init.add_argument('--force', action='store_true', help='replace an existing konstruct.toml')
    init.add_argument('--stdout', action='store_true', help='print the configuration instead of writing it')
    init.set_defaults(func=cmd_init)

    for name, func, text in (
        ('impact', cmd_impact, 'everything downstream of a table, model or column'),
        ('trace', cmd_trace, 'everything upstream of a table, model or column'),
    ):
        command = add(name, text)
        command.add_argument('ref', metavar='NAME', help='e.g. orders, main.orders or orders.amount')
        command.add_argument('--depth', type=int, metavar='N', help='stop after N hops')
        _query_options(command)
        command.set_defaults(func=func)

    path = add('path', 'the shortest connection between two tables or columns')
    path.add_argument('start', metavar='FROM')
    path.add_argument('end', metavar='TO')
    _query_options(path)
    path.set_defaults(func=cmd_path)

    search = add('search', 'find tables, columns, tasks and tests by name or description')
    search.add_argument('text', nargs='+', metavar='WORDS')
    search.add_argument(
        '-k', '--kind', action='append', choices=NODE_KINDS, help='only this kind (repeatable)'
    )
    search.add_argument(
        '-n', '--limit', type=int, default=20, metavar='N', help='at most N results (default 20)'
    )
    search.add_argument(
        '-m', '--meaning', action='store_true', help='also match by meaning: synonyms, formulas, lineage'
    )
    _query_options(search)
    search.set_defaults(func=cmd_search)

    describe = add('describe', 'columns, types, descriptions, tests and neighbours of one node')
    describe.add_argument('ref', metavar='NAME')
    _query_options(describe)
    describe.set_defaults(func=cmd_describe)

    conflicting = add('conflicts', 'columns that compute the same business idea in different ways')
    conflicting.add_argument('-n', '--limit', type=int, metavar='N', help='at most N conflicts')
    conflicting.add_argument(
        '--all',
        action='store_true',
        help='also list the pairs that share only a name and read no source column in common',
    )
    conflicting.add_argument(
        '--format', choices=['text', 'markdown'], default='text', metavar='FORMAT', help='text or markdown'
    )
    conflicting.add_argument(
        '--no-write', action='store_true', help='do not write CONFLICTS.md and conflicts.json'
    )
    conflicting.add_argument(
        '--fail-on-conflict',
        action='store_true',
        help='exit with status 1 if any pair is found, those --all adds included',
    )
    conflicting.add_argument(
        '--fail-on-measure-conflict',
        action='store_true',
        help='exit with status 1 if a measure conflict is found, confident or not',
    )
    _query_options(conflicting)
    conflicting.set_defaults(func=cmd_conflicts)

    conforming = add('conform', 'check semantic views, metric views and Ossie models against the code')
    conforming.add_argument(
        'paths', nargs='*', metavar='PATH', help='files, or folders of .sql, .yaml and .yml files'
    )
    conforming.add_argument(
        '--warehouse',
        action='store_true',
        help="also read the layers the project's Snowflake and Databricks connections serve (needs konstruct trust)",
    )
    conforming.add_argument(
        '--view', action='append', default=[], metavar='NAME', help='read only this view from the warehouse'
    )
    _query_options(conforming)
    conforming.set_defaults(func=cmd_conform)

    checking = add(
        'check-sql', "check SQL against the project's definitions, keys and relationships, without running it"
    )
    checking.add_argument(
        'file', nargs='?', metavar='FILE', help='a file of SQL, or - to read it from standard input'
    )
    checking.add_argument(
        '--format',
        choices=['text', 'markdown', 'json'],
        default='text',
        metavar='FORMAT',
        help='text, markdown or json',
    )
    checking.add_argument(
        '--strict',
        action='store_true',
        help='exit with status 1 on a warning as well as an error; with --history, on a shadow metric of an '
        'approved term',
    )
    reading = checking.add_argument_group(
        'query history', "with --history: the queries run in the project's warehouses, checked"
    )
    reading.add_argument(
        '--history',
        action='store_true',
        help='check the query history of the configured Snowflake, BigQuery and Databricks warehouses '
        'for measures computed differently from their definitions (shadow metrics)',
    )
    reading.add_argument(
        '--days', type=int, metavar='N', help='read N days of history (default: [usage] days, 90)'
    )
    reading.add_argument(
        '-n',
        '--limit',
        type=int,
        default=5000,
        metavar='N',
        help='the most distinct query texts read, those run most often first (default 5000)',
    )
    reading.add_argument(
        '--pseudonymise',
        action='store_true',
        help='count people without naming them, and leave literals out of the example queries',
    )
    _query_options(checking)
    checking.set_defaults(func=cmd_check_sql)

    defining = add('define', 'what a business term means, who owns it and which columns hold it')
    defining.add_argument(
        'ref', nargs='+', metavar='TERM', help='a term, a synonym, or a column such as orders.amount'
    )
    _query_options(defining)
    defining.set_defaults(func=cmd_define)

    ontological = add('ontology', 'the entities, measures and relationships derived from the data stack')
    ontological.add_argument(
        '--format', choices=['text', 'yaml'], default='text', metavar='FORMAT', help='text or yaml'
    )
    ontological.add_argument(
        '--strict', action='store_true', help='exit with status 1 if any ontology rule is broken'
    )
    _query_options(ontological)
    ontological.set_defaults(func=cmd_ontology)

    entity = add('entity', 'one business entity: its key, properties, relationships and metrics')
    entity.add_argument('name', nargs='+', metavar='NAME', help='an entity, or the term naming it')
    _query_options(entity)
    entity.set_defaults(func=cmd_entity)

    briefing = add('brief', 'what a question needs: its terms, tables, column meanings and joins')
    briefing.add_argument('question', nargs='+', metavar='QUESTION', help='a business question, in words')
    briefing.add_argument(
        '--hide',
        action='extend',
        nargs='+',
        default=[],
        metavar='TERM',
        help='leave out these terms, the terms only reachable through them, and the formula of any '
        'term built from one',
    )
    _query_options(briefing)
    briefing.set_defaults(func=cmd_brief)

    metric = add('metric', 'business metrics, defined and proposed, with formula, grain and confidence')
    metric.add_argument(
        'name', nargs='*', metavar='NAME', help='a metric or a column holding one; all of them if left out'
    )
    metric.add_argument('-n', '--limit', type=int, metavar='N', help='at most N metrics')
    _query_options(metric)
    metric.set_defaults(func=cmd_metric)

    benchmarking = add(
        'benchmark', "metrics against how the world's public dbt projects define the same metric"
    )
    benchmarking.add_argument(
        'name', nargs='*', metavar='METRIC', help='a metric or a column holding one; all of them if left out'
    )
    benchmarking.add_argument(
        '--atlas', metavar='FILE', help='a definition atlas to read instead of the one Konstruct ships'
    )
    _query_options(benchmarking)
    benchmarking.set_defaults(func=cmd_benchmark)

    relating = add('relate', 'how two entities connect: relationships, cardinality and joins')
    relating.add_argument('start', metavar='FROM', help='an entity, such as customer')
    relating.add_argument('end', metavar='TO', help='another entity, such as payment')
    _query_options(relating)
    relating.set_defaults(func=cmd_relate)

    joining = add('joins', 'joins the data supports: columns whose values another column contains')
    joining.add_argument(
        '--warehouse',
        metavar='W',
        help='a DuckDB file or postgresql:// URL to read values from; default the one the build read',
    )
    joining.add_argument(
        '--rows',
        type=int,
        default=1_000_000,
        metavar='N',
        help='read at most N rows of a table; 0 for all',
    )
    joining.add_argument(
        '--timeout',
        type=float,
        default=30.0,
        metavar='S',
        help='run a statement for at most S seconds',
    )
    joining.add_argument(
        '--budget',
        type=float,
        default=600.0,
        metavar='S',
        help='spend at most S seconds reading in all; tables left are named in the notes',
    )
    joining.add_argument(
        '--min-containment',
        type=float,
        default=0.95,
        metavar='F',
        help="the least share of a column's distinct values found in the key (default 0.95)",
    )
    joining.add_argument(
        '--sketch-size',
        type=int,
        default=2048,
        metavar='K',
        help='hashes kept per column, from 16 (default 2048)',
    )
    joining.add_argument(
        '--min-confidence',
        choices=('low', 'medium', 'high'),
        default='medium',
        help='the lowest confidence shown (default medium)',
    )
    joining.add_argument('--no-names', action='store_true', help='score from the data alone, not names')
    joining.add_argument(
        '--status', choices=('new', 'known', 'contradicts'), help='only the joins with this status'
    )
    joining.add_argument('-n', '--limit', type=int, metavar='N', help='the best N joins')
    _query_options(joining)
    joining.set_defaults(func=cmd_joins)

    compiling = add(
        'compile-metric', 'a metric by entities and properties, compiled to SQL that joins safely, unrun'
    )
    compiling.add_argument(
        'name', nargs='+', metavar='METRIC', help='a metric, as `konstruct metric` finds it'
    )
    compiling.add_argument(
        '--by',
        action='append',
        metavar='PROP',
        help='group by an entity (its key), a property (customer.first_name) or a time grain (month, '
        'order_date:month); repeatable',
    )
    compiling.add_argument(
        '--where',
        action='append',
        metavar='EXPR',
        help='a condition on properties, as SQL ("customer.first_name = \'Ann\'"); repeatable',
    )
    compiling.add_argument('--since', metavar='DATE', help='the first date covered (YYYY-MM-DD)')
    compiling.add_argument('--until', metavar='DATE', help='the date after the last one covered')
    compiling.add_argument(
        '--time', metavar='PROP', help="the property that dates the metric (default: its relation's one date)"
    )
    compiling.add_argument(
        '--dialect', metavar='NAME', help="the SQL dialect to write (default: the project's)"
    )
    compiling.add_argument(
        '--format',
        choices=['text', 'sql', 'json'],
        default='text',
        metavar='FORMAT',
        help='text, sql or json',
    )
    _query_options(compiling)
    compiling.set_defaults(func=cmd_compile_metric)

    sensitive = add(
        'sensitivity', 'where sensitive data is, where the lineage takes it and which transforms stop it'
    )
    sensitive.add_argument('ref', nargs='?', metavar='NAME', help='only this table, model or column')
    sensitive.add_argument(
        '--strict',
        action='store_true',
        help='exit with status 1 if sensitive data reaches a model or exposure not marked to hold it, '
        'or a table copies a masked column in clear',
    )
    _query_options(sensitive)
    sensitive.set_defaults(func=cmd_sensitivity)

    erasing = add(
        'erasure', "every relation that holds one person's rows, found by a key, for an erasure request"
    )
    erasing.add_argument(
        'ref', metavar='KEY', help='a key column (customers.customer_id), an entity (customer) or a table'
    )
    erasing.add_argument(
        '--levels',
        type=int,
        default=3,
        metavar='N',
        help="how many steps of rows the person owns to follow, such as an order's payments (default 3)",
    )
    _query_options(erasing)
    erasing.set_defaults(func=cmd_erasure)

    explaining = add('explain', "a column's formula, composed down to its source columns")
    explaining.add_argument('ref', metavar='COLUMN', help='e.g. orders.amount')
    explaining.add_argument(
        '--english',
        action='store_true',
        help='also word the formula, its joins, filters and grouping, and its terms in plain English',
    )
    _query_options(explaining)
    explaining.set_defaults(func=cmd_explain)

    redefining = add(
        'redefine', 'change what a business term means once, and rewrite every tool that computes it'
    )
    redefining.add_argument('term', metavar='TERM', help='a term or synonym of definitions.yml, or a column')
    redefining.add_argument('--where', metavar='CONDITION', help="the term's new filter, as a SQL condition")
    redefining.add_argument(
        '--formula', metavar='EXPRESSION', help="the term's new formula, as a SQL expression"
    )
    redefining.add_argument('--patch', metavar='FILE', help='write the unified diff to FILE')
    redefining.add_argument(
        '--apply',
        action='store_true',
        help='write the edits into the files; refused on a git tree with uncommitted changes, or when the '
        'certificate is not proved',
    )
    _query_options(redefining)
    redefining.set_defaults(func=cmd_redefine)

    asking = add('ask', 'answer a question about the data with Claude, every number computed by Konstruct')
    asking.add_argument(
        'question', metavar='QUESTION', help='the question, such as "what was revenue in March?"'
    )
    asking.add_argument(
        '--warehouse',
        metavar='TARGET',
        help='a DuckDB file or Postgres URL to read instead of the one the build read',
    )
    asking.add_argument('--no-receipt', action='store_true', help='print the answer without its receipt')
    _claude_options(asking, 'an answer')
    _query_options(asking)
    asking.set_defaults(func=cmd_ask)

    agenting = add(
        'agent', 'make a change with Claude in a copy of the project, kept only if Konstruct verifies it'
    )
    agenting.add_argument('task', metavar='TASK', help='the change, such as "count only settled payments"')
    agenting.add_argument(
        '--intend',
        action='append',
        default=[],
        metavar='METRIC',
        help='a governed metric the change may move (repeatable); the change fails if it moves any other',
    )
    agenting.add_argument(
        '--patch', metavar='FILE', help='write the unified diff of a change that passed to FILE'
    )
    agenting.add_argument(
        '--apply',
        action='store_true',
        help='write a change that passed to the working tree, uncommitted; refused when a file it '
        'writes changed since the copy was taken',
    )
    _claude_options(agenting, 'a change')
    _query_options(agenting)
    agenting.set_defaults(func=cmd_agent)

    crewing = add('crew', 'a team of Claude agents over the data: every number computed, every claim audited')
    crew_actions = crewing.add_subparsers(
        dest='action', metavar='<action>', title='actions', parser_class=_Parser, required=True
    )

    def crew_action(name: str, help_text: str) -> argparse.ArgumentParser:
        key = f'crew {name}'
        return crew_actions.add_parser(
            name,
            help=help_text,
            description=help_text[:1].upper() + help_text[1:] + '.',
            epilog=_examples(key) if key in EXAMPLES else None,
            formatter_class=_Help,
            parents=[common],
        )

    def crew_options(command: argparse.ArgumentParser) -> None:
        from konstruct.interfaces.crew_bus import Budget

        budget = Budget()
        _claude_options(command, 'an answer')
        command.set_defaults(
            max_requests=budget.requests,
            max_tool_calls=budget.tool_calls,
            max_tokens=budget.tokens,
            timeout=budget.seconds,
            rounds=budget.rounds,
        )
        command.add_argument(
            '--max-dollars',
            type=float,
            default=budget.dollars,
            metavar='USD',
            help='the estimated cost of a run, from the public list rates (default: %(default)s)',
        )
        command.add_argument(
            '--max-files',
            type=int,
            default=budget.files,
            metavar='N',
            help='files a run writes: the briefing, crew.json, a patch, memory items (default: %(default)s)',
        )
        command.add_argument(
            '--max-delegations',
            type=int,
            default=budget.delegations,
            metavar='N',
            help='tasks the Lead hands to the team in a run (default: %(default)s)',
        )
        command.add_argument(
            '--warehouse',
            metavar='TARGET',
            help='a DuckDB file or Postgres URL to read instead of the one the build read',
        )
        command.add_argument(
            '--replay',
            metavar='FILE',
            help="send back the model's turns a crew.json recorded, instead of Claude",
        )
        _query_options(command)

    crew_asking = crew_action('ask', 'run the crew on a question and write its briefing')
    crew_asking.add_argument(
        'question', metavar='QUESTION', help='the question, such as "why did revenue fall?"'
    )
    crew_asking.add_argument(
        '--intend',
        action='append',
        default=[],
        metavar='METRIC',
        help='a governed metric a change the Engineer proposes may move (repeatable); the gate refuses '
        'a change that moves any other',
    )
    crew_options(crew_asking)
    crew_watching = crew_action(
        'watch', 'wake the crew on a new commit or build, a changed definition, or a metric out of range'
    )
    crew_watching.add_argument('--once', action='store_true', help='look once and stop')
    crew_watching.add_argument(
        '--interval',
        type=float,
        default=300.0,
        metavar='SECONDS',
        help='time between looks (default: %(default)s)',
    )
    crew_watching.add_argument(
        '--max-events',
        type=int,
        default=10,
        metavar='N',
        help='runs of the crew before stopping (default: %(default)s)',
    )
    crew_options(crew_watching)
    crew_remembering = crew_action(
        'memory', "the crew's memory, compared with the graph: fresh and stale items"
    )
    crew_remembering.add_argument(
        'text', nargs='?', metavar='TEXT', help='only the items that best match TEXT'
    )
    crew_remembering.add_argument(
        '--status',
        action='append',
        choices=('fresh', 'stale', 'superseded', 'dropped'),
        help='only items of this status (repeatable)',
    )
    crew_remembering.add_argument(
        '--limit', type=int, default=50, metavar='N', help='at most N items (default: %(default)s)'
    )
    _query_options(crew_remembering)
    crewing.set_defaults(func=cmd_crew)

    historical = add('history', "when a column's formula changed, and who approved the terms bound to it")
    historical.add_argument('ref', metavar='COLUMN', help='e.g. customers.lifetime_value')
    historical.add_argument(
        '-n',
        '--limit',
        type=int,
        default=50,
        metavar='N',
        help='the most commits to read per file (default 50)',
    )
    _query_options(historical)
    historical.set_defaults(func=cmd_history)

    listing = add('list', 'list nodes by kind (default: tables, models, sources, seeds and snapshots)')
    listing.add_argument(
        'kinds', nargs='*', metavar='KIND', help=f'any of {", ".join(NODE_KINDS)} (plurals work)'
    )
    _query_options(listing)
    listing.set_defaults(func=cmd_list)

    query = add('query', 'answer a free-text question from the graph')
    query.add_argument('question', nargs='+', metavar='QUESTION')
    query.add_argument('--depth', type=int, default=1, metavar='N', help='neighbourhood depth around matches')
    _query_options(query)
    query.set_defaults(func=cmd_query)

    exporting = add(
        'export',
        'the graph as OpenLineage, Mermaid, Graphviz DOT or CSV, or the ontology as Apache Ossie, OWL, '
        'a Snowflake semantic view, Databricks metric views or ODCS data contracts',
    )
    exporting.add_argument(
        'format',
        choices=_ExportFormats(),
        # A metavar, so that argparse does not list the choices, which would look for installed
        # plugins whenever the parser is built.
        metavar='FORMAT',
        help=f'{", ".join(BUILTIN_FORMATS)}, or a format a plugin adds',
    )
    exporting.add_argument('-o', '--output', metavar='FILE', help='write to FILE instead of stdout')
    exporting.add_argument(
        '-s',
        '--select',
        metavar='NAME',
        help='only the lineage of this table or column, both directions (not for the ontology formats)',
    )
    exporting.add_argument(
        '--columns', action='store_true', help='mermaid and dot: draw columns and column lineage'
    )
    exporting.add_argument(
        '--namespace',
        metavar='NS',
        help='openlineage: dataset namespace (default: <dialect>://konstruct); owl: the ontology IRI',
    )
    _query_options(exporting)
    exporting.set_defaults(func=cmd_export)

    diff = add('diff', 'what a change does, column by column, compared with a base commit (git)')
    diff.add_argument(
        '--base',
        metavar='REF',
        help='commit or date (2026-10-01) to compare with (default: the merge base with main)',
    )
    diff.add_argument('--head', metavar='REF', help='commit or date to compare (default: the working tree)')
    _dialect_option(diff, ', which builds the graph again')
    diff.add_argument(
        '--format',
        choices=['text', 'markdown', 'json', 'selector'],
        metavar='FORMAT',
        default='text',
        help='text, markdown, json or selector: markdown suits a pull request comment, and selector '
        'prints only the dbt selection',
    )
    diff.add_argument('--json', action='store_true', help='print JSON instead of text')
    diff.add_argument('--json-file', metavar='FILE', help='also write the result as JSON to FILE (for CI)')
    diff.add_argument(
        '--fail-on-breaking', action='store_true', help='exit with status 1 on a breaking change'
    )
    diff.add_argument('--graph', metavar='FILE', help='use this graph.json instead of finding konstruct-out')
    diff.add_argument('--refresh', action='store_true', help='update the graph first if its inputs changed')
    diff.add_argument('--no-build', action='store_true', help='fail rather than build a missing graph')
    diff.set_defaults(func=cmd_diff)

    reviewing = add(
        'review', "what a change does to the meaning of the business's numbers, for a pull request (git)"
    )
    reviewing.add_argument(
        'pull_request',
        nargs='?',
        metavar='PULL_REQUEST',
        help='a public pull request on GitHub to fetch and review, as https://github.com/OWNER/REPO/pull/N '
        'or OWNER/REPO#N, instead of the project in git',
    )
    reviewing.add_argument(
        '--base', metavar='REF', help='commit or date to compare with (default: the merge base with main)'
    )
    reviewing.add_argument(
        '--head', metavar='REF', help='commit or date to compare (default: the working tree, read at HEAD)'
    )
    reviewing.add_argument(
        '--format',
        choices=['text', 'markdown', 'json'],
        metavar='FORMAT',
        default='text',
        help='text, markdown or json: markdown is the pull request comment',
    )
    reviewing.add_argument('--json', action='store_true', help='print JSON instead of text')
    reviewing.add_argument(
        '--json-file', metavar='FILE', help='also write the result as JSON to FILE (for CI)'
    )
    _comment_options(reviewing)
    reviewing.add_argument(
        '--project-dir',
        metavar='DIR',
        help="with a pull request: the dbt project's directory in the repository (default: the one "
        'whose SQL the pull request changes most)',
    )
    reviewing.add_argument(
        '--max-size',
        type=int,
        metavar='MB',
        help='with a pull request: the most the temporary clone may take on disk (default: 500)',
    )
    reviewing.add_argument(
        '--timeout',
        type=int,
        metavar='SECONDS',
        help='with a pull request: the most time fetching and reviewing it may take (default: 600)',
    )
    reviewing.add_argument(
        '--no-packages',
        action='store_true',
        help='with a pull request: do not fetch the dbt packages its project names',
    )
    _vars_option(reviewing, 'the build and both sides of the change')
    _dialect_option(reviewing, ': the build and both sides of the change are read in it')
    reviewing.add_argument(
        '--no-dbt', action='store_true', help='never run dbt when building the graph for the review'
    )
    reviewing.add_argument(
        '--no-warehouse',
        action='store_true',
        help='connect to no warehouse when building the graph for the review',
    )
    reviewing.set_defaults(func=cmd_review, refresh=False, no_build=False)

    noting = add(
        'release-notes', 'the changes to formulas, filters and business terms in a range of commits (git)'
    )
    noting.add_argument(
        '--since',
        metavar='REF',
        help='commit, tag or date (2026-10-01) the notes start after (default: the latest tag)',
    )
    noting.add_argument('--until', metavar='REF', help='commit, tag or date the notes end at (default HEAD)')
    noting.add_argument(
        '-n', '--limit', type=int, default=200, metavar='N', help='the most commits read (default 200)'
    )
    noting.add_argument(
        '--format',
        choices=['text', 'markdown', 'json'],
        default='text',
        metavar='FORMAT',
        help='text, markdown or json: markdown suits a wiki page or a chat message',
    )
    _query_options(noting)
    noting.set_defaults(func=cmd_release_notes)

    timing = add('timeline', "how the business's meaning changed, commit by commit (git)")
    timing.add_argument(
        '--since',
        metavar='REF',
        help='commit, tag or date (2026-10-01) the timeline starts after (default: the first)',
    )
    timing.add_argument(
        '--until', metavar='REF', help='commit, tag or date the timeline ends at (default HEAD)'
    )
    timing.add_argument(
        '--file',
        action='append',
        metavar='PATH',
        help='only the commits that changed this file or directory, relative to the project (repeatable)',
    )
    timing.add_argument(
        '-n',
        '--limit',
        type=int,
        default=50,
        metavar='N',
        help='the most commits read, the most recent (default 50)',
    )
    timing.add_argument(
        '--format',
        choices=['text', 'markdown', 'json'],
        default='text',
        metavar='FORMAT',
        help='text, markdown or json: markdown suits a wiki page or a chat message',
    )
    _query_options(timing)
    timing.set_defaults(func=cmd_timeline)

    moved = add(
        'whymoved', 'why a metric moved between two periods, through the formula, the lineage and the code'
    )
    moved.add_argument('metric', metavar='METRIC', help='a column, such as order_revenue.revenue')
    moved.add_argument(
        '--from',
        dest='from_',
        metavar='PERIOD',
        help='the first period: a date (2026-01-05) or a range of days (2026-01-05..2026-01-11)',
    )
    moved.add_argument('--to', metavar='PERIOD', help='the period compared with it')
    moved.add_argument(
        '--time',
        metavar='COLUMN',
        help="the column of the metric's model the periods are on (default: found from its grain and names)",
    )
    moved.add_argument(
        '--base',
        metavar='REF',
        help="compare the metric's definition at this commit with the one now, on today's data; --from limits "
        'the rows to a period',
    )
    moved.add_argument(
        '--agg',
        choices=['sum', 'avg', 'count'],
        default='sum',
        help='for a column computed row by row: the sum (default), average or count of it over the rows',
    )
    moved.add_argument(
        '--warehouse',
        metavar='WAREHOUSE',
        help='DuckDB file, postgresql:// URL, or snowflake, bigquery, databricks or trino for the configured one, '
        'sampled (default: discovered)',
    )
    moved.add_argument(
        '--segments', type=int, default=5, metavar='N', help='the most segments listed (default 5)'
    )
    moved.add_argument(
        '--depth',
        type=int,
        default=3,
        metavar='N',
        help='the most source columns one segment fixes (default 3)',
    )
    moved.add_argument(
        '--budget',
        type=float,
        default=10.0,
        metavar='SECONDS',
        help='the time the segment search may take (default 10)',
    )
    moved.add_argument(
        '--rows',
        type=int,
        default=10_000_000,
        metavar='N',
        help='the most rows copied from each source (default 10000000)',
    )
    _query_options(moved)
    moved.set_defaults(func=cmd_whymoved)

    gate_ = add('gate', 'the check a change must pass before it is proposed (exits 1 when it fails)')
    gate_.add_argument(
        '--base', metavar='REF', help='commit or date to compare with (default: the merge base with main)'
    )
    gate_.add_argument(
        '--format',
        choices=['text', 'markdown', 'json'],
        default='text',
        metavar='FORMAT',
        help='text, markdown or json',
    )
    gate_.add_argument('--json', action='store_true', help='print JSON instead of text')
    gate_.add_argument('--json-file', metavar='FILE', help='also write the result as JSON to FILE (for CI)')
    gate_.add_argument('--graph', metavar='FILE', help='use this graph.json instead of finding konstruct-out')
    gate_.add_argument('--no-update', action='store_true', help='use the graph as it is (just built, say)')
    gate_.add_argument(
        '--measure-conflicts-only',
        action='store_true',
        help='fail on a measure conflict only, not on a segment, a grain or a pair that shares only a name',
    )
    gate_.add_argument(
        '--only-new',
        action='store_true',
        help='fail only on what the change brings: a conflicting definition the base has too is not counted',
    )
    gate_.add_argument(
        '--name-only-listed',
        action='store_true',
        help='list a conflicting pair of columns that share only a name rather than fail on it',
    )
    gate_.add_argument('--no-dbt', action='store_true', help='never run dbt when updating the graph')
    gate_.add_argument(
        '--no-warehouse', action='store_true', help='connect to no warehouse when updating the graph'
    )
    _vars_option(gate_, 'updating the graph and building the base')
    gate_.set_defaults(func=cmd_gate, refresh=False, no_build=False)

    verify = add(
        'verify',
        'test the column lineage against the data by perturbing inputs (DuckDB, Postgres, or a sample '
        'of Snowflake, BigQuery, Databricks or Trino)',
    )
    verify.add_argument('-m', '--model', action='append', metavar='NAME', help='only this model (repeatable)')
    verify.add_argument(
        '--seed', type=int, default=1729, help='random seed, for reproducible runs (default 1729)'
    )
    verify.add_argument(
        '--rows',
        type=int,
        default=10000,
        action=_StoreGiven,
        metavar='N',
        help='rows copied per input (default 10000, 1000 with --mutate, 1000000 with --why, --effect or '
        '--conflicts)',
    )
    verify.add_argument(
        '--warehouse',
        metavar='WAREHOUSE',
        help='DuckDB file, postgresql:// URL, or snowflake, bigquery, databricks or trino for the configured one, '
        'sampled (default: discovered)',
    )
    verify.add_argument(
        '--strict', action='store_true', help='exit with status 1 if any influence is unexplained'
    )
    verify.add_argument(
        '--no-ontology',
        action='store_true',
        help="do not check the ontology's keys and relationships over whole tables",
    )
    mutating = verify.add_argument_group(
        'mutation testing', 'with --mutate: would the dbt tests fail if a model were wrong?'
    )
    mutating.add_argument(
        '--mutate',
        action='store_true',
        help='run small changes to each dbt model against its data and unit tests, and suggest a test '
        'for each change they miss; writes MUTATION.md and mutation.json',
    )
    mutating.add_argument(
        '--max-mutants', type=int, default=30, metavar='N', help='the most mutants run per model (default 30)'
    )
    mutating.add_argument(
        '--operators',
        metavar='LIST',
        help='comma-separated kinds of mutation (default all): aggregate, filter, join_condition, '
        'join_type, boundary, comparison, date, coalesce, case',
    )
    mutating.add_argument(
        '--no-suggest', action='store_true', help='do not look for a test that kills each survivor'
    )
    mutating.add_argument('--markdown', metavar='FILE', help='also write the report as markdown to FILE')
    tracing = verify.add_argument_group(
        'the rows behind a value', 'with --why: which source rows make up one value, and which were left out'
    )
    tracing.add_argument(
        '--why',
        metavar='COLUMN',
        help='list the source rows behind one value of COLUMN (e.g. customer_ltv.lifetime_value), each '
        'with its share, and the related rows a filter or join left out',
    )
    tracing.add_argument(
        '--where',
        action='append',
        metavar='COLUMN=VALUE',
        help='the row of the model whose value to explain, by an output column (repeatable)',
    )
    tracing.add_argument(
        '-n',
        '--limit',
        type=int,
        default=50,
        metavar='N',
        help='the most rows listed in each table (default 50); with --conflicts, the most pairs run',
    )
    conflicting_data = verify.add_argument_group(
        'conflicts on the data', 'with --conflicts: do two definitions of one idea disagree on the data?'
    )
    conflicting_data.add_argument(
        '--conflicts',
        action='store_true',
        help='run both columns of each pair `konstruct conflicts` finds on the same rows, and count the '
        'rows where they differ, with their totals and the rows that differ most; writes '
        'conflict_data.json. --strict exits 1 when a pair disagrees',
    )
    conflicting_data.add_argument(
        '--all',
        action='store_true',
        help='with --conflicts, also the pairs that share only a name and read no source column in common',
    )
    affecting = verify.add_argument_group(
        'the effect of a change', "with --effect: what each formula change does on today's data"
    )
    affecting.add_argument(
        '--effect',
        action='store_true',
        help='run each changed model as it was before and after each commit on the same data, and '
        'print the release notes with the difference',
    )
    affecting.add_argument(
        '--timeline',
        action='store_true',
        help='with --effect: read the changes as the timeline does, metric by metric, and print the timeline',
    )
    affecting.add_argument(
        '--since', metavar='REF', help='commit, tag or date the changes start after (default: the latest tag)'
    )
    affecting.add_argument(
        '--until', metavar='REF', help='commit, tag or date the changes end at (default HEAD)'
    )
    affecting.add_argument(
        '--base',
        metavar='REF',
        help='with --effect: review the change from this commit to the working tree, as a pull request '
        'makes it, and run each change of meaning at both on the same data',
    )
    affecting.add_argument(
        '--seeds',
        action='store_true',
        help="with --effect --base: run on a DuckDB made from the project's dbt seeds, with its models built "
        'on them, instead of a warehouse',
    )
    affecting.add_argument(
        '--synthesise',
        action='store_true',
        help='with --effect --base: make the data instead of reading it: for each column of each changed '
        'model, prove it cannot change or find the smallest source rows on which the base and the head '
        'differ; no warehouse, seeds or secret is needed',
    )
    affecting.add_argument(
        '--format',
        choices=['text', 'markdown', 'json'],
        default='text',
        metavar='FORMAT',
        help='with --effect: text, markdown or json',
    )
    affecting.add_argument(
        '--json-file', metavar='FILE', help='with --effect: also write the result as JSON to FILE (for CI)'
    )
    _comment_options(affecting, effect=True)
    lawful = verify.add_argument_group(
        'data laws', 'with --laws: the totals the lineage says the data must keep, checked per day'
    )
    lawful.add_argument(
        '--laws',
        action='store_true',
        help="propose the conservation, count and additivity laws each model's SQL implies and check "
        'them against the data; writes laws.json, which the gate reads',
    )
    lawful.add_argument(
        '--propose',
        action='store_true',
        help='with --laws, only propose them, reading no warehouse and writing nothing',
    )
    lawful.add_argument(
        '--tolerance',
        type=float,
        metavar='X',
        help="how far a floating-point total may part from its source's, relative to the day's sum of "
        'magnitudes (default 1e-9); integer and decimal totals must agree exactly',
    )
    _query_options(verify)
    verify.set_defaults(func=cmd_verify)

    twinning = add('twin', 'a synthetic copy of the raw data the project reads, calibrated to its numbers')
    twinning.add_argument(
        '-t',
        '--target',
        action='append',
        default=[],
        metavar='COLUMN=VALUE',
        help='a number the project must make from the twin: orders.amount=125000 sums a column (or counts '
        'the distinct values of one that is not a number), customers=1800 counts rows, and avg(), count() '
        'and distinct() say what else; with --like-warehouse the value may be left out. Repeat it',
    )
    twinning.add_argument(
        '-o',
        '--out',
        metavar='PATH',
        help='the DuckDB file, or with --format parquet the directory (default konstruct-out/twin)',
    )
    twinning.add_argument(
        '--format',
        choices=['duckdb', 'parquet'],
        default='duckdb',
        metavar='FORMAT',
        help='duckdb (default) or parquet',
    )
    twinning.add_argument(
        '--rows',
        type=int,
        default=1000,
        metavar='N',
        help='rows of each table that refers to no other (default 1000); the others have twice those of the largest table they refer to',
    )
    twinning.add_argument(
        '--table-rows',
        action='append',
        default=[],
        metavar='TABLE=N',
        help='the rows of one table, instead of the rule of --rows. Repeat it',
    )
    twinning.add_argument(
        '--seed', type=int, default=1, metavar='N', help='the same seed gives the same twin (default 1)'
    )
    twinning.add_argument(
        '--start',
        default='2024-01-01',
        metavar='DATE',
        help='the first day dates fall in (default 2024-01-01)',
    )
    twinning.add_argument(
        '--days', type=int, default=366, metavar='N', help='the length of that period in days (default 366)'
    )
    twinning.add_argument(
        '--tolerance',
        type=float,
        default=0.005,
        metavar='SHARE',
        help='how near a target counts as reached, as a share of it (default 0.005)',
    )
    twinning.add_argument(
        '--run',
        action='store_true',
        help="build the project's models over the twin, run its dbt tests and check its data laws on them",
    )
    twinning.add_argument(
        '--like-warehouse',
        nargs='?',
        const=True,
        default=False,
        metavar='W',
        help='shape the twin by aggregates (counts, sums, category shares; no row is selected) of the warehouse the '
        'build read, or of this DuckDB file or postgresql:// URL; a sensitive column is not read',
    )
    twinning.add_argument(
        '--epsilon',
        type=float,
        metavar='E',
        help='with --like-warehouse, add Laplace noise to each aggregate, E being the budget this run spends',
    )
    twinning.add_argument(
        '--clip',
        action='append',
        default=[],
        metavar='TABLE.COLUMN=MAX',
        help='with --epsilon, the largest value a row holds in a column, which bounds the noise of its sum. Repeat it',
    )
    twinning.add_argument('--force', action='store_true', help='replace an earlier twin at --out')
    _query_options(twinning)
    twinning.set_defaults(func=cmd_twin)

    simulating = add(
        'simulate',
        "run a business decision through the project's own models, on synthetic twins of its raw data",
    )
    simulating.add_argument(
        'intervention',
        metavar='INTERVENTION',
        # No space before *=: the reference renders this as reStructuredText, where one opens emphasis.
        help="the change to the raw data: raw.orders.amount*=1.05 where status = 'completed', drop 10%% of "
        "raw.customers where segment = 'smb', raw.payments.payment_method: 'coupon' -> 'credit_card' for 30%%, "
        "shift raw.orders.order_date +7 days, or add 20%% rows to raw.orders like status = 'completed'; join "
        'several with ;',
    )
    simulating.add_argument(
        '--twin',
        metavar='PATH',
        help='a twin made earlier (a DuckDB file or Parquet directory from konstruct twin or an earlier simulation), '
        'instead of making one',
    )
    simulating.add_argument(
        '-m',
        '--metric',
        action='append',
        default=[],
        metavar='METRIC',
        help='a number to report: orders.amount, avg(orders.amount) or customers (rows); by default every number '
        'the project makes that is not a key. Repeat it',
    )
    simulating.add_argument(
        '--runs', type=int, default=5, metavar='N', help='independent twins to run on, 1 to 50 (default 5)'
    )
    simulating.add_argument(
        '-o',
        '--out',
        metavar='DIR',
        help="the simulation's own directory: the twin, the changed twin and simulation.json "
        '(default konstruct-out/simulate)',
    )
    simulating.add_argument(
        '-t',
        '--target',
        action='append',
        default=[],
        metavar='COLUMN=VALUE',
        help='calibrate the new twin, as in konstruct twin',
    )
    simulating.add_argument(
        '--rows',
        type=int,
        default=1000,
        metavar='N',
        help='rows of each table that refers to no other (default 1000)',
    )
    simulating.add_argument(
        '--table-rows',
        action='append',
        default=[],
        metavar='TABLE=N',
        help='the rows of one table. Repeat it',
    )
    simulating.add_argument(
        '--seed',
        type=int,
        default=1,
        metavar='N',
        help='the seed of the first twin; run n uses seed + n (default 1)',
    )
    simulating.add_argument(
        '--start', default='2024-01-01', metavar='DATE', help='the first day dates fall in'
    )
    simulating.add_argument(
        '--days', type=int, default=366, metavar='N', help='the length of that period in days'
    )
    simulating.add_argument(
        '--tolerance', type=float, default=0.005, metavar='SHARE', help='how near a target counts as reached'
    )
    simulating.add_argument(
        '--like-warehouse',
        nargs='?',
        const=True,
        default=False,
        metavar='W',
        help='shape the new twin by aggregates of the warehouse, as in konstruct twin',
    )
    simulating.add_argument(
        '--epsilon', type=float, metavar='E', help='with --like-warehouse, the privacy budget'
    )
    simulating.add_argument(
        '--clip',
        action='append',
        default=[],
        metavar='TABLE.COLUMN=MAX',
        help='with --epsilon, the largest value a row holds',
    )
    _query_options(simulating)
    simulating.set_defaults(func=cmd_simulate)

    healing = add(
        'heal',
        'rewrite the SQL that reads a source table whose shape changed, and prove no number moved',
    )
    healing.description = (
        (healing.description or '')
        + ' Exits 0 when every relation that reads the change is healed and proved, 1 when some could not '
        'be (the patch holds the rest), and 2 when the change is refused.'
    )
    healing.add_argument(
        'change',
        metavar='CHANGE',
        help='the change to the source table: rename raw.orders.amount to total, raw.orders.amount = '
        'amount_cents / 100, move raw.orders.email to raw.customers.email via customer_id, or '
        "recode raw.orders.status 'completed' -> 'done'; join several with ;",
    )
    healing.add_argument(
        '--runs',
        type=int,
        default=3,
        metavar='N',
        help='independent twins to prove it on, 1 to 20 (default 3)',
    )
    healing.add_argument(
        '--rows',
        type=int,
        default=300,
        metavar='N',
        help='rows of each table that refers to no other (default 300)',
    )
    healing.add_argument(
        '--seed',
        type=int,
        default=1,
        metavar='N',
        help='the seed of the first twin; run n uses seed + n (default 1)',
    )
    healing.add_argument(
        '-o',
        '--out',
        metavar='DIR',
        help="the heal's own directory: heal.patch and heal.json (default konstruct-out/heal)",
    )
    healing.add_argument(
        '--patch', metavar='FILE', help='also write the patch to FILE, only when a rewrite was proved'
    )
    _query_options(healing)
    healing.set_defaults(func=cmd_heal)

    locking = add('lock', 'pin what each upstream column this project reads means, in konstruct.lock')
    locking.add_argument(
        'reads',
        nargs='*',
        metavar='NAME',
        help='what to pin: columns, relations, exposures or terms (default: what konstruct.lock names, or '
        'every upstream column the project reads)',
    )
    locking.add_argument(
        '--check',
        action='store_true',
        help='compare konstruct.lock with the build instead, and exit 1 when a pinned column changed',
    )
    locking.add_argument(
        '--update',
        nargs='*',
        metavar='COLUMN',
        help='accept every change to the pinned columns, or the changes to these',
    )
    locking.add_argument(
        '--no-write', action='store_true', help='show what would be written, writing nothing'
    )
    locking.add_argument(
        '--no-history', action='store_true', help='with --check, do not read git history for who changed what'
    )
    locking.add_argument(
        '--format',
        choices=['text', 'markdown', 'json'],
        default='text',
        metavar='FORMAT',
        help='text, markdown (with --check, for a pull request comment) or json',
    )
    _query_options(locking)
    locking.set_defaults(func=cmd_lock)

    open_ = add('open', 'open graph.html in a browser')
    open_.add_argument('--print-only', action='store_true', help='print the file URL without opening it')
    _query_options(open_)
    open_.set_defaults(func=cmd_open)

    install = add('install', 'add the Konstruct skills and instructions to coding agents')
    install.add_argument(
        '--agent',
        action=_ExtendDefault,
        default='both',
        nargs='+',
        choices=AGENT_CHOICES,
        metavar='AGENT',
        help='claude, cursor, codex, copilot, gemini or windsurf; both (claude and cursor, the '
        'default) or all',
    )
    install.add_argument(
        '--target', metavar='DIR', help='install into this repository, not your home directory'
    )
    install.add_argument(
        '--mcp', action='store_true', help="also register the MCP server in each agent's configuration"
    )
    install.add_argument(
        '--force', action='store_true', help='replace files and sections that were edited by hand'
    )
    install.add_argument(
        '--no-brief',
        action='store_true',
        help="with --target, leave out the brief of the project's business terms from the last build",
    )
    install.set_defaults(func=cmd_install)

    hooking = add(
        'hook',
        'check a data file a coding agent just edited, from its hook event on stdin (for agent hooks)',
    )
    hooking.add_argument('event', choices=['post-edit'], help='the hook event: post-edit, after a file edit')
    hooking.add_argument(
        '--remind', action='store_true', help='only remind the agent to run the gate, without running it'
    )
    hooking.set_defaults(func=cmd_hook)

    serving = add('serve', 'serve the viewer and a JSON API over the graph, reloading after each build')
    serving.add_argument('path', nargs='?', metavar='PROJECT', help='project directory (default: -C or .)')
    serving.add_argument('--port', type=int, default=8000, help='port (default 8000; 0 for any free port)')
    serving.add_argument(
        '--host', default='127.0.0.1', help='address to listen on (default 127.0.0.1: this machine only)'
    )
    serving.add_argument('--watch', action='store_true', help='rebuild the graph when its inputs change')
    serving.add_argument('--open', action='store_true', help='open the viewer in a browser')
    serving.add_argument('--no-build', action='store_true', help='serve the graph as it is, if there is one')
    serving.set_defaults(func=cmd_serve)

    proving = add(
        'prove', 'prove that a metric was computed by its formula over specific rows (writes a .kproof file)'
    )
    proving.add_argument(
        'metric',
        nargs='?',
        metavar='METRIC',
        help='a column such as revenue.total_revenue, or the name of a metric one column holds',
    )
    proving.add_argument(
        '--where',
        action='append',
        metavar='COLUMN=VALUE',
        help="the row of the metric's model to prove, when it has more than one (repeatable)",
    )
    proving.add_argument(
        '--as-of', metavar='TEXT', help='the reporting date or period you state, recorded and signed'
    )
    proving.add_argument(
        '--sign-key',
        metavar='FILE',
        help='sign with the ed25519 key in FILE (64 hexadecimal digits, a PKCS#8 PEM or 32 raw bytes); '
        'no key is generated or kept',
    )
    proving.add_argument(
        '--warehouse',
        metavar='WAREHOUSE',
        help='DuckDB file or postgresql:// URL to compute the metric in, read only (default: discovered)',
    )
    proving.add_argument(
        '--rows',
        type=int,
        default=1_000_000,
        metavar='N',
        help='the most rows copied from any source (default 1000000)',
    )
    proving.add_argument(
        '-o',
        '--output',
        metavar='FILE',
        help='the proof file (default konstruct-out/proofs/<metric>.kproof); with --open, the openings',
    )
    proving.add_argument(
        '--open',
        metavar='REQUEST',
        help="answer an auditor's sample request (a .krequest file): write the rows it asks for with "
        'their Merkle paths (a .kopen file)',
    )
    proving.add_argument(
        '--data',
        metavar='FILE',
        help='with --open: the .kdata file the proof was made with (default beside REQUEST)',
    )
    _query_options(proving)
    proving.set_defaults(func=cmd_prove)

    assuring = add(
        'assure',
        "an audit of the financial statement lines, every conclusion proved, and anyone's check of it",
    )
    assure_actions = assuring.add_subparsers(
        dest='action', metavar='<action>', title='actions', parser_class=_Parser, required=True
    )

    def assure_action(name: str, help_text: str) -> argparse.ArgumentParser:
        return assure_actions.add_parser(
            name,
            help=help_text,
            description=help_text[:1].upper() + help_text[1:] + '.',
            formatter_class=_Help,
            parents=[common],
        )

    running = assure_action(
        'run',
        'prove each statement line, sample revenue, test the journal, reconcile cash receipts and '
        'receivables, and write the signed audit (a directory)',
    )
    running.add_argument(
        '--period',
        required=True,
        metavar='PERIOD',
        help="the fiscal period, as the models' period column names it",
    )
    running.add_argument(
        '--materiality', required=True, metavar='AMOUNT', help='the amount above which a misstatement matters'
    )
    running.add_argument(
        '--period-end', metavar='DATE', help="the period's last day (default: 31 December of its year)"
    )
    running.add_argument(
        '--confidence',
        type=float,
        default=0.95,
        metavar='C',
        help='the confidence of the sample (default 0.95)',
    )
    running.add_argument(
        '--expected',
        default='0',
        metavar='AMOUNT',
        help='the misstatement expected, which enlarges the sample',
    )
    running.add_argument(
        '--request',
        metavar='FILE',
        help='JSON or YAML listing the statement `lines` (default: revenue, receivables, deferred revenue, '
        'cash receipts and cost of sales) and the `journal` tests',
    )
    running.add_argument(
        '--journal', metavar='FILE', help="the journal tests' configuration, JSON or YAML, over the defaults"
    )
    running.add_argument(
        '--confirm',
        action='append',
        metavar='LINE=RECEIPT',
        help="a counterparty's handshake receipt for cash_receipts or receivables (repeat for each)",
    )
    running.add_argument(
        '--confirm-state',
        action='append',
        metavar='LINE=STATE',
        help='the state file of your answer to that counterparty',
    )
    running.add_argument(
        '--counterparty-total',
        action='append',
        metavar='LINE=AMOUNT',
        help='the total the counterparty states it holds (a bank: every receipt of the period)',
    )
    running.add_argument(
        '--seed',
        metavar='HEX',
        help="your own bytes mixed into the sample's seed with the root: a fresh seed for each run",
    )
    running.add_argument(
        '--sign-key',
        metavar='FILE',
        help='sign the proofs and the audit with the ed25519 key in FILE; no key is generated or kept',
    )
    running.add_argument(
        '-o', '--output', metavar='DIR', help='the audit directory (default konstruct-out/assure/audit)'
    )
    running.add_argument(
        '--private',
        metavar='DIR',
        help='where the committed rows are kept, never inside the audit (default: beside it, <audit>-private)',
    )
    running.add_argument(
        '--warehouse',
        metavar='WAREHOUSE',
        help='DuckDB file or postgresql:// URL, read only (default: discovered)',
    )
    running.add_argument(
        '--no-model',
        action='store_true',
        help='map each line by its names and run every procedure, with no model: the deterministic audit',
    )
    _claude_options(running, 'a finding')
    _query_options(running)

    confirming = assure_action(
        'confirm',
        "the auditor: answer a counterparty's confirmation offer with the ledger's items and amounts",
    )
    confirming.add_argument('offer', metavar='OFFER', help="the counterparty's offer file")
    confirming.add_argument('--table', required=True, metavar='RELATION', help='the ledger relation')
    confirming.add_argument('--key', required=True, metavar='COLUMN', help='the column that names an item')
    confirming.add_argument(
        '--amount', required=True, metavar='COLUMN', help="the column of an item's amount"
    )
    confirming.add_argument('--warehouse', metavar='WAREHOUSE', help='DuckDB file or postgresql:// URL')
    confirming.add_argument(
        '--state',
        default='konstruct-handshake.state',
        metavar='FILE',
        help='where the secret is kept until run',
    )
    confirming.add_argument(
        '--min-overlap', type=int, default=10, metavar='N', help='the smallest overlap shown (default 10)'
    )
    confirming.add_argument('-o', '--output', default='answer.kh', metavar='FILE', help='the answer file')
    confirming.add_argument('--json', action='store_true', help='print JSON instead of text')

    checking_audit = assure_action(
        'verify',
        'anyone: check every conclusion of an audit without the data (exits 1 when one fails, 3 when '
        'all hold but no --public-key pins the signer)',
    )
    checking_audit.add_argument('audit', metavar='AUDIT', help='the audit directory, or its assure.json')
    checking_audit.add_argument(
        '--public-key',
        metavar='KEY',
        help='fail unless signed by this ed25519 public key (64 hexadecimal digits or a PEM file)',
    )
    checking_audit.add_argument(
        '--accept',
        metavar='CATEGORIES',
        help='accept these categories of what a proof cannot recompute, comma separated',
    )
    checking_audit.add_argument(
        '--allow-unsigned', action='store_true', help='check an unsigned audit instead of failing it'
    )
    checking_audit.add_argument(
        '--seed',
        metavar='HEX',
        help="the seed you gave the audit's run: fail unless the sample was drawn with it",
    )
    checking_audit.add_argument(
        '--allow-unpinned',
        action='store_true',
        help='exit 0 when every check holds though no --public-key pins the signer (exit 3 otherwise)',
    )
    checking_audit.add_argument('--json', action='store_true', help='print JSON instead of text')
    assuring.set_defaults(func=cmd_assure)

    diligencing = add(
        'diligence',
        "a pack of KPIs computed from the company's own code and proven, and the counterparty's check of it",
    )
    diligence_actions = diligencing.add_subparsers(
        dest='action', metavar='<action>', title='actions', parser_class=_Parser, required=True
    )

    def diligence_action(name: str, help_text: str) -> argparse.ArgumentParser:
        return diligence_actions.add_parser(
            name,
            help=help_text,
            description=help_text[:1].upper() + help_text[1:] + '.',
            formatter_class=_Help,
            parents=[common],
        )

    packing = diligence_action(
        'pack',
        'the company: map, compute, prove and sign each requested KPI, and write the pack (a directory)',
    )
    packing.add_argument(
        '--request',
        metavar='FILE',
        help="the counterparty's request: JSON or YAML listing `kpis` (default: the standard list)",
    )
    packing.add_argument(
        '--as-of', metavar='DATE', help='the reporting date; the last period holds it (default: today)'
    )
    packing.add_argument(
        '--periods',
        choices=('monthly', 'quarterly'),
        default='monthly',
        help='monthly or quarterly (default: monthly)',
    )
    packing.add_argument(
        '--count', type=int, metavar='N', help='how many periods (default: 12 months or 4 quarters)'
    )
    packing.add_argument(
        '--sign-key',
        metavar='FILE',
        help='sign the proofs and the pack with the ed25519 key in FILE; no key is generated or kept',
    )
    packing.add_argument(
        '-o', '--output', metavar='DIR', help='the pack directory (default konstruct-out/diligence/pack)'
    )
    packing.add_argument(
        '--private',
        metavar='DIR',
        help='where the committed rows are kept, never inside the pack (default: beside it, <pack>-private)',
    )
    packing.add_argument(
        '--warehouse',
        metavar='WAREHOUSE',
        help='DuckDB file or postgresql:// URL, read only (default: discovered)',
    )
    packing.add_argument(
        '--no-model',
        action='store_true',
        help='map each KPI by its names, with no model: the deterministic pack, for CI',
    )
    _claude_options(packing, 'a summary')
    _query_options(packing)

    opening = diligence_action(
        'open', "the company: answer the counterparty's sample requests with the rows they ask for"
    )
    opening.add_argument(
        'requests', metavar='DIR', help='the folder holding the .krequest files the counterparty sent'
    )
    opening.add_argument(
        '--private', metavar='DIR', help='the committed rows (default konstruct-out/diligence/pack-private)'
    )
    opening.add_argument('--json', action='store_true', help='print JSON instead of text')

    checking_pack = diligence_action(
        'verify',
        'the counterparty: check every number of a pack without the data (exits 1 unless every KPI is proved)',
    )
    checking_pack.add_argument('pack', metavar='PACK', help='the pack directory, or its pack.json')
    checking_pack.add_argument(
        '--public-key',
        metavar='KEY',
        help='fail unless signed by this ed25519 public key (64 hexadecimal digits or a PEM file)',
    )
    checking_pack.add_argument(
        '--sample',
        type=int,
        metavar='N',
        help='write a request for N random rows of each proof, beside it, to send to the company',
    )
    checking_pack.add_argument(
        '--method', choices=('both', 'leaves'), default='both', help='with --sample: what is drawn'
    )
    checking_pack.add_argument('--seed', metavar='HEX', help='with --sample: the seed (default: random)')
    checking_pack.add_argument(
        '--data', metavar='DIR', help="the folder of the company's answers (.kopen files) to check"
    )
    checking_pack.add_argument(
        '--accept',
        metavar='CATEGORIES',
        help='accept these categories of what a proof cannot recompute, comma separated (nested, having, ...)',
    )
    checking_pack.add_argument(
        '--allow-unsigned', action='store_true', help='check an unsigned pack instead of failing it'
    )
    checking_pack.add_argument('--json', action='store_true', help='print JSON instead of text')

    matching = diligence_action(
        'match',
        "check the company's customers against the counterparty's own records, by private set intersection",
    )
    match_steps = matching.add_subparsers(
        dest='step', metavar='<step>', title='steps', parser_class=_Parser, required=True
    )

    def match_step(name: str, help_text: str) -> argparse.ArgumentParser:
        step_parser = match_steps.add_parser(
            name,
            help=help_text,
            description=help_text[:1].upper() + help_text[1:] + '.',
            formatter_class=_Help,
            parents=[common],
        )
        step_parser.add_argument(
            '--state',
            default='konstruct-handshake.state',
            metavar='FILE',
            help='where the secret is kept until finish',
        )
        return step_parser

    offering = match_step('offer', 'the company: offer its customers (such as its largest ten), blinded')
    offering.add_argument('--table', metavar='RELATION', help='the relation that lists them')
    offering.add_argument(
        '--column', required=True, metavar='COLUMN', help='the column that identifies a customer'
    )
    offering.add_argument('--file', metavar='FILE', help='a .csv, .tsv or .parquet file instead of a table')
    offering.add_argument('--warehouse', metavar='WAREHOUSE', help='DuckDB file or postgresql:// URL')
    offering.add_argument(
        '--sum', default='revenue', metavar='METRIC', help='what the counterparty totals over the overlap'
    )
    offering.add_argument(
        '--min-overlap', type=int, default=5, metavar='N', help='the smallest overlap shown (default 5)'
    )
    offering.add_argument(
        '--pad', type=int, default=1000, metavar='N', help='round the list up to a multiple of N'
    )
    offering.add_argument('-o', '--output', default='offer.kh', metavar='FILE', help='the offer file')
    _query_options(offering)

    answering = match_step(
        'answer', 'the counterparty: answer with its own records, and the values it totals'
    )
    answering.add_argument('offer', metavar='OFFER', help='the offer file')
    answering.add_argument('--table', metavar='RELATION', help='the relation of your records')
    answering.add_argument(
        '--column', required=True, metavar='COLUMN', help='the column that identifies a customer'
    )
    answering.add_argument(
        '--sum-column', metavar='COLUMN', help='the column of your values to total over the overlap'
    )
    answering.add_argument('--file', metavar='FILE', help='a .csv, .tsv or .parquet file instead of a table')
    answering.add_argument('--warehouse', metavar='WAREHOUSE', help='DuckDB file or postgresql:// URL')
    answering.add_argument(
        '--min-overlap', type=int, default=5, metavar='N', help='the smallest overlap shown (default 5)'
    )
    answering.add_argument('-o', '--output', default='answer.kh', metavar='FILE', help='the answer file')
    _query_options(answering)

    finishing = match_step(
        'finish', 'finish: the company with the answer (writes a receipt), the counterparty with the receipt'
    )
    finishing.add_argument(
        'file', metavar='FILE', help='the answer (the company) or the receipt (the counterparty)'
    )
    finishing.add_argument('-o', '--output', metavar='FILE', help='the company: the receipt to send back')
    finishing.add_argument(
        '--pack', metavar='PACK', help="the counterparty: set the total beside the pack's proven revenue"
    )
    finishing.add_argument('--json', action='store_true', help='print JSON instead of text')
    diligencing.set_defaults(func=cmd_diligence)

    auditing = add('audit', 'check a proof of a metric, without the warehouse (exits 1 when it fails)')
    auditing.add_argument('proof', metavar='PROOF', help='a .kproof file')
    auditing.add_argument(
        '--sample',
        type=int,
        metavar='N',
        help='ask the holder for N random leaves and N points of the total amount: writes a .krequest '
        'file beside the proof, drawn from a seed of your own',
    )
    auditing.add_argument(
        '--method',
        choices=('both', 'units', 'leaves'),
        default='both',
        help='with --sample: draw leaves chosen uniformly (which bound how many are bad) and points of '
        'the total amount (which bound a node that states a large sum) (both, the default), or leaves only. '
        'units alone is refused: points do not find an error towards zero',
    )
    auditing.add_argument(
        '--seed',
        metavar='HEX',
        help='with --sample: the seed, 32 to 128 hexadecimal digits, chosen after the proof was '
        'published and unknown to the holder (default: random)',
    )
    auditing.add_argument(
        '--accept-unchecked',
        action='store_true',
        help='accept every category of what cannot be checked on an opened row (a share or filter that '
        'cannot be evaluated here, a condition no row decides), which the output names; by default such a '
        'proof fails. The result formula is always derived and never accepted. Prefer --accept',
    )
    auditing.add_argument(
        '--accept',
        metavar='CATEGORIES',
        help='accept only these categories, comma separated (having, window, limit, distinct, nested, '
        'share, filter, condition), as the failed check lists them',
    )
    auditing.add_argument(
        '--data',
        metavar='DIR',
        help="the folder the holder's answer (a .kopen file) is in: check the rows it opens against the "
        'request issued earlier',
    )
    auditing.add_argument(
        '--public-key',
        metavar='KEY',
        help='fail unless the proof is signed by this ed25519 public key (64 hexadecimal digits, or a PEM '
        'public key file); never printed',
    )
    auditing.add_argument(
        '--code',
        action='store_true',
        help="also compare the proof's formula with this project's code as it is now, and say what changed",
    )
    _query_options(auditing)
    auditing.set_defaults(func=cmd_audit)

    receipting = add('receipts', 'record what an answer rests on, and check later whether it still holds')
    actions = receipting.add_subparsers(
        dest='action', metavar='<action>', title='actions', parser_class=_Parser, required=True
    )

    def action(name: str, help_text: str) -> argparse.ArgumentParser:
        key = f'receipts {name}'
        return actions.add_parser(
            name,
            help=help_text,
            description=help_text[:1].upper() + help_text[1:] + '.',
            epilog=_examples(key) if key in EXAMPLES else None,
            formatter_class=_Help,
            parents=[common],
        )

    issuing = action('issue', 'record what an answer rests on, and print a citation for it')
    issuing.add_argument(
        'ref',
        nargs='+',
        metavar='NAME',
        help='a column, relation, exposure or business term the answer rests on',
    )
    issuing.add_argument('--question', metavar='TEXT', help='the question answered, recorded as given')
    issuing.add_argument('--answer', metavar='TEXT', help='the answer given, recorded as given')
    _query_options(issuing)
    showing = action('show', 'print one receipt as it was issued')
    showing.add_argument('id', metavar='ID', help='a receipt id, or the start of one')
    showing.add_argument('--json', action='store_true', help='print JSON instead of text')
    showing.add_argument(
        '--graph',
        metavar='FILE',
        help='use the receipts beside this graph.json instead of finding konstruct-out',
    )
    checking = action('check', 'whether what each receipt rests on still holds (exits 1 when one does not)')
    checking.add_argument('id', nargs='*', metavar='ID', help='only these receipts (default: every one)')
    checking.add_argument(
        '--no-history', action='store_true', help='do not read git history to say who changed what'
    )
    checking.add_argument(
        '--no-refresh',
        action='store_true',
        help='do not update a graph older than its inputs first; receipts are then unchecked',
    )
    checking.add_argument('--json', action='store_true', help='print JSON instead of text')
    checking.add_argument(
        '--graph', metavar='FILE', help='use this graph.json instead of finding konstruct-out'
    )
    checking.add_argument('--no-build', action='store_true', help='fail rather than build a missing graph')
    checking.set_defaults(refresh=False)
    receipting.set_defaults(func=cmd_receipts)

    contracting = add('contract', 'test the claims of an ODCS data contract against the graph')
    contract_actions = contracting.add_subparsers(
        dest='action', metavar='<action>', title='actions', parser_class=_Parser, required=True
    )
    contract_checking = contract_actions.add_parser(
        'check',
        help='test each claim of a contract (exits 1 when one is contradicted)',
        description='Test each claim of a contract (exits 1 when one is contradicted).',
        epilog=_examples('contract check'),
        formatter_class=_Help,
        parents=[common],
    )
    contract_checking.add_argument(
        'file', metavar='FILE', help='an ODCS contract, one YAML document or several (- reads standard input)'
    )
    contract_checking.add_argument(
        '--strict', action='store_true', help='also exit 1 for a claim nothing in the graph supports'
    )
    _query_options(contract_checking)
    contracting.set_defaults(func=cmd_contract)

    handshaking = add(
        'handshake',
        'learn how many customers two organisations share, without either showing a list',
    )
    steps = handshaking.add_subparsers(
        dest='action', metavar='<step>', title='steps', parser_class=_Parser, required=True
    )

    def step(name: str, help_text: str) -> argparse.ArgumentParser:
        key = f'handshake {name}'
        return steps.add_parser(
            name,
            help=help_text,
            description=help_text[:1].upper() + help_text[1:] + '.',
            epilog=_examples(key) if key in EXAMPLES else None,
            formatter_class=_Help,
            parents=[common],
        )

    def data(command: argparse.ArgumentParser) -> None:
        command.add_argument('--table', metavar='TABLE', help='the relation that holds the identifiers')
        command.add_argument('--column', metavar='COLUMN', help='the column that identifies one instance')
        command.add_argument('--sum-column', metavar='COLUMN', help='the column to total over the overlap')
        command.add_argument('--file', metavar='FILE', help='read a .csv, .tsv or .parquet file instead')
        command.add_argument(
            '--warehouse',
            metavar='PATH|URL',
            help="a DuckDB file or a postgresql:// URL (default: the project's warehouse)",
        )
        command.add_argument(
            '--state',
            metavar='FILE',
            default='konstruct-handshake.state',
            help='where this side keeps its secret until it finishes (default: konstruct-handshake.state)',
        )
        command.add_argument(
            '--deadline', type=_whole(1), metavar='SECONDS', default=3600, help='most a step may take'
        )
        command.add_argument('--json', action='store_true', help='print JSON instead of text')
        command.add_argument(
            '--graph', metavar='FILE', help='use this graph.json instead of finding konstruct-out'
        )
        command.add_argument(
            '--refresh', action='store_true', help='update the graph first if its inputs changed'
        )
        command.add_argument('--no-build', action='store_true', help='fail rather than build a missing graph')

    def sizes(command: argparse.ArgumentParser, pad: int | None = 1000) -> None:
        command.add_argument(
            '--pad',
            type=_whole(1),
            metavar='N',
            default=pad,
            help='round the list up to a multiple of N (default: ' + ('1000' if pad else "the offer's") + ')',
        )
        command.add_argument(
            '--min-overlap',
            type=_whole(1),
            metavar='N',
            default=10,
            help='withhold an overlap smaller than N (default: 10)',
        )
        command.add_argument(
            '--normalise',
            metavar='SPEC',
            help='how identifiers are written: exact, text, email, email+plus, email+dots, '
            'email+plus+dots, phone or phone:44 (default: from the key name)',
        )

    starting = step('start', 'make an offer: your identifiers blinded by a secret, in a file to send')
    starting.add_argument(
        '--entity', required=True, metavar='NAME', help='what the identifiers identify, e.g. customer'
    )
    starting.add_argument(
        '--key', metavar='COLUMN', help='the entity column that identifies one instance, e.g. email'
    )
    starting.add_argument(
        '--sum', metavar='METRIC', help='ask the other side to total this metric over the overlap'
    )
    starting.add_argument(
        '-o', '--output', metavar='FILE', default='offer.kh', help='the offer file (default: offer.kh)'
    )
    starting.add_argument(
        '--valid-for',
        metavar='DURATION',
        default='7d',
        help='how long it can be answered: 7d, 12h, 30m (default: 7d)',
    )
    data(starting)
    sizes(starting)
    answering = step('answer', 'answer an offer: your identifiers blinded, and theirs blinded again')
    answering.add_argument('offer', metavar='FILE', help='the offer file')
    answering.add_argument('--key', metavar='COLUMN', help="your entity's column (default: the offer's key)")
    answering.add_argument('--sum', metavar='METRIC', help="your metric to total (default: the offer's)")
    answering.add_argument('--no-sum', action='store_true', help='answer without sending values')
    answering.add_argument(
        '--scale',
        type=_whole(0),
        metavar='N',
        default=2,
        help='decimal places kept of each value (default: 2)',
    )
    answering.add_argument(
        '-o', '--output', metavar='FILE', default='answer.kh', help='the answer file (default: answer.kh)'
    )
    data(answering)
    sizes(answering, None)
    finishing = step('finish', 'read an answer or a receipt, learn the result and delete the secret')
    finishing.add_argument('file', metavar='FILE', help='an answer, or a receipt')
    finishing.add_argument(
        '-o',
        '--output',
        metavar='FILE',
        help='with an answer: write a receipt that tells them the count and the sum',
    )
    finishing.add_argument('--state', metavar='FILE', default='konstruct-handshake.state', help='your secret')
    finishing.add_argument(
        '--deadline', type=_whole(1), metavar='SECONDS', default=3600, help='most a step may take'
    )
    finishing.add_argument('--json', action='store_true', help='print JSON instead of text')
    handshaking.set_defaults(func=cmd_handshake)

    pledging = add(
        'pledge',
        'learn whether two lenders hold the same collateral, and how much, without either showing its schedule',
    )
    pledge_steps = pledging.add_subparsers(
        dest='action', metavar='<step>', title='steps', parser_class=_Parser, required=True
    )

    def pledge_step(name: str, help_text: str) -> argparse.ArgumentParser:
        key = f'pledge {name}'
        command = pledge_steps.add_parser(
            name,
            help=help_text,
            description=help_text[:1].upper() + help_text[1:] + '.',
            epilog=_examples(key) if key in EXAMPLES else None,
            formatter_class=_Help,
            parents=[common],
        )
        command.add_argument('--json', action='store_true', help='print JSON instead of text')
        return command

    def collateral(command: argparse.ArgumentParser) -> None:
        command.add_argument(
            'schedule', metavar='SCHEDULE', help='the schedule: a .csv, .tsv or .parquet file'
        )
        schedule_reading(command)

    def schedule_reading(command: argparse.ArgumentParser) -> None:
        command.add_argument(
            '--key',
            action='append',
            metavar='KIND[=COLUMNS]',
            help='a key each asset is known by: vin, invoice, invoice-number, invoice-amount, equipment or '
            'generic, read from the columns of its fields or those named (vin=vehicle_id, '
            'invoice=debtor,number,amount,date, equipment=make,serial); repeat for several',
        )
        command.add_argument('--advanced', metavar='COLUMN', help='the amount advanced against each asset')
        kinds = command.add_mutually_exclusive_group()
        kinds.add_argument(
            '--kind', choices=('vehicle', 'invoice', 'equipment', 'other'), help='the kind of every asset'
        )
        kinds.add_argument('--kind-column', metavar='COLUMN', help="the column that gives each asset's kind")
        command.add_argument(
            '--scale',
            type=_whole(0),
            metavar='N',
            default=2,
            help='decimal places kept of each amount (default: 2)',
        )

    def signing(command: argparse.ArgumentParser, help_text: str, required: bool = False) -> None:
        command.add_argument(
            '--sign-key',
            metavar='FILE',
            required=required,
            help=help_text + ' (64 hexadecimal digits, a PKCS#8 PEM or 32 raw bytes); no key is '
            'generated or kept',
        )

    def secret(command: argparse.ArgumentParser) -> None:
        command.add_argument(
            '--state',
            metavar='FILE',
            default='konstruct-pledge.state',
            help='where this lender keeps its secret until it finishes (default: konstruct-pledge.state)',
        )
        command.add_argument(
            '--deadline', type=_whole(1), metavar='SECONDS', default=3600, help='most a step may take'
        )

    def bounds(command: argparse.ArgumentParser, pad: int | None) -> None:
        command.add_argument(
            '--pad',
            type=_whole(1),
            metavar='N',
            default=pad,
            help='round the number of assets up to a multiple of N (default: '
            + (str(pad) if pad else "the offer's")
            + ')',
        )
        command.add_argument(
            '--min-overlap',
            type=_whole(1),
            metavar='N',
            default=1,
            help='withhold a count smaller than N (default: 1)',
        )
        command.add_argument('--facility', metavar='NAME', help='your facility, written into the receipt')
        command.add_argument(
            '--reveal-matches',
            action='store_true',
            help='the lender that offers learns which of its own assets are shared, '
            'only if both lenders give this option; recorded in the signed receipt',
        )

    pledge_checking = pledge_step(
        'check', 'read a schedule locally: its keys, those refused and those repeated'
    )
    collateral(pledge_checking)
    offering = pledge_step('offer', 'make an offer: your keys blinded by a secret, in a file to send')
    collateral(offering)
    offering.add_argument('--borrower', metavar='NAME', help='the borrower, as both lenders name it')
    offering.add_argument('--no-sum', action='store_true', help="do not ask for the other lender's amounts")
    offering.add_argument(
        '--valid-for',
        metavar='DURATION',
        default='7d',
        help='how long it can be answered: 7d, 12h, 30m (default: 7d)',
    )
    offering.add_argument(
        '-o', '--output', metavar='FILE', default='offer.kp', help='the offer file (default: offer.kp)'
    )
    offering.add_argument(
        '--counterparty',
        action='append',
        metavar='NAME',
        help='make one offer for each lender named, into --round (repeat for each)',
    )
    offering.add_argument(
        '--round',
        metavar='DIR',
        default='pledge-round',
        help='with --counterparty: the directory of the offers, secrets and index (default: pledge-round)',
    )
    signing(
        offering,
        'the ed25519 key the receipt will be signed with: the offer names its public key, and the '
        'other lender countersigns only a receipt it signed',
        required=True,
    )
    secret(offering)
    bounds(offering, 100)
    pledge_answering = pledge_step(
        'answer', 'answer an offer: your assets blinded, and their keys blinded again'
    )
    pledge_answering.add_argument('offer', metavar='OFFER', help='the offer file')
    collateral(pledge_answering)
    pledge_answering.add_argument('--no-sum', action='store_true', help='send no amounts, even if asked')
    pledge_answering.add_argument(
        '-o', '--output', metavar='FILE', default='answer.kp', help='the answer file (default: answer.kp)'
    )
    secret(pledge_answering)
    bounds(pledge_answering, None)
    pledge_finishing = pledge_step(
        'finish', 'read an answer or a receipt, learn the result and delete the secret'
    )
    pledge_finishing.add_argument('file', metavar='FILE', nargs='?', help='an answer, or a receipt')
    pledge_finishing.add_argument(
        '-o',
        '--output',
        metavar='FILE',
        help='write the receipt, signed, or the receipt received, countersigned',
    )
    signing(pledge_finishing, 'sign with the ed25519 key in FILE, the one the offer was made with')
    pledge_finishing.add_argument(
        '--round', metavar='DIR', help='finish every answer that has come back in a round made by offer'
    )
    secret(pledge_finishing)
    pledge_verifying = pledge_step(
        'verify', 'check a receipt: its id, its signatures and, with --schedule, the schedule'
    )
    pledge_verifying.add_argument('receipt', metavar='RECEIPT', help='the receipt file')
    pledge_verifying.add_argument(
        '--starter-key',
        metavar='KEY',
        help='fail unless the lender that offered signed with this ed25519 public key (64 hexadecimal '
        'digits or a PEM file)',
    )
    pledge_verifying.add_argument(
        '--answerer-key',
        metavar='KEY',
        help='fail unless the lender that answered countersigned with this ed25519 public key',
    )
    pledge_verifying.add_argument(
        '--schedule',
        dest='with_schedule',
        metavar='FILE',
        help='a schedule to check against a commitment, read with the --key, --advanced, --kind or '
        '--kind-column and --scale it was offered or answered with',
    )
    pledge_verifying.add_argument(
        '--opening', metavar='HEX', help="with --schedule: the offer's or answer's opening"
    )
    schedule_reading(pledge_verifying)
    pledging.set_defaults(func=cmd_pledge)

    attesting = add(
        'attest',
        "a period of Konstruct's agent runs in one signed ledger: measured, verified and sampled by anyone",
    )
    attest_actions = attesting.add_subparsers(
        dest='action', metavar='<action>', title='actions', parser_class=_Parser, required=True
    )

    def attest_action(name: str, help_text: str) -> argparse.ArgumentParser:
        key = f'attest {name}'
        command = attest_actions.add_parser(
            name,
            help=help_text,
            description=help_text[:1].upper() + help_text[1:] + '.',
            epilog=_examples(key) if key in EXAMPLES else None,
            formatter_class=_Help,
            parents=[common],
        )
        command.add_argument('--json', action='store_true', help='print JSON instead of text')
        command.add_argument(
            '--deadline',
            type=_whole(1),
            metavar='SECONDS',
            default=3600,
            help='most the reading may take (default: 3600)',
        )
        return command

    def run_records(command: argparse.ArgumentParser, help_text: str) -> None:
        command.add_argument('--receipts', action='append', metavar='DIR', help=help_text)

    attest_building = attest_action(
        'build',
        "measure a period's run records into a ledger, and sign and write it with --sign-key",
    )
    attest_building.add_argument(
        '--from', dest='start', required=True, metavar='DAY', help='the first day of the period, YYYY-MM-DD'
    )
    attest_building.add_argument(
        '--to', dest='end', required=True, metavar='DAY', help='the last day of the period, YYYY-MM-DD'
    )
    run_records(
        attest_building,
        'a directory of run records, or one record (default: konstruct-out/runs/); repeat for several',
    )
    attest_building.add_argument(
        '--sign-key',
        metavar='FILE',
        help='sign with the ed25519 key in FILE (64 hexadecimal digits, a PKCS#8 PEM or 32 raw bytes) '
        'and write the ledger; no key is generated or kept. Without it nothing is written',
    )
    attest_building.add_argument(
        '-o',
        '--output',
        metavar='FILE',
        help='where to write the signed ledger (default: konstruct-out/attest/ledger.json)',
    )
    attest_verifying = attest_action(
        'verify',
        'anyone: check a ledger or a sample without the run records (exits 1 when a check fails, 3 when all '
        'hold but no --public-key pins the signer)',
    )
    attest_verifying.add_argument('file', metavar='FILE', help='the ledger or the sample')
    attest_verifying.add_argument(
        '--public-key',
        metavar='KEY',
        help='fail unless signed by this ed25519 public key (64 hexadecimal digits or a PEM file)',
    )
    run_records(
        attest_verifying,
        "a ledger's run records: recompute every leaf and measure, and find any record of the period "
        'missing from it; repeat for several',
    )
    attest_verifying.add_argument(
        '--seed',
        metavar='TEXT',
        help='for a sample: fail unless it was drawn with this seed, the one you chose',
    )
    attest_verifying.add_argument(
        '--ledger',
        metavar='FILE',
        help='for a sample: fail unless it was drawn from this ledger, the one you received (one '
        'key may sign several ledgers of a period)',
    )
    attest_verifying.add_argument(
        '--allow-unpinned',
        action='store_true',
        help='exit 0 when every check holds though no --public-key pins the signer (exit 3 otherwise)',
    )
    attest_sampling = attest_action(
        'sample',
        "draw runs from a ledger with a seed of your own, and write each with its record's measured "
        'part and its path',
    )
    attest_sampling.add_argument('ledger', metavar='LEDGER', help='the signed ledger')
    attest_sampling.add_argument(
        '--size',
        type=_whole(1),
        required=True,
        metavar='N',
        help='points of the money at stake to draw (--by value), or runs (--by uniform); at most 1000',
    )
    attest_sampling.add_argument(
        '--by',
        choices=('value', 'uniform'),
        default='value',
        help='value: monetary unit sampling by money at stake, which never draws a run with none, '
        'such as an agent run; uniform: runs alike (default: value)',
    )
    attest_sampling.add_argument(
        '--seed',
        required=True,
        metavar='TEXT',
        help='at least 16 bytes of your own text, chosen after you received the signed ledger, or a '
        "public beacon published after it was signed: the draw is the root's and this text's, so "
        "the ledger's maker cannot choose it",
    )
    attest_sampling.add_argument(
        '--full',
        action='store_true',
        help="write each run's whole record (its rows, SQL, question and patch), not only the "
        'numbers it stated and the cells they were computed from',
    )
    run_records(attest_sampling, 'the run records (default: konstruct-out/runs/); repeat for several')
    attest_sampling.add_argument(
        '-o',
        '--output',
        metavar='FILE',
        help='where to write the sample (default: konstruct-out/attest/sample.json)',
    )
    attesting.set_defaults(func=cmd_attest)

    mcp = add('mcp', 'run the MCP server on stdio (for agent configuration, not interactive use)')
    mcp.add_argument(
        '--no-prompts', action='store_true', help='offer the tools and resources without the workflow prompts'
    )
    mcp.set_defaults(func=cmd_mcp)

    plugins = add('plugins', 'list installed plugins and whether each runs for this project')
    plugins.add_argument('--json', action='store_true', help='print JSON instead of text')
    plugins.set_defaults(func=cmd_plugins)
    return root


def main(argv: Sequence[str] | None = None) -> int:
    global _help_style, _given
    _given = list(sys.argv[1:] if argv is None else argv)
    _help_style = style_for(sys.stdout, False if _no_colour() else None)
    if _help_style.width is None:
        # Help is prose: piped, it keeps the 80 columns argparse would give it.
        _help_style = dataclasses.replace(_help_style, width=80)
    arguments = parser()
    args = arguments.parse_args(_given)
    from konstruct.engine.trust import trusting

    defaults = (
        ('project', '.'),
        ('no_color', False),
        ('verbose', False),
        ('quiet', False),
        ('no_plugins', False),
        ('trust_config', False),
    )
    for name, default in defaults:
        if not hasattr(args, name):
            setattr(args, name, default)
    console = Console(colour=False if args.no_color else None, quiet=args.quiet, verbose=args.verbose)
    if not getattr(args, 'func', None):
        console.print(arguments.format_help().rstrip())
        return 2
    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        format='konstruct: %(message)s',
        stream=sys.stderr,
    )
    try:
        with trusting(args.trust_config):
            code: int = args.func(args, console)
    except Exception as error:
        # The error types are imported only when one is raised: importing them up front would
        # load the whole build (and sqlglot) for every command, `--help` included.
        from konstruct.analysis.query import QueryError
        from konstruct.engine.config import ConfigError
        from konstruct.interfaces.skill import InstallError
        from konstruct.outputs.export import ExportError

        if isinstance(error, QueryError):
            console.error(str(error), hint=error.hint, suggestions=error.suggestions)
            return 1
        if isinstance(error, UsageError):
            console.error(str(error))
            return 2
        if isinstance(error, (ConfigError, InstallError, ExportError, FormatError)):
            console.error(str(error))
            return 1
        if isinstance(error, BrokenPipeError):
            # The reader went away (`konstruct list | head`); stop quietly, as other tools do.
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, sys.stdout.fileno())
            return 0
        raise
    except KeyboardInterrupt:
        return 130
    return code


if __name__ == '__main__':
    sys.exit(main())

"""Data made from a project's own dbt seeds, for ``konstruct verify --effect --base REF --seeds``.

A pull request's data effect needs data, and a warehouse needs secrets that a pull request should
not reach. The seeds are already in the repository. This module builds two DuckDB files in a
temporary directory, one for the base and one for the head: each holds the dbt seeds and the dbt
models that the measured models are built from, every one from its files as they are on that side
(a file the change does not touch is the same on both), rendered by Konstruct's own sandbox rather
than by dbt. Comparing the measured model in the two files then includes every change on its way,
not only the change to the model itself.

Nothing outside the project and its git history is read, and nothing outside the temporary directory
is written:

* a seed is copied, in Python, into the temporary directory before DuckDB reads it, and only when
  it is a regular file inside the project that no component of its path is a symbolic link to, so
  a change cannot point a seed at another file on the machine, and no character of its name is
  read as a pattern;
* DuckDB may then reach that directory alone (``allowed_directories``), with access to files, URLs
  and extensions otherwise off and its configuration locked, so neither a seed read nor a model's
  SQL reaches anything else;
* each model is one query that only reads (:func:`konstruct.analysis.verify.read_only_query`), and
  the database file has a fixed name, attached under the project's database name, which must be a
  plain name;
* the build runs with a memory limit, a few threads and a time limit.

A model that cannot be built so (its Jinja renders only with dbt's artefacts, it calls a macro the
sandbox could not render, its SQL is not one query) is left out and named in the notes, and a change
that reads it says the table is missing.
"""

from __future__ import annotations

import contextlib
import os
import re
import stat
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from konstruct.core.graph import Graph, Node

if TYPE_CHECKING:
    import duckdb

    from konstruct.analysis.diff import Context

__all__ = ['SeedData', 'inside', 'lock', 'read_seed', 'seed_data']

MEMORY_LIMIT = '2GB'
"""The most memory one side's build may use."""
THREADS = 2
"""The threads it may use."""
SPILL_LIMIT = '1GB'
"""The most it may write to disk past its memory limit."""
SECONDS = 300.0
"""How long one side's build may take before it is stopped."""
SEED_BYTES = 256 << 20
"""The most bytes of one seed that is loaded, sized before it is read or copied."""
SEEDS_BYTES = 1 << 30
"""The most bytes of all the seeds one side loads; a seed past it is not loaded."""
DISK_LIMIT = 1 << 30
WATCH_SECONDS = 0.1
"""How often the size of a side's database is looked at while a statement runs."""
"""The most bytes one side's database file may hold: past it, no further model is built."""
_NAME = re.compile(r'[A-Za-z_][A-Za-z0-9_$]*')
"""A database or schema name used as it is: a plain name, never a path."""
_UNRENDERED = re.compile(r'\bkonstruct_macro\s*\(', re.IGNORECASE)
"""A call the sandbox renders for a macro it could not render (``konstruct_macro(a, b)``)."""
_SAFE_DIRECTORY = re.compile(r'[A-Za-z0-9_./-]+')
"""A directory DuckDB is given: no character it reads as a pattern."""


@dataclass
class SeedData:
    """The two DuckDB files of a change, made from the project's seeds."""

    base: Path
    """The data as the base builds it."""
    head: Path
    """The data as the head builds it."""
    catalog: str
    """The database name the models' SQL names, under which each file is attached."""
    notes: list[str] = field(default_factory=list)
    """What could not be loaded or built, and why."""
    built: dict[str, set[str]] = field(default_factory=dict)
    """For each side (``base``, ``head``), the relations it holds, by relation name."""

    max_rows: int = 1_000_000
    """The most rows :meth:`read` returns of a relation."""
    sampled: set[str] = field(default_factory=set)
    """The relations :meth:`read` returned only the first ``max_rows`` rows of, at either side."""
    deadline: float | None = None
    """When every :meth:`read` of the data effect must be done by (``time.monotonic``): one
    deadline for all of them, set by the first read to :data:`SECONDS` from then."""

    def read(self, side: str, relation: str) -> tuple[list[str], list[tuple[Any, ...]]]:
        """The rows of ``relation`` (``catalog.schema.table``) as ``side`` built it, at most
        ``max_rows`` of them, in the order of every column, so both sides keep the same rows of
        a relation the change leaves alone; a relation with more is named in ``sampled``."""
        import duckdb

        parts = relation.split('.')
        if relation not in self.built.get(side, set()) or len(parts) != 3:
            raise LookupError(f'{relation} could not be built at the {side} from the seeds')
        if self.deadline is None:
            self.deadline = time.monotonic() + SECONDS
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise LookupError(
                f'reading {relation} at the {side} was stopped: the data effect took {SECONDS:.0f} s'
            )
        con = duckdb.connect()
        # Sorting by every column is as heavy as building, so the reads share one time limit.
        timer = threading.Timer(left, con.interrupt)
        timer.start()
        try:
            con.execute(f'ATTACH {_literal(str(getattr(self, side)))} AS {_name(self.catalog)} (READ_ONLY)')
            lock(con, Path(getattr(self, side)).parent)
            cursor = con.execute(
                f'SELECT * FROM {".".join(_name(p) for p in parts)} ORDER BY ALL LIMIT {int(self.max_rows) + 1}'
            )
            rows = cursor.fetchall()
            if len(rows) > self.max_rows:
                self.sampled.add(relation)
                rows = rows[: self.max_rows]
            return [d[0].lower() for d in cursor.description], rows
        except duckdb.InterruptException as error:
            raise LookupError(
                f'reading {relation} at the {side} was stopped after {SECONDS:.0f} s'
            ) from error
        finally:
            timer.cancel()
            con.close()


def seed_data(
    graph: Graph,
    root: Path,
    directory: Path,
    measured: Iterable[Node],
    texts: Callable[[Node, str], str | None],
    *,
    max_rows: int = 1_000_000,
) -> SeedData:
    """The base's and the head's data for the relations ``measured``, in ``directory``: each built
    from the project's dbt seeds and the dbt models upstream of them, with ``texts(node, side)``
    giving a seed's or model's file as it is on ``side`` (``base`` or ``head``), or None where it
    does not exist there. :meth:`SeedData.read` returns at most ``max_rows`` rows of a relation.

    Raises:
        LookupError: The project has no dbt seed to start from, or its database name is not a
            plain name.
    """
    from konstruct.analysis.diff import Context

    directory = directory.resolve()
    if not _SAFE_DIRECTORY.fullmatch(str(directory)):
        raise LookupError(f'the temporary directory {directory} has characters DuckDB reads as a pattern')
    needed = _upstream(graph, measured)
    seeds = sorted((n for n in needed if n.kind == 'seed'), key=lambda n: n.id)
    if not any(n.kind == 'seed' and 'dbt' in n.origins for n in graph.relations()):
        raise LookupError('the project has no dbt seeds to build the data from')
    names = {str(n.relation).split('.')[0] for n in needed if n.relation}
    catalog = sorted(names)[0] if names else str(graph.meta.get('default_catalog') or 'main')
    if not _NAME.fullmatch(catalog):
        raise LookupError(f'the database name {catalog!r} is not a plain name, so no seed data is built')
    result = SeedData(directory / 'base.duckdb', directory / 'head.duckdb', catalog, max_rows=max_rows)
    context = Context(graph, Path(root))
    models = [m for m in _ordered(graph, needed) if m.kind != 'seed']
    for side in ('base', 'head'):
        result.built[side] = _build(result, side, context, seeds, models, texts)
    return result


def _upstream(graph: Graph, measured: Iterable[Node]) -> list[Node]:
    """The dbt seeds and models ``measured`` are built from, themselves included."""
    found: dict[str, Node] = {}
    pending = list(measured)
    while pending:
        node = pending.pop()
        if node.id in found or 'dbt' not in node.origins or node.kind not in ('seed', 'model', 'snapshot'):
            continue
        found[node.id] = node
        for edge in graph.in_edges(node.id, 'feeds'):
            source = graph.nodes.get(edge.source)
            if source is not None and source.kind == 'column':
                source = graph.parent_of(source)
            if source is not None:
                pending.append(source)
    return list(found.values())


def _ordered(graph: Graph, nodes: list[Node]) -> list[Node]:
    """``nodes``, each after those of them it reads."""
    wanted = {n.id: n for n in nodes}
    done: set[str] = set()
    seen: set[str] = set()
    ordered: list[Node] = []
    # Depth first without recursion: a model is placed once every model it reads is.
    pending = [(node_id, False) for node_id in sorted(wanted, reverse=True)]
    while pending:
        node_id, ready = pending.pop()
        if ready:
            if node_id not in done:
                done.add(node_id)
                ordered.append(wanted[node_id])
            continue
        if node_id in seen:
            continue
        seen.add(node_id)
        pending.append((node_id, True))
        for edge in graph.in_edges(node_id, 'feeds'):
            source = graph.nodes.get(edge.source)
            if source is not None and source.kind == 'column':
                source = graph.parent_of(source)
            if source is not None and source.id in wanted and source.id not in seen:
                pending.append((source.id, False))
    return ordered


def inside(root: Path, relative: str) -> Path | None:
    """``root / relative`` when it is a regular file inside ``root`` that no symbolic link on the
    way leads to, and not in ``.git``, else None."""
    top = root.resolve()
    candidate = Path(os.path.normpath(top / relative))
    if not candidate.is_relative_to(top):
        return None
    parts = candidate.relative_to(top).parts
    if not parts or any(part.lower() == '.git' for part in parts):
        return None
    for index in range(len(parts)):
        try:
            mode = os.lstat(top.joinpath(*parts[: index + 1])).st_mode
        except OSError:
            return None
        if stat.S_ISLNK(mode):
            return None
    return candidate if stat.S_ISREG(os.lstat(candidate).st_mode) else None


def read_seed(root: Path, relative: str, limit: int | None = None) -> bytes | None:
    """The bytes of the seed at ``relative`` when :func:`inside` takes it, opened so that a link
    put in its place after the check is not followed.

    Raises:
        konstruct.analysis.diff.FileTooLarge: The seed holds more than ``limit`` bytes.
    """
    from konstruct.analysis.diff import FileTooLarge

    path = inside(root, relative)
    if path is None:
        return None
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
    except OSError:
        return None
    with os.fdopen(descriptor, 'rb') as file:
        status = os.fstat(file.fileno())
        if not stat.S_ISREG(status.st_mode):
            return None
        if limit is not None and status.st_size > limit:
            raise FileTooLarge(status.st_size)
        return file.read(limit + 1 if limit is not None else -1)


def _literal(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def _name(part: str) -> str:
    return '"' + part.replace('"', '""') + '"'


def lock(con: duckdb.DuckDBPyConnection, directory: Path) -> None:
    """Let ``con`` reach ``directory`` alone, with a memory limit and a few threads, and lock its
    configuration, so no SQL run on it reaches a file, URL or extension elsewhere or changes that.
    Call it before ``con`` reads anything."""
    con.execute(f'SET memory_limit = {_literal(MEMORY_LIMIT)}')
    con.execute(f'SET threads = {THREADS}')
    # What spills past the memory limit goes into the directory, and only so far: a join that
    # multiplies rows stops the build rather than fill the disk.
    con.execute(f'SET temp_directory = {_literal(str(directory / "spill"))}')
    con.execute(f'SET max_temp_directory_size = {_literal(SPILL_LIMIT)}')
    con.execute(f'SET allowed_directories = [{_literal(str(directory) + "/")}]')
    for setting in ('autoinstall_known_extensions', 'autoload_known_extensions', 'enable_external_access'):
        con.execute(f'SET {setting} = false')
    con.execute('SET lock_configuration = true')


def _build(
    result: SeedData,
    side: str,
    context: Context,
    seeds: list[Node],
    models: list[Node],
    texts: Callable[[Node, str], str | None],
) -> set[str]:
    import duckdb

    graph = context.graph
    path = getattr(result, side)
    directory = path.parent
    from konstruct.analysis.diff import FileTooLarge

    copies: list[tuple[Node, Path]] = []
    total = 0
    for index, seed in enumerate(seeds):
        try:
            text = texts(seed, side)
        except FileTooLarge as error:
            result.notes.append(
                f'the seed {graph.label(seed)} is larger than {SEED_BYTES:,} bytes at the {side} '
                f'({error.size:,}), so it is not loaded'
            )
            continue
        if text is not None:
            total += len(text.encode('utf-8'))
            if total > SEEDS_BYTES:
                result.notes.append(
                    f'the seed {graph.label(seed)} is not loaded at the {side}: with it the seeds '
                    f'would be past {SEEDS_BYTES:,} bytes'
                )
                continue
        if text is None:
            if side == 'head':
                result.notes.append(
                    f'the seed {graph.label(seed)} is not a file inside the project reached through no '
                    'link, so it is not loaded'
                )
            continue
        copy = directory / f'{side}_seed_{index}.csv'
        copy.write_text(text, encoding='utf-8')
        copies.append((seed, copy))
    built: set[str] = set()
    con = duckdb.connect()
    # The timer stops a statement that runs past the limit; the deadline stops the side between
    # statements, where an interrupt finds nothing running.
    deadline = time.monotonic() + SECONDS
    timer = threading.Timer(SECONDS, con.interrupt)
    timer.start()
    # The watcher stops a statement whose writes take the database past its limit while it runs
    # (one CREATE can write hundreds of megabytes before the next check between models).
    done = threading.Event()
    full = threading.Event()

    def watch() -> None:
        while not done.wait(WATCH_SECONDS):
            with contextlib.suppress(OSError):
                if sum(f.stat().st_size for f in directory.glob(f'{path.name}*')) > DISK_LIMIT:
                    full.set()
                    con.interrupt()
                    return

    watcher = threading.Thread(target=watch, daemon=True)
    watcher.start()

    def check() -> None:
        if full.is_set() or (path.is_file() and path.stat().st_size > DISK_LIMIT):
            raise _Full
        if time.monotonic() > deadline:
            raise duckdb.InterruptException('the time limit was reached')

    try:
        con.execute(f'ATTACH {_literal(str(path))} AS {_name(result.catalog)}')
        con.execute(f'USE {_name(result.catalog)}')
        lock(con, directory)
        for seed, copy in copies:
            parts = str(seed.relation).split('.')
            if len(parts) != 3 or parts[0] != result.catalog or not _NAME.fullmatch(parts[1]):
                result.notes.append(
                    f'the seed {graph.label(seed)} is in another database, so it is not loaded'
                )
                continue
            options = _seed_options(context, seed)
            check()
            con.execute(f'CREATE SCHEMA IF NOT EXISTS {_name(parts[1])}')
            con.execute(
                f'CREATE TABLE {_name(parts[1])}.{_name(parts[2])} AS '
                f'SELECT * FROM read_csv({_literal(str(copy))}, header = true{options})'
            )
            built.add(str(seed.relation))
        for model in models:
            check()
            problem = _model(con, context, model, texts(model, side), result.catalog)
            if problem is None:
                built.add(str(model.relation))
            elif side == 'head' or problem != 'its file does not exist on this side':
                note = f'{graph.label(model)} could not be built from the seeds at the {side}: {problem}'
                if note not in result.notes:
                    result.notes.append(note)
    except duckdb.InterruptException:
        if full.is_set():
            result.notes.append(
                f'building the seed data at the {side} was stopped once its database passed '
                f'{DISK_LIMIT >> 20:,} MB'
            )
        else:
            result.notes.append(f'building the seed data at the {side} was stopped after {SECONDS:.0f} s')
    except _Full:
        result.notes.append(
            f'building the seed data at the {side} was stopped once its database passed '
            f'{DISK_LIMIT >> 20:,} MB'
        )
    finally:
        done.set()
        timer.cancel()
        con.close()
    return built


class _Full(Exception):
    """A side's database file passed :data:`DISK_LIMIT`."""


def _seed_options(context: Context, seed: Node) -> str:
    """The ``read_csv`` options for a seed's ``delimiter`` and ``column_types`` in dbt."""
    config = context.items.get(seed.id, {}).get('config') or {}
    options = ''
    delimiter = config.get('delimiter')
    if isinstance(delimiter, str) and len(delimiter) == 1:
        options += f', delim = {_literal(delimiter)}'
    types = config.get('column_types')
    if isinstance(types, dict) and types:
        listed = ', '.join(f'{_literal(str(k))}: {_literal(str(v))}' for k, v in sorted(types.items()))
        options += f', types = {{{listed}}}'
    return options


def _model(
    con: duckdb.DuckDBPyConnection, context: Context, model: Node, text: str | None, catalog: str
) -> str | None:
    """Build ``model`` as a table from ``text``, its file on one side; what stopped it, or None."""
    import duckdb

    from konstruct.analysis.verify import rewrite
    from konstruct.core.sql import PLACEHOLDER

    if text is None:
        return 'its file does not exist on this side'
    parts = str(model.relation).split('.')
    if len(parts) != 3 or parts[0] != catalog or not _NAME.fullmatch(parts[1]):
        return 'it is in another database'
    if context.renderers.get(model.id) is None and any(mark in text for mark in ('{%', '{#')):
        return 'it has Jinja that renders only with the dbt artefacts (target/)'
    try:
        sql, default_catalog, schema = context.model_sql(model, text)
        if PLACEHOLDER in sql:
            return 'its SQL is templated where only its own runner fills it in'
        if _UNRENDERED.search(sql):
            # What the sandbox writes for a macro it has no body for: DuckDB has no such function.
            return (
                'its SQL calls a macro that Konstruct could not render (from a package that is not '
                'installed, or one that reads the warehouse)'
            )
        dialect = context.graph.meta.get('dialect')
        query, _ = rewrite(
            sql, {}, default_catalog, schema, dialect if isinstance(dialect, str) else 'duckdb', 'duckdb'
        )
        con.execute(f'CREATE SCHEMA IF NOT EXISTS {_name(parts[1])}')
        con.execute(f'CREATE OR REPLACE TABLE {_name(parts[1])}.{_name(parts[2])} AS {query}')
    except duckdb.InterruptException:
        raise  # the time limit stops the side, not this model alone
    except Exception as error:  # a model that will not build is named, not fatal
        first = str(error).strip().splitlines()[0][:160] if str(error).strip() else ''
        return f'{type(error).__name__}: {first}' if first else type(error).__name__
    return None

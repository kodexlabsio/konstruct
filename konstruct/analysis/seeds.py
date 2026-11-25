"""Data made from a project's own dbt seeds, for ``konstruct verify --effect --base REF --seeds``.

A pull request's data effect needs data, and a warehouse needs secrets that a pull request should
not reach. The seeds are already in the repository: this module loads each dbt seed into a new
DuckDB file in a temporary directory and builds every dbt model on them, in the order they read
each other, from the model's files as they are now, rendered by Konstruct's own sandbox rather
than by dbt. The models then run on that file as they run on any warehouse, through verify's
engines.

Nothing outside the project is read: a seed is loaded only when it is a regular file inside the
project reached through no symbolic link, so a change cannot point a seed at a file elsewhere on
the machine and have its text shown in the review. Each model is built from one query that only
reads (:func:`konstruct.analysis.verify.read_only_query`), run with DuckDB's access to files,
URLs and extensions turned off once the seeds are loaded. A model that cannot be built so (its
Jinja renders only with dbt's artefacts, its SQL is not one query) is left out and named in the
notes, and a change that reads it says the table is missing.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING

from konstruct.core.graph import Graph, Node

if TYPE_CHECKING:
    import duckdb

    from konstruct.analysis.diff import Context

__all__ = ['seed_warehouse']


def seed_warehouse(graph: Graph, root: Path, directory: Path) -> tuple[Path, list[str]]:
    """A DuckDB file in ``directory`` holding the project's dbt seeds and every dbt model built on
    them, and what could not be built.

    Raises:
        LookupError: The project has no dbt seed to start from.
    """
    import duckdb

    from konstruct.analysis.diff import Context
    from konstruct.analysis.verify import _literal, _sandbox

    seeds = sorted(
        (n for n in graph.relations() if n.kind == 'seed' and 'dbt' in n.origins and n.relation and n.path),
        key=lambda n: n.id,
    )
    if not seeds:
        raise LookupError('the project has no dbt seeds to build the data from')
    catalog = str(seeds[0].relation).split('.')[0]
    notes: list[str] = []
    path = directory / f'{catalog}.duckdb'
    con = duckdb.connect(str(path))
    try:
        for seed in seeds:
            parts = str(seed.relation).split('.')
            if len(parts) != 3 or parts[0] != catalog:
                notes.append(f'the seed {graph.label(seed)} is in another database, so it is not loaded')
                continue
            file = _inside(Path(root), str(seed.path))
            if file is None:
                notes.append(
                    f'the seed {graph.label(seed)} is not a file inside the project reached through no '
                    'link, so it is not loaded'
                )
                continue
            con.execute(f'CREATE SCHEMA IF NOT EXISTS {_name(parts[1])}')
            con.execute(
                f'CREATE TABLE {_name(parts[1])}.{_name(parts[2])} AS '
                f'SELECT * FROM read_csv({_literal(str(file))}, header = true, auto_detect = true)'
            )
        _sandbox(con)
        context = Context(graph, Path(root))
        for model in _ordered(graph, catalog):
            problem = _build(con, context, model)
            if problem is not None:
                notes.append(f'{graph.label(model)} could not be built from the seeds: {problem}')
    finally:
        con.close()
    return path, notes


def _name(part: str) -> str:
    return '"' + part.replace('"', '""') + '"'


def _inside(root: Path, relative: str) -> Path | None:
    """``root / relative`` when it is a regular file inside ``root`` that no symbolic link on the
    way leads to, and not in ``.git``, else None."""
    top = root.resolve()
    candidate = Path(os.path.normpath(top / relative))
    if not candidate.is_relative_to(top):
        return None
    parts = candidate.relative_to(top).parts
    if '.git' in parts or any(top.joinpath(*parts[: i + 1]).is_symlink() for i in range(len(parts))):
        return None
    return candidate if candidate.is_file() else None


def _ordered(graph: Graph, catalog: str) -> list[Node]:
    """The project's dbt models in ``catalog``, each after the models it reads."""
    models = {
        n.id: n
        for n in graph.relations()
        if n.kind in ('model', 'snapshot')
        and 'dbt' in n.origins
        and n.path
        and str(n.relation or '').split('.')[0] == catalog
    }
    done: set[str] = set()
    seen: set[str] = set()
    ordered: list[Node] = []
    # Depth first without recursion: a model is placed once every model it reads is.
    pending = [(node_id, False) for node_id in sorted(models, reverse=True)]
    while pending:
        node_id, ready = pending.pop()
        if ready:
            if node_id not in done:
                done.add(node_id)
                ordered.append(models[node_id])
            continue
        if node_id in seen:
            continue
        seen.add(node_id)
        pending.append((node_id, True))
        for edge in graph.in_edges(node_id, 'feeds'):
            source = graph.nodes.get(edge.source)
            if source is not None and source.kind == 'column':
                source = graph.parent_of(source)
            if source is not None and source.id in models and source.id not in seen:
                pending.append((source.id, False))
    return ordered


def _build(con: duckdb.DuckDBPyConnection, context: Context, model: Node) -> str | None:
    """Build ``model`` as a table from its file as it is now; what stopped it, or None."""
    from konstruct.analysis.verify import rewrite
    from konstruct.core.sql import PLACEHOLDER

    graph = context.graph
    file = _inside(context.root, str(model.path))
    if file is None:
        return 'its file is not inside the project'
    text = file.read_text(encoding='utf-8', errors='replace')
    if context.renderers.get(model.id) is None and any(mark in text for mark in ('{%', '{#')):
        return 'it has Jinja that renders only with the dbt artefacts (target/)'
    try:
        sql, catalog, schema = context.model_sql(model, text)
        if PLACEHOLDER in sql:
            return 'its SQL is templated where only its own runner fills it in'
        dialect = graph.meta.get('dialect')
        query, _ = rewrite(
            sql, {}, catalog, schema, dialect if isinstance(dialect, str) else 'duckdb', 'duckdb'
        )
        parts = str(model.relation).split('.')
        con.execute(f'CREATE SCHEMA IF NOT EXISTS {_name(parts[1])}')
        con.execute(f'CREATE TABLE {_name(parts[1])}.{_name(parts[2])} AS {query}')
    except Exception as error:  # a model that will not build is named, not fatal
        first = str(error).strip().splitlines()[0][:160] if str(error).strip() else ''
        return f'{type(error).__name__}: {first}' if first else type(error).__name__
    return None

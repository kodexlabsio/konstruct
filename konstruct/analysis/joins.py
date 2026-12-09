"""Joins found in the data: columns whose values are contained in another column's, proposed with
the evidence for each.

The work is the Rust core's (``konstruct._core``): it sketches every column's values, prunes the
pairs worth comparing and estimates containment with an error bound. This module reads the values,
read-only, and says how each proposal stands against what the graph already claims.

Values come from the DuckDB file or Postgres database the build read (or one named), by one
bounded ``select`` of each table's columns, never a write and never a model's SQL, and from the
CSV files of dbt seeds the warehouse does not hold, which the core opens itself.
"""

from __future__ import annotations

import math
import re
import threading
import time
from collections.abc import Iterator, Mapping
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

from konstruct._core import SketchBuilder, find_joins, sketch_containment, sketch_csv
from konstruct.core.graph import Graph, Node, column_id, relation_key
from konstruct.semantics.ontology import Ontology

__all__ = ['JoinColumn', 'Joins', 'ProposedJoin', 'find']

DEFAULT_ROWS = 1_000_000
DEFAULT_TIMEOUT = 30.0
DEFAULT_BUDGET = 600.0
CONFIDENCES = ('high', 'medium', 'low')
_BATCH = 64
"""Columns of one table read by one statement."""
_CHUNK = 50_000
_UNJOINABLE = re.compile(
    r'float|double|real|bool|date|time|interval|bytea|blob|binary|json|struct|list|array|map|geo|'
    r'xml|bit|enum|union|variant|object|(decimal|numeric|number)\s*\(\s*\d+\s*,\s*[1-9]',
    re.IGNORECASE,
)
"""Types whose values are not what a join is made on."""


@dataclass
class JoinColumn:
    """One end of a proposed join."""

    id: str
    """The column's graph id."""
    relation: str
    """The relation as the graph labels it."""
    name: str
    """The column."""
    distinct: int
    """Its distinct values, exact or estimated."""
    rows: int
    """The non-null values read."""
    unique: bool
    """Whether no value repeats among the rows read; only a column read whole can say so."""
    uniqueness: float = 1.0
    """The share of the rows read that are distinct values, exact or estimated."""


@dataclass
class ProposedJoin:
    """A join the data supports: ``referring`` holds values of ``key``."""

    referring: JoinColumn
    key: JoinColumn
    containment: float
    """The share of the referring column's distinct values found in the key."""
    low: float
    high: float
    """The 95% interval of ``containment``; equal to it when ``exact``."""
    error: float
    """Half the width of the interval: the bound the estimate is stated to."""
    sample: int
    """The distinct values of the referring column the estimate is made from."""
    exact: bool
    """Whether every distinct value of both columns was compared."""
    coverage: float
    """The share of the key's distinct values the referring column holds."""
    cardinality: str
    """``many-to-one`` (the key is unique, the referring column repeats it), ``one-to-one`` (both
    read whole and without a repeat) or ``probably one-to-one`` (both nearly unique, estimated)."""
    confidence: str
    """``high``, ``medium`` or ``low``, from the evidence below and the names."""
    score: float
    status: str
    """``known`` when a relationship already joins these columns, ``contradicts`` when one
    declares the reverse, else ``new``."""
    relationship: str | None
    """The relationship that already joins them, as ``via`` gives it."""
    evidence: list[str] = field(default_factory=list)
    """What the data shows, in words."""
    alternatives: int = 0
    """How many other keys also hold every value of the referring column."""
    key_truncated: bool = False

    @property
    def via(self) -> str:
        return f'{self.referring.relation}.{self.referring.name} = {self.key.relation}.{self.key.name}'


@dataclass
class Contradicted:
    """A declared relationship the data does not bear out."""

    relationship: str
    containment: float
    sample: int
    evidence: str


@dataclass
class Joins:
    """The joins the data supports, and how each stands against the graph."""

    joins: list[ProposedJoin] = field(default_factory=list)
    contradicted: list[Contradicted] = field(default_factory=list)
    """Declared relationships whose referring values are not contained in the key."""
    source: str = ''
    """Where the values were read."""
    stats: dict[str, int] = field(default_factory=dict)
    """What each stage of the search kept: ``columns``, ``keys``, ``pairs``, ``after_cardinality``,
    ``after_probe``, ``compared``, ``excluded_by_lineage``, ``below_confidence`` (proposals under the confidence asked
    for), and the
    milliseconds spent reading values (``read_ms``) and searching them (``search_ms``)."""
    notes: list[str] = field(default_factory=list)
    """Tables or files that could not be read, and why."""
    options: dict[str, Any] = field(default_factory=dict)
    total: int | None = None
    """How many joins were found before :meth:`only` kept some."""

    def only(self, status: str | None = None, limit: int | None = None) -> Joins:
        """The proposals with ``status`` (any, when None), the best ``limit`` of them."""
        kept = [j for j in self.joins if status in (None, j.status)]
        return replace(self, joins=kept[:limit], total=len(self.joins))

    def counts(self) -> dict[str, int]:
        """The proposals by status."""
        found: dict[str, int] = {}
        for join in self.joins:
            found[join.status] = found.get(join.status, 0) + 1
        return found

    def to_dict(self) -> dict[str, Any]:
        return {
            'source': self.source,
            'counts': self.counts(),
            'total': len(self.joins) if self.total is None else self.total,
            'joins': [_join_dict(j) for j in self.joins],
            'contradicted': [asdict(c) for c in self.contradicted],
            'stats': self.stats,
            'notes': self.notes,
            'options': self.options,
        }

    def text(self, style: Any = None) -> str:
        """The result as the CLI prints it."""
        stats = self.stats
        lines = [
            f'Joins found in the data ({self.source}): {stats.get("columns", 0)} columns read, '
            f'{stats.get("pairs", 0)} pairs of a kind that can join, {stats.get("compared", 0)} compared'
        ]
        if not self.joins:
            lines.append('  no column holds values another column contains')
        for join in self.joins:
            lines.append(
                f'  {join.via}  {join.cardinality}  {join.confidence}  {join.status}'
                + (f' ({join.relationship})' if join.relationship and join.status == 'known' else '')
            )
            lines.extend(f'      {line}' for line in join.evidence)
        if self.contradicted:
            lines.append('Declared relationships the data does not bear out:')
            for found in self.contradicted:
                lines.append(f'  {found.relationship}: {found.evidence}')
        if self.stats.get('below_confidence'):
            lines.append(
                f'{self.stats["below_confidence"]} more below {self.options.get("min_confidence", "medium")} '
                'confidence; --min-confidence low shows them'
            )
        lines.extend(f'note: {note}' for note in self.notes)
        return '\n'.join(lines)

    def __str__(self) -> str:
        return self.text()


def _join_dict(join: ProposedJoin) -> dict[str, Any]:
    data = asdict(join)
    data['via'] = join.via
    return data


def _percent(value: float) -> str:
    # Floor below 100%, so that a value short of all is never printed as all.
    shown = math.floor(value * 1000) / 10 if value < 1 else 100.0
    return f'{shown:.1f}%'.replace('.0%', '%')


def _evidence(join: ProposedJoin, truncated: bool) -> list[str]:
    ref, key = join.referring, join.key
    how = (
        'exact'
        if join.exact
        else f'95% interval {_percent(join.low)} to {_percent(join.high)}, from {join.sample} distinct values'
    )
    lines = [
        f'{_percent(join.containment)} of the {ref.distinct:,} distinct values of {ref.name} are in '
        f'{key.relation}.{key.name} ({how})',
        f'{key.name} has {key.distinct:,} distinct values in {key.rows:,} rows'
        + (
            ' and is unique'
            if key.unique
            else f' and is nearly unique (about {_percent(key.uniqueness)} of its rows distinct)'
        )
        + (f'; {ref.name} has {ref.rows:,} rows' if not ref.unique else '; so does ' + ref.name),
    ]
    lines.append(f'{_percent(join.coverage)} of the key values are referred to')
    if join.alternatives:
        many = join.alternatives != 1
        lines.append(f'{join.alternatives} other key{"s hold" if many else " holds"} every value too')
    if truncated:
        lines.append('the key was read only in part (row limit), so values may be missing from it')
    return lines


# Reading values


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


@dataclass(frozen=True)
class _Table:
    """A base table of the warehouse and its columns, as the warehouse names them."""

    catalog: str
    schema: str
    name: str
    columns: tuple[tuple[str, str], ...]


class _Source:
    """A read-only database the values are selected from. Only base tables are listed and read: a
    view's SQL is a model's, which only ``konstruct verify`` runs."""

    label: str
    qualified = True
    """Whether a table is named with its catalog."""

    def tables(self) -> list[_Table]:
        raise NotImplementedError

    def read(
        self, table: _Table, names: list[str], rows: int, timeout: float
    ) -> Iterator[list[tuple[Any, ...]]]:
        """The first ``rows`` rows (all when 0) of ``names``, in chunks."""
        raise NotImplementedError

    def close(self) -> None:
        pass

    def select(self, table: _Table, names: list[str], rows: int) -> str:
        # One more row than asked for, to tell a table that ends at the limit from a longer one.
        parts = [table.catalog, table.schema, table.name] if self.qualified else [table.schema, table.name]
        return f'select {", ".join(_quote(n) for n in names)} from {".".join(_quote(p) for p in parts)}' + (
            f' limit {rows + 1}' if rows else ''
        )


class _DuckDB(_Source):
    """The file attached read-only to an in-memory database that may open that file alone: no other
    file, URL or extension, and nothing a file's own SQL could change back, as verify holds it."""

    def __init__(self, path: str) -> None:
        import duckdb

        from konstruct.analysis.verify import _literal, _lock, _sandbox

        resolved = Path(path).resolve()
        self.label = f'duckdb {resolved.name}'
        self.con = duckdb.connect()
        try:
            _sandbox(self.con, [resolved])
            self.con.execute(f'ATTACH {_literal(str(resolved))} (READ_ONLY)')
            row = self.con.execute(
                'select database_name from duckdb_databases() where path = ?', [str(resolved)]
            ).fetchone()
            self.catalog = row[0] if row else resolved.stem
            self.con.execute("SET memory_limit = '2GB'")
            _lock(self.con)
        except Exception:
            self.con.close()
            raise

    def tables(self) -> list[_Table]:
        found: dict[tuple[str, str], list[tuple[str, str]]] = {}
        for schema, table, column, kind in self.con.execute(
            """
            select c.table_schema, c.table_name, c.column_name, c.data_type
            from information_schema.columns c
            join information_schema.tables t
              on t.table_catalog = c.table_catalog and t.table_schema = c.table_schema
             and t.table_name = c.table_name
            where t.table_catalog = ? and t.table_type = 'BASE TABLE'
              and c.table_schema not in ('information_schema', 'pg_catalog')
            order by c.table_schema, c.table_name, c.ordinal_position
            """,
            [self.catalog],
        ).fetchall():
            found.setdefault((schema, table), []).append((column, kind))
        return [_Table(self.catalog, s, t, tuple(c)) for (s, t), c in found.items()]

    def read(
        self, table: _Table, names: list[str], rows: int, timeout: float
    ) -> Iterator[list[tuple[Any, ...]]]:
        timer = threading.Timer(max(timeout, 0.01), self.con.interrupt)
        timer.start()
        try:
            cursor = self.con.execute(self.select(table, names, rows))
            while chunk := cursor.fetchmany(_CHUNK):
                yield chunk
        finally:
            timer.cancel()

    def close(self) -> None:
        self.con.close()


class _Postgres(_Source):
    """A read-only transaction for each read: its statements cannot write, and a named cursor, which
    needs a transaction, lives inside it."""

    qualified = False

    def __init__(self, dsn: str) -> None:
        import psycopg

        self.label = 'postgres'
        self.con = psycopg.connect(dsn, autocommit=True)
        self.con.execute('set default_transaction_read_only = on')
        self.con.autocommit = False
        self.con.read_only = True

    def tables(self) -> list[_Table]:
        found: dict[tuple[str, str], list[tuple[str, str]]] = {}
        catalog = ''
        try:
            with self.con.cursor() as cursor:
                cursor.execute(
                    """
                    select current_database()::text, n.nspname::text, c.relname::text, a.attname::text,
                           format_type(a.atttypid, a.atttypmod)
                    from pg_class c
                    join pg_namespace n on n.oid = c.relnamespace
                    join pg_attribute a on a.attrelid = c.oid and a.attnum > 0 and not a.attisdropped
                    where c.relkind in ('r', 'p') and not c.relispartition
                      and n.nspname not in ('pg_catalog', 'information_schema', 'pg_toast')
                      and n.nspname not like 'pg_temp_%' and n.nspname not like 'pg_toast_temp_%'
                    order by n.nspname, c.relname, a.attnum
                    """
                )
                for database, schema, table, column, kind in cursor.fetchall():
                    catalog = database
                    found.setdefault((schema, table), []).append((column, kind))
        finally:
            self.con.rollback()
        return [_Table(catalog, s, t, tuple(c)) for (s, t), c in found.items()]

    def read(
        self, table: _Table, names: list[str], rows: int, timeout: float
    ) -> Iterator[list[tuple[Any, ...]]]:
        # statement_timeout restarts with each FETCH, so the whole read is timed here as well.
        deadline = time.monotonic() + timeout
        try:
            self.con.execute(f'set local statement_timeout = {max(int(timeout * 1000), 1)}')
            with self.con.cursor(name='konstruct_joins') as cursor:
                cursor.itersize = _CHUNK
                cursor.execute(self.select(table, names, rows))
                while chunk := cursor.fetchmany(_CHUNK):
                    yield chunk
                    if time.monotonic() > deadline:
                        raise TimeoutError(f'stopped at the time limit of {timeout:g} s')
        finally:
            self.con.rollback()

    def close(self) -> None:
        self.con.close()


def _open(target: str) -> _Source:
    if target.startswith(('postgres://', 'postgresql://')):
        return _Postgres(target)
    return _DuckDB(target)


def _joinable_type(kind: str) -> bool:
    return not _UNJOINABLE.search(kind)


def _sketch_table(
    source: _Source, table: _Table, rows: int, k: int, timeout: float, notes: list[str]
) -> dict[str, Any]:
    """The sketch of each joinable column of one table, from at most ``rows`` of its rows."""
    columns = [name for name, kind in table.columns if '.' not in name and _joinable_type(kind)]
    found: dict[str, Any] = {}
    for start in range(0, len(columns), _BATCH):
        batch = columns[start : start + _BATCH]
        builders = [SketchBuilder(k) for _ in batch]
        seen = 0
        try:
            for chunk in source.read(table, batch, rows, timeout):
                if rows and seen + len(chunk) > rows:
                    chunk = chunk[: rows - seen]
                    seen = rows + 1
                else:
                    seen += len(chunk)
                for index, builder in enumerate(builders):
                    builder.add_rows(chunk, index)
                if rows and seen > rows:
                    break
        except Exception as error:
            notes.append(f'{table.name}: not read ({str(error).splitlines()[0][:120]})')
            return {}
        truncated = bool(rows) and seen > rows
        for name, builder in zip(batch, builders, strict=True):
            found[name] = builder.finish(truncated)
    return found


def _ancestors(graph: Graph, node_id: str, limit: int = 5000) -> set[str]:
    """The columns ``node_id`` is computed from, through the lineage."""
    seen = {node_id}
    stack = [node_id]
    while stack and len(seen) < limit:
        for edge in graph.out_edges(stack.pop(), 'derived_from'):
            if edge.target not in seen:
                seen.add(edge.target)
                stack.append(edge.target)
    return seen


def check_options(
    *, rows: int, timeout: float, budget: float, min_containment: float, sketch_size: int, min_confidence: str
) -> None:
    """Refuse an option no run could honour.

    Raises:
        QueryError: An option is out of range.
    """
    from konstruct.analysis.query import QueryError

    if rows < 0:
        raise QueryError(f'rows must be 0 (all) or more, not {rows}')
    if not 16 <= sketch_size <= 1 << 20:
        raise QueryError(f'sketch_size must be from 16 to {1 << 20}, not {sketch_size}')
    if not 0 < min_containment <= 1:
        raise QueryError(f'min_containment must be above 0 and at most 1, not {min_containment}')
    if timeout <= 0 or budget <= 0:
        raise QueryError('timeout and budget must be above 0 seconds')
    if min_confidence not in CONFIDENCES:
        raise QueryError(f'min_confidence must be one of {", ".join(CONFIDENCES)}, not {min_confidence!r}')


def find(
    graph: Graph,
    root: Path,
    target: str | None,
    ontology: Ontology,
    *,
    seeds: Mapping[str, Any] | None = None,
    rows: int = DEFAULT_ROWS,
    timeout: float = DEFAULT_TIMEOUT,
    budget: float = DEFAULT_BUDGET,
    min_containment: float = 0.95,
    sketch_size: int = 2048,
    use_names: bool = True,
    min_confidence: str = 'medium',
) -> Joins:
    """The joins the data of ``target`` (a DuckDB file or Postgres URL, or None) and the CSV
    ``seeds`` it lacks supports, each compared with the graph's relationships.

    Args:
        rows: The most rows read from a table; 0 reads them all.
        timeout: The longest one statement may run, in seconds.
        budget: The longest the reading may take in all, in seconds; tables left are named in the
            notes.
        min_containment: The least share of a column's distinct values found in a key.
        sketch_size: Hashes kept per column; the error of an estimate falls with its root.
        use_names: Whether agreeing names add to a join's score.
        min_confidence: The lowest confidence reported: ``low``, ``medium`` or ``high``.

    Raises:
        QueryError: An option is out of range, or every table that was tried could not be read.
    """
    from konstruct.analysis.query import QueryError

    check_options(
        rows=rows,
        timeout=timeout,
        budget=budget,
        min_containment=min_containment,
        sketch_size=sketch_size,
        min_confidence=min_confidence,
    )
    started = time.perf_counter()
    deadline = time.monotonic() + budget
    notes: list[str] = []
    labels: list[str] = []
    sketches: dict[tuple[str, str], Any] = {}
    labelled: dict[str, str] = {}
    read: set[str] = set()
    tried = 0
    by_schema: dict[str, Node] = {}
    for relation in graph.relations():
        parts = (relation.relation or '').split('.')
        if len(parts) > 2:
            by_schema.setdefault(relation_key(*parts[-2:]), relation)
    if target:
        try:
            source = _open(target)
        except Exception as error:
            raise QueryError(f'cannot open {target}: {str(error).splitlines()[0][:160]}') from error
        labels.append(source.label)
        try:
            for table in source.tables():
                # A copy of a DuckDB file has another name, and so another catalog.
                node = graph.node_for_relation(
                    relation_key(table.catalog, table.schema, table.name)
                ) or by_schema.get(relation_key(table.schema, table.name))
                if node is None:
                    continue
                remaining = deadline - time.monotonic()
                tried += 1
                if remaining <= 0:
                    notes.append(f'{table.name}: not read (the time limit of {budget:g} s was reached)')
                    continue
                found = _sketch_table(source, table, rows, sketch_size, min(timeout, remaining), notes)
                for name, sketch in found.items():
                    sketches[node.id, name] = sketch
                if found:
                    read.add(node.id)
                    labelled[node.id] = graph.label(node)
        finally:
            source.close()
    csv_read = 0
    for relation in graph.relations():
        seed = (seeds or {}).get(relation.relation or '')
        if seed is None or relation.id in read or relation.kind != 'seed':
            continue
        tried += 1
        if time.monotonic() >= deadline:
            notes.append(f'{seed.path}: not read (the time limit of {budget:g} s was reached)')
            continue
        found_csv = sketch_csv(
            root, seed.path, k=sketch_size, rows=rows or 2**63 - 1, delimiter=seed.delimiter
        )
        if found_csv is None:
            notes.append(f'{seed.path}: not read')
            continue
        csv_read += 1
        labelled[relation.id] = graph.label(relation)
        for name, sketch in found_csv:
            sketches[relation.id, name] = sketch
    if csv_read:
        labels.append(f'{csv_read} seed file{"" if csv_read == 1 else "s"}')
    if target and not tried:
        raise QueryError(
            f'no table of {target} matches a relation of the graph; build the project against '
            'this warehouse, or name the one the build read'
        )
    if tried and not sketches:
        raise QueryError('no table could be read: ' + '; '.join(notes[:3]))

    searching = time.perf_counter()
    keys = list(sketches)
    searched_columns = [(relation_id, name, sketches[relation_id, name]) for relation_id, name in keys]
    proposals, stats = find_joins(searched_columns, min_containment=min_containment, use_names=use_names)
    searched = time.perf_counter()
    known = _known(ontology)

    def end(index: int) -> JoinColumn:
        relation_id, name = keys[index]
        sketch = sketches[relation_id, name]
        return JoinColumn(
            id=column_id(relation_id, name),
            relation=labelled.get(relation_id, relation_id),
            name=name,
            distinct=round(sketch.distinct),
            rows=sketch.rows,
            unique=sketch.strictly_unique,
            uniqueness=round(sketch.uniqueness, 4),
        )

    result = Joins(source=', '.join(labels) or 'no data', notes=notes)
    excluded = 0
    cache: dict[str, set[str]] = {}

    def ancestors(node_id: str) -> set[str]:
        if node_id not in cache:
            cache[node_id] = _ancestors(graph, node_id)
        return cache[node_id]

    rank = {'high': 0, 'medium': 1, 'low': 2}
    hidden = 0
    for proposal in proposals:
        if rank[proposal.confidence] > rank[min_confidence]:
            hidden += 1
            continue
        referring, key = end(proposal.referring), end(proposal.key)
        # Two columns of one lineage hold the same values by construction, not by a join.
        if ancestors(referring.id) & ancestors(key.id):
            excluded += 1
            continue
        status, relationship = known.get((referring.id, key.id), ('new', None))
        join = ProposedJoin(
            referring=referring,
            key=key,
            containment=proposal.containment,
            low=proposal.low,
            high=proposal.high,
            error=(proposal.high - proposal.low) / 2,
            sample=proposal.sample,
            exact=proposal.exact,
            coverage=proposal.coverage,
            cardinality=proposal.cardinality,
            confidence=proposal.confidence,
            score=round(proposal.score, 4),
            status=status,
            relationship=relationship,
            alternatives=proposal.alternatives,
            key_truncated=proposal.key_truncated,
        )
        join.evidence = _evidence(join, proposal.key_truncated)
        if status == 'contradicts':
            join.evidence.append(f'the graph declares the reverse: {relationship}')
        result.joins.append(join)
    result.contradicted = _contradicted(ontology, sketches, min_containment)
    result.stats = {
        'columns': stats.columns,
        'keys': stats.keys,
        'pairs': stats.pairs,
        'after_cardinality': stats.after_cardinality,
        'after_probe': stats.after_probe,
        'compared': stats.compared,
        'excluded_by_lineage': excluded,
        'below_confidence': hidden,
        'read_ms': round((searching - started) * 1000),
        'search_ms': round((searched - searching) * 1000),
    }
    result.options = {
        'rows': rows,
        'timeout': timeout,
        'budget': budget,
        'min_containment': min_containment,
        'sketch_size': sketch_size,
        'names': use_names,
        'min_confidence': min_confidence,
    }
    return result


def _known(ontology: Ontology) -> dict[tuple[str, str], tuple[str, str]]:
    """The relationships the graph already has, by referring and referred column: a proposal for
    the same pair is known, and one for the pair the other way round contradicts."""
    found: dict[tuple[str, str], tuple[str, str]] = {}
    for relationship in ontology.relationships:
        if relationship.columns is None:
            continue
        a, b = relationship.columns
        found[(a, b)] = ('known', relationship.via)
        found.setdefault((b, a), ('contradicts', relationship.via))
    return found


def _contradicted(
    ontology: Ontology, sketches: Mapping[tuple[str, str], Any], min_containment: float
) -> list[Contradicted]:
    """Each declared relationship whose two columns were read, and whose referring values the key
    does not hold."""
    out: list[Contradicted] = []
    by_id = {column_id(r, n): s for (r, n), s in sketches.items()}
    for relationship in ontology.relationships:
        if relationship.columns is None:
            continue
        a, b = (by_id.get(c) for c in relationship.columns)
        if a is None or b is None:
            continue
        measured = _measure(a, b)
        if measured is not None and measured[0] < min_containment:
            share, sample = measured
            out.append(
                Contradicted(
                    relationship.via,
                    share,
                    sample,
                    f'{_percent(share)} of {sample} sampled distinct values are in the key',
                )
            )
    return out


def _measure(referring: Any, key: Any) -> tuple[float, int] | None:
    """Containment of one sketch's distinct values in another's, and the values it rests on."""
    found = sketch_containment(referring, key)
    return None if found is None else (found[0], found[3])

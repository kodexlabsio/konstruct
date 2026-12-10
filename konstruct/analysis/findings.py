"""The findings `konstruct build` ends with: the few things in the graph most worth acting on.

A graph answers questions, but a first build has asked none yet. These findings are the answers
most likely to matter, each one line that says what was found and the exact command that shows
more, in this order:

* ``conflict``: up to three pairs of columns that the project itself says hold one business term
  and that compute it differently (:mod:`konstruct.analysis.conflicts`), the most consequential
  first: both columns bound to the term (by definitions.yml or a vocabulary), or one bound to it
  and the other, bound to no term of its own and named like it or one of its synonyms, a likely
  measure conflict with it (``confident``). Each has a plain explanation of the difference
  and how the two differ on the data when the last ``konstruct verify --conflicts`` ran this same
  pair. A metric of dbt's semantic layer against a model's column it is a likely measure conflict
  with comes first, in one sentence that names the metric and the difference. A pair that only
  a name links is never one: in public projects those are rarely two definitions of one number,
  and most differ on purpose, by grain or segment;
* ``definition``: an approved business term the code no longer matches: a column its definition
  names that no model builds any more, a metric of dbt's semantic layer whose measure reads a
  column its model lacks, or a column ``konstruct.lock`` pins that changed; none when
  a dbt project was found but not read, whose models the graph then lacks;
* ``claim``: a claim of the graph the data contradicted when ``konstruct verify`` last ran (an
  influence the lineage does not record, a key that repeats, a relationship with orphans), or,
  where there is data to check it against and verify has not run, that the lineage is unchecked;
* ``reach``: the project's own column (not a package's, such as elementary's) whose change
  reaches the most exposures, and then the most of the project's own columns, with what it
  reaches counted as ``konstruct impact`` counts it;
* ``read``: the column read most directly, by the columns derived from it and the relations that
  join or filter on it, as REPORT.md's Most used columns counts it, when it is not the column the
  reach names; never a column with no name, nor one only what reads it names on a relation SQL
  builds, which the reach does not start from either;
* ``gap``: the models and built tables whose SQL could not be analysed, renders a macro Konstruct
  does not know, asks the warehouse for the columns of a relation (which Konstruct does not read
  for a model it renders) or selects * from relations whose columns are unknown, with how many of
  their columns that leaves with no upstream column, whether the dbt packages of their projects
  are not installed, and what gives the columns a model asks for; none for a literal, a constant, ``COUNT(*)`` or a column only dbt's YAML
  documents.

Each kind but ``conflict`` gives at most one finding. A finding that cannot be made (a file an
earlier run wrote that this Konstruct cannot read) is left out with a note, never raised. After
them comes one command to run next: opening graph.html, when the build wrote one and the graph
holds anything to draw.

They read only the graph and what earlier runs wrote beside it, never the warehouse, so a project
with no definitions and no warehouse still gets the static ones.
"""

from __future__ import annotations

import functools
import json
import math
import re
import shlex
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from konstruct.core.graph import RELATION_KINDS, Graph, Node

if TYPE_CHECKING:
    from konstruct.analysis.conflict_data import PairOnData
    from konstruct.analysis.conflicts import Conflict, Side
    from konstruct.interfaces.layout import Style

LIMIT = 6
"""The most findings shown."""

CONFLICTS = 3
"""The most conflicts among them."""

KEY_LENGTH = 200
"""The longest name or key value taken from ``conflict_data.json`` or ``verify.json``."""

LARGEST = 10**18
"""The largest count or total taken from them: no check counts more, and a larger number would run
the line to hundreds of digits."""


@dataclass
class Finding:
    """One thing worth acting on, and the command that shows more."""

    kind: str
    """``conflict``, ``definition``, ``claim``, ``reach``, ``read`` or ``gap``, or ``next`` for
    :attr:`TopFindings.next`."""
    text: str
    """What was found."""
    action: str
    """What the command does, as a phrase (``compare them on the data``)."""
    command: str
    """The exact command to run next."""
    subjects: list[str] = field(default_factory=list)
    """The columns, relations or terms it is about, by label."""

    def line(self) -> str:
        """The finding in one line, with its command in backticks."""
        return f'{self.text}; {self.action}: `{self.command}`'

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


@dataclass
class TopFindings:
    """The findings a build ends with, most useful first."""

    findings: list[Finding] = field(default_factory=list)
    """Up to three conflicts, then at most one of each other kind."""
    seconds: float = 0.0
    """Time taken."""
    notes: list[str] = field(default_factory=list)
    """What could not be read, such as a ``conflict_data.json`` written by a newer Konstruct."""
    next: Finding | None = None
    """The one command to run next, after the findings: opening graph.html, when one is beside the
    graph (a build removes one it did not write first) and the graph holds a relation."""
    conflicts: bool = True
    """Whether conflicts were looked for: ``Project.build()`` leaves them out of REPORT.md's
    findings, as looking compares every pair of candidate columns."""

    def summary(self) -> str:
        count = len(self.findings)
        if not count:
            return 'Nothing in the graph stands out yet.'
        return f'{count} finding{"s" if count != 1 else ""} worth a look.'

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {'summary': self.summary(), 'findings': [f.to_dict() for f in self.findings]}
        if self.notes:
            data['notes'] = list(self.notes)
        if self.next is not None:
            data['next'] = self.next.to_dict()
        return data

    def text(self, style: Style | None = None) -> str:
        """The result as the CLI prints it: plain text, as ``str()`` gives, or drawn for a
        terminal with ``style``."""
        from konstruct.interfaces.render import findings_lines, show

        return show(findings_lines, self, style)

    def __str__(self) -> str:
        return self.text()


def top_findings(
    graph: Graph,
    out_dir: Path | None = None,
    root: Path | None = None,
    *,
    limit: int = LIMIT,
    conflicts: bool = True,
) -> TopFindings:
    """The findings worth acting on first (see the module docstring). ``out_dir`` is where earlier
    runs wrote ``verify.json`` and ``conflict_data.json``; ``root``, the project, for its seeds and
    ``konstruct.lock``. ``conflicts=False`` leaves out the conflicts, the one kind whose cost grows
    with every pair of candidate columns."""
    started = time.perf_counter()
    notes: list[str] = []

    def made(kind: str, make: Callable[[], list[Finding] | Finding | None]) -> list[Finding]:
        # The findings explain a build; one that cannot be made is a note, never a failed build.
        try:
            found = make()
        except Exception as error:
            notes.append(f'the {kind} findings could not be made: {type(error).__name__}: {error}')
            return []
        return found if isinstance(found, list) else [found] if found is not None else []

    found = [
        # Each reads the graph's record of its sources inside made(), as a graph.json written by
        # hand can hold anything there.
        *(
            made(
                'conflict',
                lambda: _conflicts(
                    graph,
                    out_dir,
                    _has_warehouse(graph),
                    _seeds(graph, root),
                    _rerunnable(graph, root),
                    notes,
                ),
            )
            if conflicts
            else []
        ),
        *made('definition', lambda: _definition(graph, root)),
        *made('claim', lambda: _claim(graph, out_dir, _has_warehouse(graph))),
        *made('reach', lambda: _reach(graph)),
    ]
    named = {subject for f in found for subject in f.subjects}
    found += [*made('read', lambda: _most_read(graph, named)), *made('gap', lambda: _gap(graph, root))]
    result = TopFindings(found[:limit], notes=notes, conflicts=conflicts)
    if out_dir is not None and (out_dir / 'graph.html').is_file() and any(graph.relations()):
        result.next = Finding(
            'next', 'graph.html draws the graph and its column lineage', 'open it', 'konstruct open'
        )
    result.seconds = time.perf_counter() - started
    return result


def point_at(leads: TopFindings, graph: Path, remote: bool) -> None:
    """Add ``--graph`` to each command of ``leads`` that takes it, the findings' and the one to run
    next, unless the commands would find the graph themselves: it is the current directory's
    konstruct-out, and the project was not fetched from a repository on GitHub (``remote``). A
    build of another directory, or one written elsewhere with ``--out``, is named. The path is as
    the build was run, from the current directory."""
    import argparse

    from konstruct.interfaces.cli import _relative, parser
    from konstruct.interfaces.project import OUT_DIR

    if not remote and graph.parent.resolve() == (Path.cwd() / OUT_DIR).resolve():
        return
    commands = next(a for a in parser()._actions if isinstance(a, argparse._SubParsersAction)).choices
    option = f' --graph {shlex.quote(_relative(graph))}'
    for finding in [*leads.findings, *([leads.next] if leads.next is not None else [])]:
        words = finding.command.split()
        command = commands.get(words[1]) if len(words) > 1 and words[0] == 'konstruct' else None
        if command is not None and any('--graph' in a.option_strings for a in command._actions):
            finding.command += option


def _read(path: Path | None) -> dict[str, Any] | None:
    if path is None or not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError, RecursionError):  # RecursionError: nesting deeper than json reads
        return None
    return data if isinstance(data, dict) else None


def _has_warehouse(graph: Graph) -> bool:
    """Whether ``konstruct verify`` has data to rerun the models on: a DuckDB or Postgres
    warehouse the build read that holds relations. Seeds alone are not enough: verify reruns each
    model on its own inputs, which only a built warehouse holds."""
    for source in graph.meta.get('sources', []):
        if source.get('input') not in ('duckdb', 'postgres', 'postgresql') or 'status' in source:
            continue
        held = re.match(r'(\d+) relation', str(source.get('detail', '')))
        if held is None or int(held[1]) > 0:
            return True
    return False


def _seeds(graph: Graph, root: Path | None) -> frozenset[str]:
    """The relations ``verify --conflicts`` can read from the project's seed files."""
    if root is None:
        return frozenset()
    from konstruct.analysis.seedfiles import seed_files

    return frozenset(seed_files(graph, root))


def _rerunnable(graph: Graph, root: Path | None) -> Callable[[], frozenset[str]]:
    """The relations whose SQL ``verify`` can rerun, as
    :func:`konstruct.analysis.verify.candidates` finds them in ``root``, found once when first
    asked, as that reads the project's manifests and SQL files."""

    @functools.cache
    def found() -> frozenset[str]:
        if root is None:
            return frozenset()
        from konstruct.analysis.verify import candidates

        try:
            return frozenset(c.node.relation for c in candidates(graph, root) if c.node.relation)
        except (OSError, ValueError):  # a SQL file that cannot be read is one verify cannot rerun
            return frozenset()

    return found


def _runs(
    graph: Graph, conflict: Conflict, built: bool, seeds: frozenset[str], rerun: Callable[[], frozenset[str]]
) -> bool:
    """Whether ``verify --conflicts`` can run the pair, without running anything: verify can rerun
    the SQL that builds each side (``rerun``: a dbt model in a compiled manifest, or a table a SQL
    file builds), and each relation its lineage starts from is in the warehouse the build read or
    is a seed. The rerun is asked last, as finding what verify can rerun reads files."""
    owners = []
    for side in (conflict.a, conflict.b):
        column = graph.nodes.get(side.column)
        owner = graph.parent_of(column) if column is not None else None
        if owner is None or not owner.relation:
            return False
        owners.append(owner.relation)
        if built:
            continue
        stack, seen = [side.column], {side.column}
        while stack:
            current = stack.pop()
            inputs = graph.out_edges(current, 'derived_from')
            if not inputs:
                parent = graph.parent_of(graph.nodes[current])
                if parent is None or parent.relation not in seeds:
                    return False
            for edge in inputs:
                if edge.target not in seen:
                    seen.add(edge.target)
                    stack.append(edge.target)
    return all(relation in rerun() for relation in owners)


def _count(value: Any) -> bool:
    """Whether ``value``, read from a file an earlier run wrote, is a count a run can give."""
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= LARGEST


def _phrase(count: int, noun: str) -> str:
    return f'{count} {noun}' + ('' if count == 1 else 's')


# conflict


def _conflicts(
    graph: Graph,
    out_dir: Path | None,
    built: bool,
    seeds: frozenset[str],
    rerun: Callable[[], frozenset[str]],
    notes: list[str],
) -> list[Finding]:
    """The conflicts the project's own terms declare (:func:`_declared`), the most consequential
    first, each with a plain explanation of the difference and, once ``verify --conflicts`` has
    run it, how the two differ on the data. A pair only a name links is never one of them."""
    from konstruct.analysis.conflicts import find_conflicts

    # Each pair _declared keeps has a column bound to one of the project's own terms (_terms), so
    # only the pairs with one are compared, at a cost that grows with those columns alone.
    bound = {
        e.target
        for e in graph.edges
        if e.kind == 'defines'
        and e.attrs.get('role') != 'input'
        and not graph.nodes[e.source].attrs.get('registry')
    }
    if not bound:
        return []
    found_pairs = find_conflicts(graph, touching=bound).conflicts
    declared = [(c, said) for c in found_pairs if (said := _declared(graph, c))]
    recorded = _recorded(out_dir, notes) if declared else {}

    def disagree(conflict: Conflict) -> bool:
        entry = recorded.get((conflict.a.column, conflict.b.column, conflict.a.composed, conflict.b.composed))
        run = _pair(graph, entry, conflict) if entry is not None else None
        return run is not None and run.skipped is None and run.agrees is False

    # A metric of dbt's semantic layer against a model column named like it that likely computes
    # it another way (``confident``) is the project's own definition contradicted, and leads. Any
    # other pair of a metric is asked for at any grain of its semantic model: a finding once the
    # data shows it differs.
    declared = [(c, said) for c, said in declared if not (c.a.metric or c.b.metric) or _led(c) or disagree(c)]
    declared.sort(key=lambda item: not _led(item[0]))
    found = []
    for index, (conflict, said) in enumerate(declared[:CONFLICTS]):
        subjects = [conflict.a.label, conflict.b.label]
        text = _metric_text(graph, conflict) if _led(conflict) else f'{said}: {conflict.explanation()}'
        rest = len(declared) - CONFLICTS
        more = f' ({_phrase(rest, "more such pair")})' if rest > 0 and index == CONFLICTS - 1 else ''
        entry = recorded.get((conflict.a.column, conflict.b.column, conflict.a.composed, conflict.b.composed))
        run = _pair(graph, entry, conflict) if entry is not None else None
        if run is not None and run.skipped is None and run.agrees:
            found.append(
                Finding(
                    'conflict',
                    f'{text}; they agree on the data{more}',
                    'see every difference',
                    'konstruct conflicts',
                    subjects,
                )
            )
        elif run is not None and run.skipped is None:
            shown = run.summary().split(': ', 1)[-1]
            command = run.next_command()
            action = 'see the source rows behind the row that differs most' if command else 'see the rows'
            found.append(
                Finding(
                    'conflict',
                    f'{text}; on the data, {shown}{more}',
                    action,
                    command or 'konstruct verify --conflicts',
                    subjects,
                )
            )
        elif entry is None and (_led(conflict) or _runs(graph, conflict, built, seeds, rerun)):
            # A metric pair says what the SQL shows; whether the numbers differ is the data's to say.
            action = (
                'check whether the numbers differ on the data'
                if _led(conflict)
                else 'compare them on the data'
            )
            found.append(Finding('conflict', text + more, action, 'konstruct verify --conflicts', subjects))
        else:
            # Not runnable on the data, or the last run could not run it: the SQL says the rest.
            found.append(
                Finding(
                    'conflict',
                    text + more,
                    'see every difference and its file',
                    'konstruct conflicts',
                    subjects,
                )
            )
    return found


def _led(conflict: Conflict) -> bool:
    """Whether the pair is a metric of the project's semantic layer against a model's column that
    likely computes it another way: a ``confident`` measure pair of which only one side is a
    metric."""
    return (
        conflict.kind == 'measure'
        and conflict.confident
        and bool(conflict.a.metric) != bool(conflict.b.metric)
        and (conflict.b if conflict.a.metric else conflict.a).relation_kind == 'model'
    )


def _metric_text(graph: Graph, conflict: Conflict) -> str:
    """A metric pair (:func:`_led`) in one sentence of what the SQL of each shows: the metric by
    its name and file, then the model's column, and what each does that the other does not, the
    aggregation first, as a sum against a maximum is the difference whatever filters the two
    have. It says nothing of the numbers, which only ``konstruct verify --conflicts`` shows."""
    from konstruct.analysis.conflicts import core

    metric, other = (conflict.a, conflict.b) if conflict.a.metric else (conflict.b, conflict.a)
    term = graph.nodes.get(str(metric.metric))
    name = term.name if term is not None else metric.label
    kind = 'dbt metric' if term is not None and term.attrs.get('dbt_project') else 'metric'
    said = f"the {kind} '{name}' ({metric.path})"
    # Why the two are paired: the column is named like the metric, or a term of its name holds it.
    column = graph.nodes.get(other.column)
    names = [name, *(term.attrs.get('synonyms') or [])] if term is not None else [name]
    alike = column is not None and core(column.name) in {core(n) for n in names}
    paired = f'{other.label}, {"named like it" if alike else "held by a term of its name"},'
    for difference in conflict.differences:
        functions = difference.detail.split(' against ')
        if difference.kind == 'aggregation' and len(functions) == 2:
            mine, theirs = functions if metric is conflict.a else reversed(functions)
            return f'{said} takes the {mine}; {paired} takes the {theirs}'
    # An aggregate of an aggregate weighs each group alike, the other each row: that is the
    # difference whatever filters the two have.
    ours, others = _of_aggregates(metric), _of_aggregates(other)
    if ours is not None and others is not None and ours[2] != others[2]:
        (function, held, inner), (outer, read, _) = ours, others
        if not inner:
            return (
                f'{said} takes the {function} of {held}; {paired} takes the {outer} of {read}, '
                'itself an aggregate of other rows'
            )
        return (
            f'{said} takes the {function} of {held}, itself an aggregate of other rows; {paired} '
            f'takes the {outer} of {read}'
        )
    sides = ('a', 'b') if metric is conflict.a else ('b', 'a')
    kept = [conflict.keeps(side) for side in sides]
    if any(kept):
        return '; '.join(
            f'{who} keeps only {rows}' if rows else f'{who} keeps every row'
            for who, rows in zip((said, paired), kept, strict=True)
        )
    return f'{said} and {paired[:-1]}: {conflict.explanation().replace(metric.label, "the metric")}'


def _of_aggregates(side: Side) -> tuple[str, str, bool] | None:
    """For a side whose formula is one aggregate of one column (``AVG(per_customer.mean)``): the
    function, the column, and whether the column is itself an aggregate, as its composed formula
    nests one aggregate in another."""
    import sqlglot
    from sqlglot import exp

    from konstruct.core.sql import PARSE_ERRORS

    try:
        tree = sqlglot.parse_one(side.expression) if side.expression else None
        composed = sqlglot.parse_one(side.composed) if side.composed else None
    except PARSE_ERRORS:
        return None
    while isinstance(tree, (exp.Paren, exp.Cast, exp.Round)):
        tree = tree.this
    if not isinstance(tree, exp.AggFunc) or not isinstance(tree.this, exp.Column) or composed is None:
        return None
    nested = any(
        inner is not outer
        for outer in composed.find_all(exp.AggFunc)
        for inner in outer.find_all(exp.AggFunc)
    )
    return tree.sql_name(), tree.this.sql(), nested


def _terms(graph: Graph, column_id: str) -> dict[str, Node]:
    """The project's own business terms bound to a column as holding them, by name: from
    definitions.yml or a configured vocabulary, not a column a metric reads, nor an ontology
    pack's binding by table names."""
    found = {}
    for edge in graph.in_edges(column_id, 'defines'):
        term = graph.nodes[edge.source]
        if edge.attrs.get('role') != 'input' and not term.attrs.get('registry'):
            found[term.name] = term
    return found


def _declared(graph: Graph, conflict: Conflict) -> str | None:
    """What the project says of the pair, as the start of a sentence, when it says the two hold
    one business term: both are bound to it, or one is and the other, bound to no term of its
    own and named like it or one of its synonyms, is a likely measure conflict with it
    (``confident``). None when only a name links them: a roll-up, a running total, a subset or a
    count named for a synonym shares the name and differs on purpose."""
    a, b = conflict.a, conflict.b
    mine, theirs = _terms(graph, a.column), _terms(graph, b.column)
    both = sorted(mine.keys() & theirs.keys())
    if both:
        term = mine[both[0]]
        return f"{a.label} and {b.label} are both '{term.name}' in {term.path}, but compute it two ways"
    if conflict.kind != 'measure' or not conflict.confident:
        return None
    if not conflict.reason.startswith(('are named like the business term', 'are bound to the business term')):
        return None
    for bound, other, terms, others in ((a, b, mine, theirs), (b, a, theirs, mine)):
        named = terms.get(conflict.idea)
        # A column bound to a term of its own is that term, which the project says is another number.
        if named is not None and not others and other.composed is not None:
            return (
                f"{bound.label} is '{named.name}' in {named.path}, and {other.label}, named like it, "
                'computes it another way'
            )
    return None


_TEXT = ('idea', 'a', 'b', 'a_column', 'b_column')
_OPTIONAL_TEXT = ('a_formula', 'b_formula', 'key', 'skipped', 'unkeyed')
_COUNTS = ('rows_a', 'rows_b', 'matched', 'differ', 'only_a', 'only_b')
_TOTALS = ('total_a', 'total_b')
_SCALARS = (str, int, float, bool, type(None))


def _recorded(out_dir: Path | None, notes: list[str]) -> dict[tuple[Any, ...], dict[str, Any]]:
    """The pairs the last ``verify --conflicts`` wrote, by their columns and formulas. A file this
    Konstruct cannot read (malformed, or written by a newer one) is left out, with a note: the
    findings never fail over it."""
    from konstruct.core.formats import FIELD, FIRST

    path = out_dir / 'conflict_data.json' if out_dir is not None else None
    if path is None or not path.is_file():
        return {}
    data = _read(path)
    version = data.get(FIELD, FIRST) if data is not None else None
    if data is None or not isinstance(data.get('pairs', []), list):
        notes.append(f'{path.name} could not be read, so the findings leave out what it recorded')
        return {}
    if not isinstance(version, int) or isinstance(version, bool) or version < 0:
        notes.append(f'{path.name} could not be read, so the findings leave out what it recorded')
        return {}
    if version > FIRST:
        notes.append(
            f'{path.name} was written by a newer Konstruct, so the findings leave out what it recorded'
        )
        return {}
    found: dict[tuple[Any, ...], dict[str, Any]] = {}
    for entry in data.get('pairs', []):
        if isinstance(entry, dict):
            key = tuple(entry.get(k) for k in ('a_column', 'b_column', 'a_formula', 'b_formula'))
            if all(isinstance(k, (str, type(None))) for k in key):
                found.setdefault(key, entry)
    return found


def _pair(graph: Graph, entry: dict[str, Any], conflict: Conflict) -> PairOnData | None:
    """The pair as the last ``verify --conflicts`` ran it, when every field read has its type and
    a value it can have; None otherwise. The file is the project's, so only its numbers are taken
    from it: the columns named are the conflict's own, the key must be a column of both sides'
    relations, and every command made from it quotes what it reads."""
    from konstruct.analysis.conflict_data import ExampleRow, PairOnData

    def count(value: Any) -> bool:
        return value is None or _count(value)

    def total(value: Any) -> bool:
        # A total may be negative (refunds), but never NaN, infinite or of hundreds of digits.
        return value is None or (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(value)
            and abs(value) <= LARGEST
        )

    key = entry.get('key')
    if not (
        all(isinstance(entry.get(k, ''), str) for k in _TEXT)
        and all(isinstance(entry.get(k), (str, type(None))) for k in _OPTIONAL_TEXT)
        and (key is None or (len(key) <= KEY_LENGTH and _column_of_both(graph, conflict, key)))
        and all(count(entry.get(k)) for k in _COUNTS)
        and all(total(entry.get(k)) for k in _TOTALS)
        and isinstance(entry.get('additive', True), bool)
        and isinstance(entry.get('differences', []), list)
        and all(isinstance(d, str) for d in entry.get('differences', []))
        and isinstance(entry.get('examples', []), list)
    ):
        return None
    fields = set(PairOnData.__dataclass_fields__) - {'examples'}
    pair = PairOnData(**{k: v for k, v in entry.items() if k in fields})
    pair.a, pair.b = conflict.a.label, conflict.b.label
    # Why no key matched, kept only as verify writes it, of a column of both and a side's label.
    said = re.fullmatch(r'(\w{1,200}) (?:is NULL on a row of|repeats in) (.*)', pair.unkeyed or '')
    if said is None or said[2] not in (pair.a, pair.b) or not _column_of_both(graph, conflict, said[1]):
        pair.unkeyed = None
    family = _family(graph, conflict, key) if key is not None else None
    for example in entry.get('examples', []):
        if not isinstance(example, dict) or not all(
            isinstance(example.get(k), _SCALARS) for k in ('key', 'a', 'b')
        ):
            return None
        if not _key_value(example.get('key'), family):
            return None
        if not all(isinstance(example.get(k, True), bool) for k in ('in_a', 'in_b')):
            return None
        pair.examples.append(
            ExampleRow(
                example.get('key'),
                example.get('a'),
                example.get('b'),
                example.get('in_a', True),
                example.get('in_b', True),
            )
        )
    return pair


_INTEGERS = frozenset(
    'TINYINT SMALLINT INTEGER INT BIGINT HUGEINT UTINYINT USMALLINT UINTEGER UBIGINT UHUGEINT INT2 INT4 '
    'INT8 INT64 BYTEINT SERIAL BIGSERIAL'.split()
)
_NUMBERS = frozenset('FLOAT REAL DOUBLE DECIMAL NUMERIC NUMBER FLOAT4 FLOAT8 FLOAT64 BIGNUMERIC'.split())


def _family(graph: Graph, conflict: Conflict, name: str) -> str | None:
    """What values the key column holds, from the first type the graph records for it or a
    column it copies: ``integer``, ``number``, ``boolean`` or ``time``; None for text or a type
    not recorded."""
    for side in (conflict.a, conflict.b):
        column = graph.nodes.get(side.column)
        owner = graph.parent_of(column) if column is not None else None
        key = graph.column(owner.id, name) if owner is not None else None
        stack, seen = ([key], {key.id}) if key is not None else ([], set())
        while stack:
            node = stack.pop()
            if node.data_type:
                base = ' '.join(re.split(r'[(<]', node.data_type.upper(), maxsplit=1)[0].split())
                if base in _INTEGERS:
                    return 'integer'
                if base in _NUMBERS or base == 'DOUBLE PRECISION':
                    return 'number'
                if base in ('BOOLEAN', 'BOOL'):
                    return 'boolean'
                return 'time' if base.startswith(('DATE', 'TIME')) else None
            for edge in graph.out_edges(node.id, 'derived_from'):
                found = graph.nodes.get(edge.target)
                if found is not None and found.id not in seen:
                    seen.add(found.id)
                    stack.append(found)
    return None


def _key_value(value: Any, family: str | None) -> bool:
    """Whether ``value``, a key read from ``conflict_data.json``, can be a value of a key column
    of ``family`` (see :func:`_family`), and is short enough to print: text where the column
    holds numbers is no key of its rows."""
    import datetime as dt

    if value is None or (isinstance(value, float) and not math.isfinite(value)):
        return False
    if family == 'integer':
        return isinstance(value, int) and not isinstance(value, bool) and abs(value) <= LARGEST
    if family == 'number':
        return isinstance(value, (int, float)) and not isinstance(value, bool) and abs(value) <= LARGEST
    if family == 'boolean':
        return isinstance(value, bool)
    if isinstance(value, int) and not isinstance(value, bool) and abs(value) > LARGEST:
        return False
    if len(str(value)) > KEY_LENGTH:
        return False
    if family == 'time':
        if not isinstance(value, str):
            return False
        for kind in (dt.datetime, dt.date, dt.time):
            try:
                kind.fromisoformat(value)
            except ValueError:
                continue
            return True
        return False
    return True


def _column_of_both(graph: Graph, conflict: Conflict, name: str) -> bool:
    """Whether ``name`` is a column of the relation of each side of the pair."""
    for side in (conflict.a, conflict.b):
        column = graph.nodes.get(side.column)
        owner = graph.parent_of(column) if column is not None else None
        if owner is None or graph.column(owner.id, name) is None:
            return False
    return True


# definition


def _definition(graph: Graph, root: Path | None) -> Finding | None:
    """An approved term naming a column nothing builds, or a pinned column that changed. When a
    dbt project was found but not read (it is not trusted, or dbt is not run and there is no
    manifest), the graph lacks its models, and every column they build would read as gone: there is
    no such finding then."""
    for source in graph.meta.get('sources', []):
        if isinstance(source, dict) and source.get('input') == 'dbt' and 'status' in source:
            return None
    for term in sorted((n for n in graph.nodes.values() if n.kind == 'term'), key=lambda n: n.name):
        if term.attrs.get('status') != 'approved':
            continue
        for ref in term.attrs.get('columns', []):
            found = [n for n in graph.resolve(str(ref)) if n.kind == 'column' or n.kind in RELATION_KINDS]
            if not found:
                text = f"the approved term '{term.name}' names {ref}, which no model or table builds now"
                command = f'konstruct define {shlex.quote(term.name)}'
                return Finding(
                    'definition', text, 'see its definition and bound columns', command, [term.name]
                )
    lacking = sorted(
        (n for n in graph.nodes.values() if n.kind == 'term' and n.attrs.get('lacking_columns')),
        key=lambda n: (n.attrs.get('dbt_metric', {}).get('type') == 'measure', n.name),
    )
    if lacking:
        # A metric of the project's own semantic layer that no query can compute: dbt parses it,
        # and only a query of it fails.
        term, rest = lacking[0], len(lacking) - 1
        missing = ', '.join(str(c) for c in term.attrs['lacking_columns'])
        rows = graph.nodes.get(str(term.attrs.get('metric_rows')))
        kind = 'measure' if term.attrs.get('dbt_metric', {}).get('type') == 'measure' else 'metric'
        text = (
            f"the dbt {kind} '{term.name}' ({term.path}) reads {missing}, which "
            f'{graph.label(rows) if rows is not None else "its model"} does not have, so it has no formula'
        )
        if rest:
            text += f'; {rest} more term{"s" if rest > 1 else ""} of the semantic layer read{"" if rest > 1 else "s"} a column its model lacks'
        command = f'konstruct define {shlex.quote(term.name)}'
        return Finding('definition', text, 'see its definition and what it reads', command, [term.name])
    if root is not None and (root / 'konstruct.lock').is_file():
        from konstruct.analysis.lock import check

        try:
            locked = check(graph, root, history=False)
        except Exception:  # a lockfile this Konstruct cannot read is reported by `lock --check`
            return None
        if not locked.passed:
            text = locked.summary().rstrip('.')
            return Finding(
                'definition', text, 'see what changed and how to accept it', 'konstruct lock --check'
            )
    return None


# claim


def _listed(data: dict[str, Any], key: str) -> list[dict[str, Any]]:
    """The objects of a list in a file an earlier run wrote; anything else in it is passed over."""
    items = data.get(key)
    return [i for i in items if isinstance(i, dict)] if isinstance(items, list) else []


def _claim(graph: Graph, out_dir: Path | None, data: bool) -> Finding | None:
    """verify.json is a file in the project, so nothing it says is printed as it is written: the
    model, the columns and the key or relationship it names must be the graph's, and are named by
    the graph's labels, each count must be one a check can give, and each sentence is made again
    from those. An entry that fails any of this is passed over."""
    verified = _read(out_dir / 'verify.json' if out_dir is not None else None)
    if verified is None:
        claimed = sum(1 for e in graph.edges if e.kind == 'derived_from' and not e.attrs.get('same_relation'))
        if not data or not claimed:
            return None
        text = f'the lineage claims {_phrase(claimed, "column edge")}, none yet checked against the data'
        return Finding('claim', text, 'check each one by rerunning the models', 'konstruct verify')
    for model in _listed(verified, 'models'):
        node_id = model.get('node_id')
        node = graph.nodes.get(node_id) if isinstance(node_id, str) else None
        if node is None:
            continue
        unexplained = [
            (output, source)
            for u in _listed(model, 'unexplained')
            if (output := _named(graph, node, u.get('output'))) is not None
            and (source := _column_at(graph, u.get('input'))) is not None
        ]
        if unexplained:
            label = graph.label(node)
            output, source = unexplained[0]
            more = f' (and {len(unexplained) - 1} more)' if len(unexplained) > 1 else ''
            text = (
                f'verify saw {graph.label(output)} change with {graph.label(source)}, which the '
                f'lineage does not claim{more}'
            )
            command = f'konstruct verify -m {shlex.quote(label)}'
            return Finding('claim', text, 'see the gap in the lineage', command, [label])
    for kind in ('keys', 'links'):
        for check in _listed(verified, kind):
            detail = _failed(graph, kind, check) if check.get('state') == 'failed' else None
            if detail is not None:
                text = f'a claim the ontology makes fails on the data: {detail}'
                return Finding(
                    'claim', text, 'see the checks of every key and relationship', 'konstruct verify'
                )
    return None


def _named(graph: Graph, relation: Node, name: Any) -> Node | None:
    """The column ``name`` of ``relation``, when it is one."""
    if not isinstance(name, str) or len(name) > KEY_LENGTH:
        return None
    return graph.column(relation.id, name)


def _column_at(graph: Graph, reference: Any) -> Node | None:
    """The column a reference names (``shop.raw.orders.status``, ``orders.status``), when it names
    one in the graph."""
    if not isinstance(reference, str) or len(reference) > KEY_LENGTH:
        return None
    return next((n for n in graph.resolve(reference) if n.kind == 'column'), None)


def _failed(graph: Graph, kind: str, check: dict[str, Any]) -> str | None:
    """The sentence of a failed check of a key or a relationship, made again from its columns and
    counts; None when they are not the graph's columns and counts a check can give, or when the
    check found nothing a count says."""
    from konstruct.analysis.integrity import KeyCheck, LinkCheck

    if kind == 'keys':
        column = _column_at(graph, check.get('column'))
        rows, nulls, duplicates = (check.get(k, 0) for k in ('rows', 'nulls', 'duplicates'))
        if (
            column is None
            or not all(_count(v) for v in (rows, nulls, duplicates))
            or not (nulls or duplicates)
        ):
            return None
        return KeyCheck('', graph.label(column), 'failed', rows, nulls, duplicates).detail
    via = check.get('via')
    sides = via.split('=') if isinstance(via, str) else []
    columns = [_column_at(graph, side.strip()) for side in sides]
    values, orphans = check.get('values', 0), check.get('orphans', 0)
    if len(columns) != 2 or None in columns or not (_count(values) and _count(orphans)) or not orphans:
        return None
    joined = ' = '.join(graph.label(c) for c in columns if c is not None)
    return LinkCheck('', '', joined, 'failed', values, orphans).detail


# reach


def _own(graph: Graph) -> Callable[[Node], bool]:
    """Whether a relation is the project's own: not a model, seed or source of a dbt package it
    installs (elementary, dbt_project_evaluator), whose columns its users do not change."""
    projects = {
        str(s['name'])
        for s in graph.meta.get('sources', [])
        if isinstance(s, dict) and s.get('input') == 'dbt' and s.get('name')
    }

    def own(relation: Node) -> bool:
        package = relation.attrs.get('package')
        return not projects or not isinstance(package, str) or package in projects

    return own


def _phantom(graph: Graph, column: Node) -> bool:
    """Whether ``column`` may be no column at all: it has no name, or only what reads it names it
    (no SQL builds it, so it has no expression and no upstream column) on a relation SQL builds,
    which a quoted string or a segment of a path read as a column can make. A column a query reads
    from a relation no SQL builds, such as a raw table only queries name, is one the lineage found."""
    from konstruct.outputs.report import ROOT_KINDS, _is_produced

    if not column.name:
        return True
    # The build marks inferred every column it adds, those a model's SQL builds among them.
    if not column.attrs.get('inferred') or 'expression' in column.attrs:
        return False
    if graph.out_edges(column.id, 'derived_from'):
        return False
    owner = graph.parent_of(column)
    return owner is not None and owner.kind not in ROOT_KINDS and _is_produced(graph, owner)


def _reach(graph: Graph) -> Finding | None:
    """The project's own column whose change reaches the most exposures, then the most of the
    project's own columns. A column's change reaches everything a change to a column it reads
    reaches, so the most is reached from a column that reads none of the project's own: only those
    are walked, the ones upstream of the most exposures and read the most first, so that of two that
    reach as much the first is named. What it reaches is counted as ``konstruct impact`` counts it,
    the command the finding names: a package's columns too, and the relations that only join or
    filter on it."""
    from konstruct.analysis.query import impact

    own = _own(graph)

    def owned(node: Node | None) -> bool:
        owner = graph.parent_of(node) if node is not None else None
        return owner is not None and own(owner)

    exposed: Counter[str] = Counter()
    for exposure in (n for n in graph.nodes.values() if n.kind == 'exposure'):
        exposed.update({s.node.id for s in graph.trace(exposure) if s.node.kind in RELATION_KINDS})
    roots = sorted(
        (
            (exposed[n.parent or ''], len(readers), n.id)
            for n in graph.nodes.values()
            if n.kind == 'column'
            and (readers := graph.in_edges(n.id, 'derived_from'))
            and owned(n)
            and not _phantom(graph, n)
            and not any(owned(graph.nodes.get(e.target)) for e in graph.out_edges(n.id, 'derived_from'))
        ),
        key=lambda item: (-item[0], -item[1], item[2]),
    )
    best: tuple[int, int, Node] | None = None
    for _, _, column_id in roots:
        column = graph.nodes[column_id]
        steps = graph.impact(column)
        exposures = len({s.node.id for s in steps if s.node.kind == 'exposure'})
        downstream = sum(
            1 for s in steps if s.node.kind == 'column' and s.node.id != column_id and owned(s.node)
        )
        if best is None or (exposures, downstream) > best[:2]:
            best = (exposures, downstream, column)
    if best is None or best[1] < 2:
        return None
    column = best[2]
    walk = impact(graph, column.id)
    label = graph.label(column)
    parts = []
    if walk.exposures:
        names = sorted(e.name for e in walk.exposures)
        shown = ', '.join(names[:3]) + (f' and {len(names) - 3} more' if len(names) > 3 else '')
        parts.append(f'{_phrase(len(names), "exposure")} ({shown})')
    parts += [_phrase(len(walk.columns), 'column'), _phrase(len(walk.reached_relations), 'relation')]
    reached = ', '.join(parts[:-1]) + f' and {parts[-1]}'
    text = f'a change to {label} reaches {reached}'
    return Finding(
        'reach', text, 'see everything downstream', f'konstruct impact {shlex.quote(label)}', [label]
    )


# read


def _most_read(graph: Graph, named: set[str]) -> Finding | None:
    """The column read most directly, as REPORT.md's Most used columns counts it: the columns
    derived from it and the relations that join or filter on it. None when another finding already
    names it, as the reach does a column it starts from. A column that may be no column at all
    (:func:`_phantom`) is never it: when one of those is read more, the finding names the column
    read most of the rest and compares it with none."""
    from konstruct.outputs.report import hubs

    ranked = hubs(graph, 1, keep=lambda column: not _phantom(graph, column))
    if not ranked or graph.label(ranked[0][0]) in named:
        return None
    column, count = ranked[0]
    other = next((n for c, n in hubs(graph, 2) if c.id != column.id), 0)
    label = graph.label(column)
    derived = len(graph.in_edges(column.id, 'derived_from'))
    joined = count - derived
    readers = [_phrase(derived, 'column')] if derived else []
    if joined:
        verb = 'joins or filters' if joined == 1 else 'join or filter'
        readers.append(f'{"by " if derived else ""}{_phrase(joined, "relation")} that {verb} on it')
    compared = (
        ', more than any other column'
        if other < count
        else ', as much as any other column'
        if other == count
        else ''
    )
    text = f'{label} is read directly by {" and ".join(readers)}{compared}'
    return Finding(
        'read', text, 'see what reads it', f'konstruct impact {shlex.quote(label)} --depth 1', [label]
    )


# gap


GAP_REASONS = {
    'failed': 'could not be analysed',
    'macro': 'renders a macro Konstruct does not know',
    'columns_unknown': 'asks the warehouse for the columns of a relation',
    'star': 'selects * from relations whose columns are unknown',
    'by_position': 'writes its columns by position or merges into it',
}
"""Why a relation's columns can have no upstream column the lineage could follow, by its
``partial_lineage``, as the end of a sentence about its SQL."""


def _gap(graph: Graph, root: Path | None = None) -> Finding | None:
    """The columns of models and built tables the lineage could not follow, told by the relations
    whose SQL could not be analysed, renders a macro Konstruct does not know in a select list, asks
    the warehouse for the columns of a relation or selects * from relations whose columns are
    unknown. A literal, a constant or ``COUNT(*)`` has
    no upstream column either, but its expression says what it is, and a column only dbt's YAML
    documents is not built at all: neither is a gap. Nor is a column only inferred from what reads
    it, which the relation may not have. A column whose expression reaches no column (``?``) has
    none. In ``root``, the dbt project of such a relation, read from its files, whose packages are
    not installed is named when one of the relations, or one upstream of them, could not be
    analysed or renders a macro Konstruct does not know, as the models that call a package's macro
    are those. A model that asks the warehouse for a relation's columns is read as dbt compiles it
    only from dbt's compiled SQL, which the finding says how to get."""
    from konstruct.core.sql import UNRESOLVED
    from konstruct.outputs.report import analyse

    by_owner: dict[str, list[Node]] = {}
    owners: dict[str, Node] = {}
    for column in analyse(graph).no_lineage:
        owner = graph.parent_of(column)
        if (
            column.name
            and column.attrs.get('expression', UNRESOLVED) == UNRESOLVED
            and not column.attrs.get('inferred')
            and owner is not None
            and owner.attrs.get('partial_lineage') in GAP_REASONS
        ):
            by_owner.setdefault(owner.id, []).append(column)
            owners[owner.id] = owner
    if not by_owner:
        return None
    # The relations whose SQL could not be analysed first: the command shows why for the first.
    order = sorted(by_owner, key=lambda o: list(GAP_REASONS).index(owners[o].attrs['partial_lineage']))
    noun = 'model' if all(owners[o].kind in ('model', 'snapshot') for o in order) else 'relation'
    counts = {r: sum(owners[o].attrs['partial_lineage'] == r for o in order) for r in GAP_REASONS}
    parts: list[str] = []
    for reason, count in counts.items():
        if not count:
            continue
        if parts:
            # The models are the subject here, so the verb agrees with their count.
            verb, rest = GAP_REASONS[reason].split(' ', 1)
            parts.append(f'{count} {verb if count == 1 or verb == "could" else verb[:-1]} {rest}')
        else:
            parts.append(f'the SQL of {count} {noun}{"s" if count != 1 else ""} {GAP_REASONS[reason]}')
    # The first column of each relation, then the rest, so the first few named are of several.
    columns = [by_owner[o][0] for o in order] + [c for o in order for c in by_owner[o][1:]]
    labels = [graph.label(column) for column in columns]
    total, its = len(labels), 'its' if len(order) == 1 else 'their'
    shown = labels[:3] + ([f'{total - 3} more'] if total > 3 else [])
    listed = shown[0] if len(shown) == 1 else ', '.join(shown[:-1]) + f' and {shown[-1]}'
    reasons = ', '.join(parts[:-1]) + ' and ' + parts[-1] if len(parts) > 1 else parts[0]
    text = (
        f'{reasons}, so {total} of {its} columns {"has" if total == 1 else "have"} no upstream column: '
        f'{listed}'
    )
    unrendered = _unrendered_upstream(graph, [owners[o] for o in order]) if root is not None else []
    if root is not None and unrendered:
        # The projects of the gap's relations and of what left them unfollowed, never one of
        # seeds alone, such as a package's integration tests.
        projects = {str(r.attrs.get('package')) for r in [*owners.values(), *unrendered]}
        uninstalled = _uninstalled_packages(graph, root, projects)
        if uninstalled:
            text += (
                f'; the dbt packages of {" and ".join(uninstalled)} are not installed, so their macros are '
                'not rendered: run dbt deps, or set [dbt] fetch_packages = true in konstruct.toml'
            )
    if counts['columns_unknown']:
        text += (
            '; Konstruct reads no warehouse for these models, so the columns they ask for are unknown: run '
            'dbt compile or dbt docs generate with a profile that reaches the warehouse, so that the models '
            'are read as dbt compiles them'
        )
    return Finding('gap', text, 'see why', f'konstruct explain {shlex.quote(labels[0])}', labels[:3])


def _unrendered_upstream(graph: Graph, relations: list[Node]) -> list[Node]:
    """``relations`` and the relations upstream of them whose SQL could not be analysed or renders
    a macro Konstruct does not know: what an uninstalled package's macro gives, which leaves the
    relations it feeds with columns of unknown origin too."""
    found = []
    stack, seen = [r.id for r in relations], {r.id for r in relations}
    while stack:
        node = graph.nodes[stack.pop()]
        if node.attrs.get('partial_lineage') in ('failed', 'macro'):
            found.append(node)
        for edge in graph.in_edges(node.id, 'feeds'):
            if edge.source not in seen and edge.source in graph.nodes:
                seen.add(edge.source)
                stack.append(edge.source)
    return found


def _uninstalled_packages(graph: Graph, root: Path, projects: set[str]) -> list[str]:
    """The dbt projects of ``projects`` in ``root`` whose models were read from their files, by
    the graph's record of its sources, that name packages neither installed in ``dbt_packages/``
    nor fetched."""
    from konstruct.inputs import packages

    names = []
    for source in graph.meta.get('sources', []):
        note, path = str(source.get('note', '')), source.get('path')
        if (
            source.get('input') == 'dbt'
            and str(source.get('name')) in projects
            and isinstance(path, str)
            and 'models read from their files' in note
            and 'dbt packages fetched' not in note
            and packages.needed(root / path)
        ):
            names.append(str(source.get('name')))
    return names

"""`konstruct gate`: the check a change must pass before it is proposed.

A coding agent (or a person) runs it before opening a pull request, and the GitHub Action runs
the same check with ``gate: true``. It compares the working tree with the base as
``konstruct diff`` does, and fails when the change:

* **breaks something downstream:** it removes a column that a model, task or dashboard still
  reads;
* **changes what an approved term means:** a term in ``definitions.yml`` whose status is
  approved gets new wording, columns, filters or grain, or a column it names (or one upstream of
  it) is computed differently or loses or gains a row condition, so the term must be approved
  again by its owner;
* **adds a conflicting definition:** a column the change adds or changes, or that changes because
  of it, computes the same business idea as another column in a different way (another filter,
  source, join or aggregation), as ``konstruct conflicts`` finds, unless the two are bound to
  different business terms in ``definitions.yml``, or they are not a measure conflict, group by
  different columns, differ only in their joins and count distinct values, a minimum or a maximum
  over them, which a join that repeats rows leaves as they are (one formula counted by another
  entity);
* **breaks a data law:** a law that ``konstruct verify --laws`` found to hold on every day no
  longer follows from a model's SQL (a join on a key no test covers, a new filter, another factor,
  a SUM become an AVG), as :func:`konstruct.analysis.laws.violations` finds;
* **changes what a consumer pinned:** a column a repository listed in ``repositories`` pins in its
  ``konstruct.lock`` is altered by the change, as ``konstruct lock --check`` would find there.
* **moves sensitive data where it is not marked to go:** a column or an exposure the change
  alters receives sensitive data and nothing marks its model or exposure to hold it, a table
  the change alters copies a masked column in clear, or the change takes a sensitivity mark away
  (see :mod:`konstruct.analysis.sensitivity`).

Each finding says what to do about it, so an agent can fix the change and run the gate again.

Each rule is a check in the plugin registry (:mod:`konstruct.plugins.registry`), as a plugin's
check is, and :func:`gate` runs every check the registry has.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

import sqlglot
from sqlglot import exp

from konstruct.analysis import sensitivity
from konstruct.analysis.conflicts import MEASURE, NAME, Conflict, Conflicts, Side, find_conflicts
from konstruct.analysis.diff import Diff, RelationChange, code_cell, text_cell
from konstruct.core.graph import Graph, column_id
from konstruct.core.sql import PARSE_ERRORS
from konstruct.plugins.api import API_VERSION, CheckContext, Finding, finding_problem, one_line
from konstruct.plugins.registry import describe

if TYPE_CHECKING:
    from konstruct.analysis.laws import Laws
    from konstruct.interfaces.layout import Style
    from konstruct.plugins.registry import Plugin, Plugins

__all__ = ['RULES', 'Finding', 'Gate', 'gate']


@dataclass
class Gate:
    """The result of the gate on one change."""

    base: str
    """The commit compared with, as given."""
    findings: list[Finding] = field(default_factory=list)
    """Everything that stops the change."""
    changed: int = 0
    """Files the change touches."""
    laws_from: str | None = None
    """Where the data laws the change is judged against came from (``konstruct-out/laws.json at
    main``), or that there were none, so no data law was checked."""
    existing: list[Finding] = field(default_factory=list)
    """With ``only_new``, the findings the base has as well, which the change did not bring and
    which do not stop it."""
    name_only: list[Finding] = field(default_factory=list)
    """With ``name_only_listed``, the conflicting definitions between columns that share only a
    name, which are listed and do not stop the change."""
    base_unread: str | None = None
    """With ``only_new``, why the conflicting definitions the base has as well are not known, so
    that every finding counts: the base could not be built from its files, or not in the time the
    gate had."""

    @property
    def passed(self) -> bool:
        """Whether nothing stops the change."""
        return not self.findings

    @property
    def verdict(self) -> str:
        """``Gate passed`` or ``Gate failed``."""
        return 'Gate passed' if self.passed else 'Gate failed'

    def detail(self) -> str:
        """What the verdict rests on: the files changed, or how many findings there are."""
        if self.passed:
            return f'{self.changed} changed file{"s" if self.changed != 1 else ""}, nothing breaks.'
        count = len(self.findings)
        return f'{count} finding{"s" if count != 1 else ""} to fix before proposing the change.'

    def summary(self) -> str:
        """One line: passed, or how many findings there are."""
        return f'{self.verdict}: {self.detail()}'

    def text(self, style: Style | None = None) -> str:
        """The result as the CLI prints it: plain text, as ``str()`` gives, or drawn for a
        terminal with ``style``."""
        from konstruct.interfaces.render import gate_lines, show

        return show(gate_lines, self, style)

    def __str__(self) -> str:
        return self.text()

    def markdown(self) -> str:
        """The result as markdown, for a pull request comment or a job summary."""
        lines = [f'**{self.summary()}**']
        if self.findings:
            lines += ['', '| Rule | Finding | Fix |', '|---|---|---|']
            for finding in self.findings:
                where = f' ({code_cell(finding.path)})' if finding.path else ''
                lines.append(
                    f'| {code_cell(finding.rule)} | {text_cell(finding.message)}{where} | {text_cell(finding.fix)} |'
                )
        if self.existing:
            count = len(self.existing)
            lines += [
                '',
                f'{count} finding{"s" if count != 1 else ""} the base has as well {"are" if count != 1 else "is"} '
                'not counted, as the change did not bring '
                f'{"them" if count != 1 else "it"} (`konstruct gate` without `--only-new` lists '
                f'{"them" if count != 1 else "it"}).',
            ]
        if self.base_unread:
            lines += ['', f'Every conflicting definition is counted: {self.base_unread}.']
        if self.name_only:
            count = len(self.name_only)
            lines += [
                '',
                f'{count} pair{"s" if count != 1 else ""} of columns that share only a name '
                f'{"are" if count != 1 else "is"} {"not listed or" if self.passed else "listed,"} '
                'not counted (`konstruct gate` without `--name-only-listed` counts them, and '
                f'`--json` lists them){"." if self.passed else ":"}',
            ]
            if not self.passed:
                lines += ['', *(f'- {text_cell(f.message)}' for f in self.name_only)]
        if self.laws_from:
            lines += ['', f'Data laws: {self.laws_from}.']
        return '\n'.join(lines) + '\n'

    def to_dict(self) -> dict[str, Any]:
        """The result as JSON-ready data, each finding with its fix."""
        return {
            'passed': self.passed,
            'base': self.base,
            'summary': self.summary(),
            'findings': [{**asdict(f), 'fix': f.fix} for f in self.findings],
            'laws_from': self.laws_from,
            'changed': self.changed,
            'existing': [{**asdict(f), 'fix': f.fix} for f in self.existing],
            'name_only': [{**asdict(f), 'fix': f.fix} for f in self.name_only],
            'base_unread': self.base_unread,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Gate:
        """The result :meth:`to_dict` gave, read back, as the GitHub Action reads the gate's JSON
        to put its findings in the pull request comment."""

        def read(found: list[dict[str, Any]] | None) -> list[Finding]:
            return [
                Finding(str(f['rule']), str(f['message']), f.get('path'), str(f.get('fix') or ''))
                for f in found or []
            ]

        return cls(
            base=str(data.get('base') or ''),
            findings=read(data.get('findings')),
            changed=int(data.get('changed') or 0),
            laws_from=data.get('laws_from'),
            existing=read(data.get('existing')),
            name_only=read(data.get('name_only')),
            base_unread=data.get('base_unread'),
        )


def _changed_columns(graph: Graph, diff: Diff) -> dict[str, RelationChange]:
    """Every column the change alters, by graph id, with the change that alters it: added and
    changed columns, every column of a relation whose row conditions changed, and the columns
    downstream of either."""
    changed: dict[str, RelationChange] = {}
    for relation in diff.relations:
        if not relation.node_id:
            continue
        for column in relation.columns:
            if column.change in ('added', 'changed'):
                changed.setdefault(column_id(relation.node_id, column.column), relation)
                for item in (column.impact or {}).get('columns', []):
                    changed.setdefault(str(item['id']), relation)
        if relation.conditions_added or relation.conditions_removed:
            for node in graph.columns_of(relation.node_id):
                changed.setdefault(node.id, relation)
            for item in (relation.rows_impact or {}).get('columns', []):
                changed.setdefault(str(item['id']), relation)
    return changed


def _name(graph: Graph, node_id: str, fallback: str) -> str:
    """A column's short label, or its full name when another relation shares the short one."""
    node = graph.nodes.get(node_id)
    parent = graph.parent_of(node) if node is not None else None
    if node is None or parent is None:
        return fallback
    if parent.relation and len([n for n in graph.resolve(graph.label(parent)) if n.kind != 'column']) > 1:
        return f'{parent.relation}.{node.name}'
    return graph.label(node)


def gate(
    graph: Graph,
    diff: Diff,
    conflicts: Conflicts | None = None,
    *,
    plugins: Plugins | None = None,
    laws: Laws | None = None,
    laws_from: str | None = None,
    root: Path | None = None,
    conform: dict[str, Any] | None = None,
    measure_conflicts_only: bool = False,
    only_new: bool = False,
    name_only_listed: bool = False,
    base_by: float | None = None,
) -> Gate:
    """The gate for ``diff``, given the graph at the head: every check that ``plugins`` (default:
    Konstruct's own checks) runs. A plugin's check that raises, returns something other than
    findings or cannot be loaded fails the gate with a finding that says so.

    ``conflicts`` are the conflicts at the head, as :func:`~konstruct.analysis.conflicts.find_conflicts`
    finds them. By default the gate finds them itself: every conflict when a plugin's check runs,
    which sees them all, and otherwise only those of the columns the change alters, which are all
    that Konstruct's own checks report, at a cost that grows with the change rather than with the
    square of the columns that share a name. ``laws`` are the data laws as confirmed before the
    change, from ``laws.json``, and ``laws_from`` says where they came from. ``root`` is the
    project's, and ``conform`` the ``conform.json`` recorded before the change. With
    ``measure_conflicts_only``, the checks see only the measure conflicts, not the pairs that share
    only a name or are one measure at another grain. With ``only_new``, a conflicting definition
    the base, built from its files, has as well, between the same two columns (a column of a model
    the change renames standing for what it was) with the same idea and differences, does not
    stop the change: it is kept in :attr:`Gate.existing`. When the base cannot be built, or not by
    ``base_by`` (a time on :func:`time.monotonic`'s clock), every finding counts, and
    :attr:`Gate.base_unread` says why. With
    ``name_only_listed``, a conflicting definition between columns that share only a name does not
    stop the change either: it is kept in :attr:`Gate.name_only`."""
    from konstruct.plugins.registry import Plugins

    registry = plugins or Plugins.builtin()
    checks = registry.group('checks')
    if conflicts is None:
        touching = None if any(not p.builtin for p in checks) else set(_changed_columns(graph, diff))
        conflicts = find_conflicts(graph, touching=touching)
    if measure_conflicts_only:
        conflicts = replace(conflicts, conflicts=conflicts.measures)
    result = Gate(base=diff.shown_base, changed=len(diff.source_files), laws_from=laws_from)
    context = CheckContext(graph=graph, diff=diff, conflicts=conflicts, laws=laws, root=root, conform=conform)
    for plugin in checks:
        result.findings += _run(plugin, context)
    for plugin in registry.failed('checks'):
        result.findings.append(_failure(plugin, f'cannot run: {plugin.error}'))
    if only_new and root is not None and any(f.rule == CONFLICTING for f in result.findings):
        held = _held_at_base(graph, root, diff, measure_conflicts_only, base_by)
        if isinstance(held, str):
            result.base_unread = held
        else:
            old = {(f.message, f.path) for f, key in _conflicting(context) if _is_held(key, *held)}
            result.existing = [
                f for f in result.findings if f.rule == CONFLICTING and (f.message, f.path) in old
            ]
            result.findings = [f for f in result.findings if f not in result.existing]
    if name_only_listed and any(f.rule == CONFLICTING for f in result.findings):
        named = {(f.message, f.path) for f, key in _conflicting(context) if key[0] == NAME}
        result.name_only = [
            f for f in result.findings if f.rule == CONFLICTING and (f.message, f.path) in named
        ]
        result.findings = [f for f in result.findings if f not in result.name_only]
    return result


CONFLICTING = 'conflicting-definition'


def _held_at_base(
    graph: Graph, root: Path, diff: Diff, measure_conflicts_only: bool, by: float | None = None
) -> tuple[set[tuple[Any, ...]], dict[str, str]] | str:
    """The conflicting definitions the base has among the columns the change alters, each as
    :func:`_conflict_key` keys it, with the name of each column of them the head no longer has;
    why not, when the base cannot be built from its files, or not by ``by`` (on
    :func:`time.monotonic`'s clock)."""
    import time
    from contextlib import nullcontext

    from konstruct.inputs.dbt import built_vars
    from konstruct.interfaces.github import FetchError, time_limit

    late = 'the base was not built in the time the gate had'
    left = None if by is None else by - time.monotonic()
    if left is not None and left <= 0:
        return late
    try:
        # Stopped as Ctrl-C would stop it, so the build's workers and files are let go of.
        with nullcontext() if left is None else time_limit(left, 'the base'):
            previous = sensitivity.base_graph(
                root,
                diff.base_commit or diff.base,
                sensitivity.base_cache(),
                vars=built_vars(graph),
                head=graph.meta,
            )
            if previous is None:
                return 'the base could not be built from its files'
            # The columns of the same names as those the change alters, so that a column of a
            # model the change renames or moves is compared with what it was.
            names = {n.name for i in _changed_columns(graph, diff) if (n := graph.nodes.get(i)) is not None}
            touching = {n.id for n in previous.nodes.values() if n.kind == 'column' and n.name in names}
            conflicts = find_conflicts(previous, touching=touching)
    except FetchError:
        return late
    if measure_conflicts_only:
        conflicts = replace(conflicts, conflicts=conflicts.measures)
    keys = {_conflict_key(conflict, _dialect(previous)) for conflict in conflicts.conflicts}
    here = {_column_key(i) for i, n in graph.nodes.items() if n.kind == 'column'}
    gone = {i: i.rpartition('#')[2] for key in keys for i in key[-1] if i not in here}
    return keys, gone


def _column_key(column: str) -> str:
    """A column's id as it reads at either commit: by the last two parts of its relation's name and
    its own, as the base built from its files may name the database otherwise
    (``table.main.ltv#revenue`` for ``table.shop.main.ltv#revenue``)."""
    relation, mark, name = column.partition('#')
    return '.'.join(relation.split('.')[-2:]) + mark + name


def _conflict_key(conflict: Conflict, dialect: str | None = None) -> tuple[Any, ...]:
    """What makes a conflict the same at another commit: its kind, its business idea, every
    difference between the two columns and the two columns themselves (:func:`_is_held` maps a
    column of a model the change renames to what it was). A pair of ``name`` kind that is two
    sums or averages of one name is of kind ``summed`` (:data:`SUMMED`)."""
    differences = tuple(sorted({(d.kind, d.detail) for d in conflict.differences}))
    columns = frozenset(_column_key(c) for c in (conflict.a.column, conflict.b.column))
    kind = conflict.kind
    if kind == NAME and _adds_up(conflict, dialect):
        kind = SUMMED
    return kind, conflict.idea, differences, columns


SUMMED = 'summed'
"""The kind :func:`_conflict_key` gives a pair of columns of one name that each add up or average
an amount, which share no source column: listed as name-only by ``konstruct conflicts``, but the
likeliest name-only pair to be two definitions of one number, so ``name_only_listed`` counts it."""


def _dialect(graph: Graph) -> str | None:
    dialect = graph.meta.get('dialect')
    return dialect if isinstance(dialect, str) else None


def _adds_up(conflict: Conflict, dialect: str | None) -> bool:
    """Whether the two sides of ``conflict`` have one name and each sums or averages an amount."""
    from konstruct.analysis.conflicts import top_function
    from konstruct.analysis.measures import amount

    a, b = conflict.a, conflict.b
    if a.column.rpartition('#')[2].lower() != b.column.rpartition('#')[2].lower():
        return False
    return all(
        top_function(side.composed, dialect) in ('SUM', 'AVG') and amount(side.composed, dialect)
        for side in (a, b)
    )


# Aggregates a repeated row leaves as they are.
_UNREPEATED = (exp.Min, exp.Max, exp.AnyValue, exp.ApproxDistinct, exp.LogicalAnd, exp.LogicalOr)


def _counts_repeats(side: Side, dialect: str | None) -> bool:
    """Whether the side's value changes when a join repeats the rows it reads: it aggregates them
    by a sum, an average, a count of every row or any other aggregate but a count of distinct
    values, a minimum or a maximum. One whose formula cannot be read is taken to."""
    formula = side.composed or side.expression
    if formula is None:
        return True
    try:
        tree = sqlglot.parse_one(formula, read=dialect)
    except PARSE_ERRORS:
        return True
    for aggregate in tree.find_all(exp.AggFunc):
        if isinstance(aggregate, exp.Count) and isinstance(aggregate.this, exp.Distinct):
            continue
        if not isinstance(aggregate, _UNREPEATED):
            return True
    return False


def _is_held(key: tuple[Any, ...], held: set[tuple[Any, ...]], gone: dict[str, str]) -> bool:
    """Whether the base has the conflict ``key`` names: between the same two columns, where a
    column only the head has stands for one of its name only the base has (a model renamed or
    moved), with the same kind, idea and differences."""
    if key in held:
        return True
    *what, columns = key
    for kind, idea, differences, theirs in held:
        if (kind, idea, differences) != tuple(what):
            continue
        left = [c for c in columns if c not in theirs]
        right = [c for c in theirs if c not in columns]
        names = sorted(c.rpartition('#')[2] for c in left)
        if names == sorted(gone.get(c, '') for c in right):
            return True
    return False


def _run(plugin: Plugin, context: CheckContext) -> list[Finding]:
    if plugin.builtin:
        found: list[Finding] = plugin.loaded.check(context)
        return found
    try:
        found = plugin.loaded.check(context)
    except Exception as error:
        return [_failure(plugin, f'raised {describe(error)}')]
    if not isinstance(found, list) or any(finding_problem(f) is not None for f in found):
        return [_failure(plugin, 'returned something other than findings, each with a rule, message and fix')]
    # One line each, as the text, the markdown table and the JSON show them.
    return [
        Finding(
            f'{plugin.name}.{one_line(f.rule)}',
            one_line(f.message),
            one_line(f.path) if f.path is not None else None,
            one_line(f.fix),
        )
        for f in found
    ]


def _failure(plugin: Plugin, what: str) -> Finding:
    return Finding(
        f'{plugin.name}.failed',
        f'the gate check from {plugin.distribution} {plugin.version} {what}',
        fix='Fix or upgrade the plugin.',
    )


@dataclass(frozen=True)
class BuiltinCheck:
    """One of Konstruct's own gate rules, as the registry loads it."""

    description: str
    """What the rule stops."""
    fix: str
    """What to do about a finding of the rule."""
    run: Callable[[CheckContext], list[Finding]]
    api_version: tuple[int, int] = API_VERSION

    def check(self, context: CheckContext) -> list[Finding]:
        """The findings of this rule, each with the rule's fix."""
        return [replace(f, fix=f.fix or self.fix) for f in self.run(context)]


def _breaking(context: CheckContext) -> list[Finding]:
    found: list[Finding] = []
    for relation in context.diff.relations:
        for column in relation.columns:
            if column.breaks:
                found.append(
                    Finding(
                        'breaking',
                        f'{relation.label}.{column.column} is removed but still read by {", ".join(column.breaks)}',
                        relation.path,
                    )
                )
    for relation in context.diff.unread_at_head:
        # Unread is not unchanged: a model something reads that cannot be read at the head may
        # remove a column, so the gate fails closed on it.
        found.append(
            Finding(
                'breaking',
                f'{relation.label} could not be read at the head ({relation.unread["head"]}), so '
                'whether it removes a column something reads is not known',
                relation.path,
                UNREAD_FIX,
            )
        )
    return found


def _approved_definition_changed(context: CheckContext) -> list[Finding]:
    graph, diff = context.graph, context.diff
    found: list[Finding] = []
    for definitions in diff.definitions:
        for name in definitions.approved_changed:
            found.append(
                Finding(
                    'approved-definition-changed',
                    f'{name!r} is approved, but the change gives it a new meaning',
                    definitions.path,
                )
            )
    changed = _changed_columns(graph, diff)
    removed = {
        column_id(r.node_id, c.column): r
        for r in diff.relations
        if r.node_id
        for c in r.columns
        if c.change == 'removed'
    }
    # A removed column is gone from the graph, and so is the term's edge to it: match the names.
    # Each removed column by its full name, and by its short label too where no other relation
    # has that label.
    removed_names: list[tuple[str, bool, RelationChange]] = []
    for r in diff.relations:
        node = graph.nodes.get(r.node_id) if r.node_id else None
        for c in r.columns:
            if c.change == 'removed':
                if node is not None and node.relation:
                    removed_names.append((f'{node.relation}.{c.column}'.lower(), True, r))
                if len([n for n in graph.resolve(r.label) if n.kind != 'column']) <= 1:
                    removed_names.append((f'{r.label}.{c.column}'.lower(), False, r))
    named = {t for d in diff.definitions for t in d.approved_changed}
    for term in sorted((n for n in graph.nodes.values() if n.kind == 'term'), key=lambda n: n.name.lower()):
        if term.attrs.get('status') != 'approved' or term.name in named:
            continue
        hits = [
            (changed.get(e.target) or removed.get(e.target), e.target)
            for e in graph.out_edges(term.id, 'defines')
        ]
        for ref in term.attrs.get('columns', []) or []:
            text = str(ref).lower()
            hits += [
                (r, str(ref))
                for name, qualified, r in removed_names
                if text == name or (qualified and (name.endswith('.' + text) or text.endswith('.' + name)))
            ]
        for altering, target in hits:
            if altering is not None:
                bound = _name(graph, target, target)
                found.append(
                    Finding(
                        'approved-definition-changed',
                        f'{term.name!r} is approved, and the change alters {bound}, which it names',
                        altering.path,
                    )
                )
                break
    return found


def _conflicting_definition(context: CheckContext) -> list[Finding]:
    return [finding for finding, _ in _conflicting(context)]


def _conflicting(context: CheckContext) -> list[tuple[Finding, tuple[Any, ...]]]:
    """The conflicting-definition findings, each with its conflict's :func:`_conflict_key`."""
    graph, conflicts = context.graph, context.conflicts
    changed = _changed_columns(graph, context.diff)
    found: list[tuple[Finding, tuple[Any, ...]]] = []

    def terms_of(column: str) -> set[str]:
        return {e.source for e in graph.in_edges(column, 'defines') if e.attrs.get('role') != 'input'}

    seen: set[frozenset[str]] = set()
    for conflict in conflicts.conflicts:
        mine_terms, their_terms = terms_of(conflict.a.column), terms_of(conflict.b.column)
        if mine_terms and their_terms and not mine_terms & their_terms:
            # Each side is bound to a business term of its own: two definitions, on purpose.
            continue
        if (
            conflict.kind != MEASURE
            and conflict.grains_differ
            and not (conflict.a.metric or conflict.b.metric)
            and all(d.kind == 'join' for d in conflict.differences)
            and not any(
                _counts_repeats(side, _dialect(graph))
                for side, name in ((conflict.a, 'a'), (conflict.b, 'b'))
                if any(d.side in (name, None) for d in conflict.differences)
            )
        ):
            # One formula over the same source columns and filters, joined to other rows to count
            # by another entity (distinct customers per day, per discount code): one definition at
            # two grains, which `konstruct conflicts --all` lists. A sum, an average or a count of
            # every row over the join counts again each row the join repeats, and that stops it,
            # as does a join that repeats rows at one grain.
            continue
        for side, other in ((conflict.a, conflict.b), (conflict.b, conflict.a)):
            source = changed.get(side.column)
            # A pair is one finding, whichever of its columns the change alters.
            pair = frozenset((side.column, other.column))
            if source is None or pair in seen:
                continue
            seen.add(pair)
            key = _conflict_key(conflict, _dialect(graph))
            differences = '; '.join(f'{d.kind} {d.detail}' for d in conflict.differences[:2])
            if conflict.kind != MEASURE:
                # Kept, so the gate fails as it did; said, so a reader knows what kind of pair it is.
                differences += (
                    '; one measure at another grain'
                    if conflict.kind != NAME
                    else '; they share only a name, and each adds up an amount'
                    if key[0] == SUMMED
                    else '; they share only a name'
                )
            mine, theirs = _name(graph, side.column, side.label), _name(graph, other.column, other.label)
            found.append(
                (
                    Finding(
                        CONFLICTING,
                        f'{mine} computes {conflict.idea!r} differently from {theirs} ({differences})',
                        source.path,
                    ),
                    key,
                )
            )
    return found


def _data_law_broken(context: CheckContext) -> list[Finding]:
    from konstruct.analysis.diff import removed_tests, rendered_now
    from konstruct.analysis.laws import propose, violations

    laws, graph, changed = context.laws, context.graph, context.diff.paths
    if laws is None or not changed or not any(law.always_held for law in laws.laws):
        return []
    root = Path(str(graph.meta.get('root', '.')))
    # Only the models the laws run through, each as its file reads now: without dbt, the
    # manifest's compiled SQL is from before the edit.
    models = laws.models()
    head = propose(
        graph,
        root,
        models=models,
        sql=rendered_now(graph, root, models),
        without_tests=removed_tests(graph, context.diff),
    )
    return [
        Finding('data-law-broken', f'the change breaks a law that held on all the data: {v}', v.path)
        for v in violations(graph, laws, head, changed=changed)
    ]


def _consumer_pin_changed(context: CheckContext) -> list[Finding]:
    from konstruct.analysis.lock import FILE_NAME, LockError, check, consumer_lockfiles, upstream_reads

    graph, diff = context.graph, context.diff
    if not graph.meta.get('repositories'):
        return []
    # A pin judges the change only where the change alters its column, so a consumer that has not
    # re-locked since an earlier change fails its own check, not every change after it.
    altered = set(_changed_columns(graph, diff))
    altered |= {column_id(r.node_id, c.column) for r in diff.relations if r.node_id for c in r.columns}
    # A reworded approved term can change any pin bound to it, whichever column it names.
    reworded = any(d.approved_changed for d in diff.definitions)
    if not altered and not reworded:
        return []
    root = Path(str(graph.meta.get('root', '.')))
    found: list[Finding] = []
    for consumer, path in consumer_lockfiles(graph, root):
        try:
            result = check(
                graph, root, path=path, consumer=consumer, history=False, only=None if reworded else altered
            )
        except LockError as error:
            # Only a change to what the consumer reads needs its lockfile to be judged.
            if altered & {n.id for n in upstream_reads(graph, consumer)}:
                found.append(
                    Finding('consumer-pin-changed', f'the lockfile of {consumer} cannot be checked: {error}')
                )
            continue
        for change in result.changes:
            if (
                reworded
                and 'definition' not in change.reasons
                and not _pinned_in(graph, change.column, altered)
            ):
                continue
            what = ', '.join(change.reasons)
            shown = (
                f' (locked {change.formula_before}; now {change.formula_after})'
                if 'formula' in change.reasons
                else ''
            )
            found.append(
                Finding(
                    'consumer-pin-changed',
                    f'{consumer} pins {change.column} in its {FILE_NAME}, and the change alters '
                    f'its {what}{shown}',
                    change.path,
                    f'Keep what {change.column} means, or agree the change with {consumer}, who '
                    f'accept it with `{change.accept}`.',
                )
            )
        # A pin written in another canonical form whose difference was set aside as maybe the
        # form's is still a pinned column the change alters.
        for pin in result.reprinted:
            if reworded and not _pinned_in(graph, pin.column, altered):
                continue
            found.append(
                Finding(
                    'consumer-pin-changed',
                    f'{consumer} pins {pin.column} in its {FILE_NAME}, and the change alters it; the '
                    f'lockfile was written with canonical form {result.canonical}, which this Konstruct '
                    'does not write, so how the pin changed cannot be told apart from the change of form',
                    pin.path,
                    f'Keep what {pin.column} means, or agree the change with {consumer}, who re-lock after '
                    'review with `konstruct lock --update`.',
                )
            )
    return found


def _pinned_in(graph: Graph, column: str, altered: set[str]) -> bool:
    """Whether the pinned ``column`` (``relation.column``) is one of the ``altered`` columns."""
    from konstruct.analysis.lock import find

    node = find(graph, column)
    return node is None or node.id in altered


UNREAD_FIX = (
    'Write the model so Konstruct can read it (the reason is in the finding), or check by hand '
    'that it keeps every column the models downstream read.'
)
"""The fix of a model the change made unreadable: no column is known to be removed, so keeping one
is not the fix. A model unread at both sides is not a finding (`Diff.unread_at_head`)."""

BREAKING = BuiltinCheck(
    'a removed column that something downstream still reads',
    'Keep the column, or change the models that read it in the same change.',
    _breaking,
)
APPROVED_DEFINITION_CHANGED = BuiltinCheck(
    'a change to what an approved business term means',
    "Ask the term's owner to re-approve it before the change is merged.",
    _approved_definition_changed,
)
CONFLICTING_DEFINITION = BuiltinCheck(
    'a changed column that computes a business idea differently from another',
    'Compute it the way the existing column does, or bind each to its own term in definitions.yml.',
    _conflicting_definition,
)

DATA_LAW_BROKEN = BuiltinCheck(
    'a change that breaks a data law which held on all the data',
    'Keep what the law relies on (a join on a tested key, the filters, the factor, the aggregate), '
    'or, if the change is meant, run `konstruct verify --laws` once it is merged.',
    _data_law_broken,
)
CONSUMER_PIN_CHANGED = BuiltinCheck(
    'a change to a column that a consuming repository pins in its konstruct.lock',
    'Keep what the column means, or agree the change with the consumer, who accept it with '
    '`konstruct lock --update`.',
    _consumer_pin_changed,
)


def _sensitive_flow(context: CheckContext) -> list[Finding]:
    return sensitivity.gate_findings(context)


SENSITIVE_FLOW = BuiltinCheck(
    'sensitive data moved into a model or exposure not marked to hold it, a masked column copied in '
    'clear, or a sensitivity mark taken away',
    sensitivity.FLOW_FIX,
    _sensitive_flow,
)


def recorded_conform(root: Path, out_dir: Path, base: str | None = None) -> dict[str, Any] | None:
    """The ``conform.json`` committed at ``base`` (default: the merge base with main), or with no
    git base to read, the one in ``out_dir``; None when there is none or it cannot be read."""
    import subprocess

    from konstruct.analysis.diff import DiffError, default_base, file_at, resolve_ref
    from konstruct.core import jsonio

    path = out_dir / 'conform.json'
    text: str | None = None
    top = subprocess.run(
        ['git', '-C', str(root), 'rev-parse', '--show-toplevel'], capture_output=True, text=True, check=False
    )
    if top.returncode == 0:
        repository = Path(top.stdout.strip()).resolve()
        try:
            ref = resolve_ref(root, base) if base else default_base(root)
            text = file_at(repository, ref, path.resolve().relative_to(repository).as_posix())
        except (DiffError, ValueError):
            text = None
    elif path.is_file():
        text = path.read_text(encoding='utf-8')
    try:
        found = jsonio.loads(text) if text else None
    except ValueError:
        return None
    return found if isinstance(found, dict) else None


def _platform_definition_differs(context: CheckContext) -> list[Finding]:
    """A metric of a semantic layer that conformed to the code when ``konstruct conform`` last
    recorded it (or whose required filters held, with no formula to compare), and is now an error,
    or can no longer be compared because the graph lost what it reads: the layers it read are
    checked again at the head. A change that only removes or alters the metric it was compared
    with is the pair's finding, not the metric's."""
    from konstruct.inputs.warehouse import read_layers
    from konstruct.interfaces.project import conform_layers
    from konstruct.semantics.ontology import derive

    recorded, root = context.conform, context.root
    if not recorded or root is None:
        return []

    def where(path: str) -> str:
        try:
            return str(Path(path).resolve().relative_to(root.resolve()))
        except ValueError:
            return path

    paths = {d['key']: where(d['path']) for d in recorded.get('documents', [])}
    # `held`: the filters it was required to hold held, and there was no formula to compare.
    held = {
        (paths.get(f['document'], f['document']), f['name'])
        for f in recorded.get('findings', [])
        if f.get('kind') == 'metric' and (f.get('verdict') == 'conforms' or f.get('held'))
    }
    layers = []
    for relative in recorded.get('inputs', []):
        path = root / relative
        if path.is_file():
            layers += read_layers(path.read_text(encoding='utf-8', errors='replace'), str(path))[0]
    if not held or not layers:
        return []
    result = conform_layers(context.graph, derive(context.graph), layers)
    # The document says which file it is, so a path with a `#` in it is not cut at that.
    now = {d['key']: where(d['path']) for d in result.documents}
    found = []
    for item in result.findings:
        if item['kind'] == 'pair' and item['severity'] == 'error':
            # Two layers that agreed now compute the concept differently.
            ours = [(now[layer['document']], layer['name']) for layer in item['layers']]
            if any(key in held for key in ours):
                (one, two) = item['layers']
                shown = now[one['document']]
                found.append(
                    Finding(
                        'platform-definition-differs',
                        f'{shown}: metric {one["name"]} and {two["name"]} in {now[two["document"]]}: {item["detail"]}',
                        shown,
                    )
                )
            continue
        # A metric that is now an error, or that the graph no longer lets Konstruct read.
        if item['kind'] != 'metric' or not (
            item['severity'] == 'error'
            or item['verdict'] in ('unparsed', 'column-missing')
            or (item['verdict'] == 'unbound' and item.get('cause') == 'graph')
        ):
            continue
        shown = now[item['document']]
        if (shown, item['name']) in held:
            found.append(
                Finding(
                    'platform-definition-differs',
                    f'{shown}: metric {item["name"]} {item["verdict"]}: {item["detail"]}',
                    shown,
                )
            )
    return found


PLATFORM_DEFINITION_DIFFERS = BuiltinCheck(
    'a metric of a deployed semantic layer that conformed to the code and no longer does',
    'Change the layer to what the code computes now, or the code back; `konstruct conform` shows the difference.',
    _platform_definition_differs,
)

RULES = {
    'breaking': BREAKING.fix,
    'approved-definition-changed': APPROVED_DEFINITION_CHANGED.fix,
    'conflicting-definition': CONFLICTING_DEFINITION.fix,
    'data-law-broken': DATA_LAW_BROKEN.fix,
    'consumer-pin-changed': CONSUMER_PIN_CHANGED.fix,
    'platform-definition-differs': PLATFORM_DEFINITION_DIFFERS.fix,
    'sensitive-flow': sensitivity.FLOW_FIX,
    'unmasked-copy': sensitivity.UNMASKED_FIX,
    'sensitivity-removed': sensitivity.REMOVED_FIX,
}
"""Each of Konstruct's own rules with its fix."""

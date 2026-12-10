"""The crew's business memory: what ``konstruct crew`` found, decided and answered, each item pinned
to the facts it rests on, and marked stale the moment one of them changes.

The store is the Rust core's (``src/memory/``): content-addressed items in
``konstruct-out/memory/``, the index of their pinned keys, and the invalidation, which visits each
key and each pin once. This module says what the facts are and computes their digests now:

- ``column:<node id>``: the digest of the column's composed formula
  (:class:`~konstruct.semantics.world_facts.Formulas`), which covers its whole way to source, so a
  column reformulated anywhere upstream, or a source moved, changes it;
- ``term:<node id>``: the digest of a governed definition's wording, status, filters, unit,
  grain and columns;
- ``metric:<name>``: the digest of a metric of the world (:mod:`konstruct.semantics.world_facts`),
  governed or proposed from the code: its definition, status, required filters, formula and the
  conditions on its rows (the joins, filters and grouping composed down to source), so a filter
  changed in a model on the way changes it even where no formula did;
- ``relation:<node id>``: the digest of a relation's rows and columns: each column's pin
  fingerprint (:class:`~konstruct.analysis.lock.Pinner`: its composed formula, sources and the
  joins, filters and grouping composed down to source) and the relation's own conditions, so a
  count or a ``select *`` that reads no column by name goes stale when a filter on the way changes,
  and a relation deleted is gone;
- ``file:<path>``: the digest of a file's bytes, so a number computed from a data file goes stale
  when the file does, and a decision when a file it changes is changed.

An item rests on at least one fact: one that would rest on none could never go stale, so it is
refused.

An item keeps the composed formula of each column and the facts of each metric it is pinned to, so
a stale item says what the formula or the conditions were and what they are now. A stale item is
never recalled as fact: it is shown as stale, with the change, for an agent to verify again or
leave out.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from konstruct._core import MemoryStore, memory_digest
from konstruct.core import jsonio

if TYPE_CHECKING:
    from konstruct.analysis.answers import Result
    from konstruct.analysis.lock import Pinner
    from konstruct.core.graph import Graph, Node
    from konstruct.interfaces.project import Project
    from konstruct.semantics.world_facts import Formulas

__all__ = ['KINDS', 'Memory', 'MemoryItem', 'MemoryStore', 'memory_digest', 'no_link']

KINDS = ('finding', 'decision', 'incident', 'answer')
"""What the crew remembers: a finding of an investigation, a decision (a change that passed the
gate), an incident (an event the Lead judged material) and an answered question with its receipt."""
FILE_BYTES = 256 << 20
"""The largest data file whose bytes are digested; a larger one is pinned by its absence."""
_NOT_RELATIONS = frozenset({'column', 'term', 'dag', 'task', 'exposure'})
"""The kinds of node that are not a relation a ``relation:`` pin covers."""
METRIC_FACTS = ('definition', 'status', 'filters', 'formula', 'rows', 'unit', 'currency', 'grain', 'columns')
"""What a metric pin covers: what it means and how its rows are chosen, not where it is written."""


@dataclass
class MemoryItem:
    """One item of memory, with its status."""

    id: str
    kind: str
    seq: int
    summary: str
    status: str
    """``fresh``, ``stale`` (a fact it rests on changed: :attr:`changes`), ``superseded`` (an item
    that re-verified it replaced it) or ``dropped``."""
    pins: list[tuple[str, str]] = field(default_factory=list)
    changes: list[dict[str, Any]] = field(default_factory=list)
    """For a stale item, each pinned fact that changed: its key, the digest before, the digest
    after (None when the fact is gone), and for a column its formula before and after."""
    reason: str | None = None
    replaced_by: str | None = None
    body: dict[str, Any] | None = None

    @property
    def fresh(self) -> bool:
        return self.status == 'fresh'

    def why_stale(self) -> list[str]:
        """Each change that made the item stale, in words."""
        lines: list[str] = []
        for change in self.changes:
            kind, _, name = str(change['key']).partition(':')
            what = {
                'column': 'the formula of column',
                'term': 'the definition',
                'file': 'the data file',
                'metric': 'the metric',
                'relation': 'the rows or columns of relation',
            }
            subject = f'{what.get(kind, kind)} {name}'
            if change.get('after') is None:
                lines.append(f'{subject} is gone')
            elif change.get('facts_before') is not None and change.get('facts_after') is not None:
                lines.append(
                    f'{subject} changed: {_facts_changed(change["facts_before"], change["facts_after"])}'
                )
            elif change.get('formula_before') and change.get('formula_after'):
                lines.append(
                    f'{subject} changed from {change["formula_before"]} to {change["formula_after"]}'
                )
            else:
                lines.append(f'{subject} changed')
        return lines

    def to_dict(self) -> dict[str, Any]:
        return {
            'id': self.id,
            'kind': self.kind,
            'seq': self.seq,
            'summary': self.summary,
            'status': self.status,
            'pins': [list(p) for p in self.pins],
            'changes': self.changes,
            'why_stale': self.why_stale(),
            'reason': self.reason,
            'replaced_by': self.replaced_by,
            'body': self.body,
        }


def _item(entry: Mapping[str, Any], body: dict[str, Any] | None = None) -> MemoryItem:
    changes = [dict(c) for c in entry['changes']]
    formulas = (body or {}).get('formulas') or {}
    metrics = (body or {}).get('metrics') or {}
    for change in changes:
        before = formulas.get(change['key'])
        if before:
            change['formula_before'] = before
        if change['key'] in metrics:
            change['facts_before'] = metrics[change['key']]
    return MemoryItem(
        id=entry['id'],
        kind=entry['kind'],
        seq=entry['seq'],
        summary=entry['summary'],
        status=entry['status'],
        pins=[tuple(p) for p in entry['pins']],
        changes=changes,
        reason=entry['reason'],
        replaced_by=entry['replaced_by'],
        body=body,
    )


class Memory:
    """The memory of one project, in ``konstruct-out/memory/`` (or ``directory``)."""

    def __init__(self, project: Project, directory: Path | None = None) -> None:
        self.project = project
        self.directory = directory or project.out_dir / 'memory'
        no_link(project.out_dir, self.directory)
        self.store = MemoryStore(self.directory)
        self._formulas: Formulas | None = None
        self._graph: Graph | None = None
        self._pinner: tuple[Graph, Pinner] | None = None
        self._world: tuple[Graph, dict[str, dict[str, Any]]] | None = None

    # Facts now

    def _formulas_now(self) -> Formulas:
        from konstruct.semantics.world_facts import Formulas

        graph = self.project.graph
        if self._formulas is None or self._graph is not graph:
            self._formulas, self._graph = Formulas(graph), graph
        return self._formulas

    def _pinner_now(self) -> Pinner:
        from konstruct.analysis.lock import Pinner

        graph = self.project.graph
        if self._pinner is None or self._pinner[0] is not graph:
            self._pinner = (graph, Pinner(graph, self.project.root, None))
        return self._pinner[1]

    def relation(self, node: Node) -> str:
        """The digest of a relation's rows and columns: each column's pin fingerprint, which
        composes its formula and the conditions on its rows down to source, and the relation's own
        conditions."""
        graph = self.project.graph
        pinner = self._pinner_now()
        columns: dict[str, str] = {}
        for column in graph.columns_of(node.id):
            try:
                columns[column.name] = pinner.pin(column).fingerprint
            except Exception:  # a column that cannot be pinned is compared by its composed formula
                columns[column.name] = self._formulas_now().digest(column)
        conditions = sorted(str(c) for c in (node.attrs or {}).get('conditions') or [])
        return memory_digest(
            jsonio.dumps({'kind': node.kind, 'columns': columns, 'conditions': conditions}, sort_keys=True)
        )

    def metrics(self) -> dict[str, dict[str, Any]]:
        """Each metric of the world as a pin covers it, by name."""
        from konstruct.semantics.world_facts import world_of

        graph = self.project.graph
        if self._world is None or self._world[0] is not graph:
            world = world_of(graph, root=self.project.root, every=False)
            found = {
                name: {k: resolved.get(k) for k in METRIC_FACTS}
                for name, facts in world.metrics.items()
                for resolved in [world.resolved(facts)]
            }
            self._world = (graph, found)
        return self._world[1]

    def fact(self, key: str) -> str | None:
        """The digest of the fact ``key`` names now, or None when it is gone."""
        kind, _, name = key.partition(':')
        graph = self.project.graph
        if kind == 'column':
            node = graph.nodes.get(name)
            return self._formulas_now().digest(node) if node is not None and node.kind == 'column' else None
        if kind == 'term':
            term = graph.nodes.get(name)
            return _term_digest(term) if term is not None and term.kind == 'term' else None
        if kind == 'relation':
            node = graph.nodes.get(name)
            return self.relation(node) if node is not None and node.kind not in _NOT_RELATIONS else None
        if kind == 'metric':
            facts = self.metrics().get(name)
            return None if facts is None else memory_digest(jsonio.dumps(facts, sort_keys=True))
        if kind == 'file':
            from konstruct._core import seedfiles_read

            try:
                return memory_digest(seedfiles_read(self.project.root, name, FILE_BYTES))
            except OSError:
                return None
        return None

    def formula(self, column_id: str) -> str | None:
        """The composed formula of a column now, for a stale item to show."""
        node = self.project.graph.nodes.get(column_id)
        if node is None or node.kind != 'column':
            return None
        formulas = self._formulas_now()
        texts: dict[str, str] = {}
        try:
            formulas.word(node, texts)
        except Exception:  # a formula that cannot be composed is shown by its digest only
            return None
        return texts.get(formulas.digest(node))

    def pins(self, keys: Iterable[str]) -> list[tuple[str, str]]:
        """Each of ``keys`` with its digest now; a key whose fact is gone is left out."""
        found: list[tuple[str, str]] = []
        for key in dict.fromkeys(keys):
            digest = self.fact(key)
            if digest is not None:
                found.append((key, digest))
        return found

    def named_keys(self, names: Iterable[str]) -> list[str]:
        """The facts a text rests on by the nodes it names: a column and the relation that holds it,
        a relation, and a governed definition with its metric. A name the graph does not hold
        gives none."""
        graph = self.project.graph
        keys: list[str] = []
        for name in names:
            try:
                found = self.project.describe(name).node
            except Exception:  # a name the graph does not hold rests on nothing
                continue
            node = graph.nodes.get(found.id) if found is not None else None
            if node is None:
                continue
            if node.kind == 'column':
                keys.append(f'column:{node.id}')
                parent = graph.parent_of(node)
                if parent is not None:
                    keys.append(f'relation:{parent.id}')
            elif node.kind == 'term':
                keys += [f'term:{node.id}', f'metric:{node.name}']
            elif node.kind not in _NOT_RELATIONS:
                keys.append(f'relation:{node.id}')
        return list(dict.fromkeys(keys))

    def result_keys(self, result: Result) -> list[str]:
        """The facts a computed result rests on: every relation its query reads, with its rows and
        columns in the digest, every column it reads, with its whole way to source, the governed
        definitions it follows, and the data files it reads."""
        from konstruct.core.sql import file_relation

        graph = self.project.graph
        keys: list[str] = [f'relation:{r.id}' for r in _relations_read(self.project, result.sql)]
        read = _columns_read(self.project, result.sql)
        labels: set[str] = set()
        for column in read:
            keys.append(f'column:{column.id}')
            labels.add(graph.label(column))
        for definition in result.definitions:
            term = _term_node(graph, str(definition.get('name') or ''))
            if term is not None:
                keys.append(f'term:{term.id}')
                keys.append(f'metric:{term.name}')
        for name, facts in sorted(self.metrics().items()):
            if labels & set(facts.get('columns') or []):
                keys.append(f'metric:{name}')
        files: list[str] = []
        for column in read:
            for step in graph.trace(column):
                parent = graph.parent_of(step.node) if step.node.kind == 'column' else None
                if parent is not None and parent.kind == 'file':
                    files.extend(_paths(parent))
        try:
            from sqlglot import exp

            from konstruct.analysis.verify import read_only_query

            dialect = str(graph.meta.get('dialect') or 'duckdb')
            for table in read_only_query(result.sql, dialect).find_all(exp.Table):
                found = file_relation(table, dialect) if not table.name else None
                if found is not None:
                    files.extend(str(p) for p in found[1].get('paths', []))
        except Exception:  # the query was run, so it reads; a file it names that cannot be read is not pinned
            pass
        keys.extend(f'file:{p}' for p in dict.fromkeys(files))
        return list(dict.fromkeys(keys))

    # Items

    def remember(self, kind: str, body: Mapping[str, Any], keys: Iterable[str], summary: str) -> MemoryItem:
        """Store an item pinned to the facts ``keys`` name, as they are now, with the composed
        formula of each column it rests on."""
        if kind not in KINDS:
            raise ValueError(f'a memory item is one of {", ".join(KINDS)}')
        pins = self.pins(keys)
        if not pins:
            raise ValueError('the item rests on no fact the graph holds, so it could never go stale')
        formulas = {
            key: text
            for key, _ in pins
            if key.startswith('column:') and (text := self.formula(key.partition(':')[2])) is not None
        }
        metrics = {key: self.metrics()[key.partition(':')[2]] for key, _ in pins if key.startswith('metric:')}
        whole = {**body, 'formulas': formulas, 'metrics': metrics}
        item_id, _ = self.store.add(kind, jsonio.dumps(whole, sort_keys=True), pins, summary)
        self.store.save()
        return self.get(item_id)

    def get(self, item_id: str) -> MemoryItem:
        """One item, with its body.

        Raises:
            KeyError: There is no such item.
        """
        entry = self.store.entry(item_id)
        if entry is None:
            raise KeyError(item_id)
        return _item(entry, jsonio.loads(self.store.body(item_id)))

    def items(self, statuses: Sequence[str] | None = None) -> list[MemoryItem]:
        """Every item, in the order stored, or those of ``statuses``; without bodies."""
        return [_item(e) for e in self.store.entries(list(statuses) if statuses else None)]

    def recall(self, text: str = '', *, stale: bool = True, limit: int = 20) -> list[MemoryItem]:
        """The items whose summary best matches ``text``, with their bodies: fresh ones, and stale
        ones too unless ``stale`` is false, each marked."""
        statuses = ['fresh', 'stale'] if stale else ['fresh']
        found = self.store.search(text, statuses, limit)
        return [_item(e, jsonio.loads(self.store.body(e['id']))) for e in found]

    def refresh(self) -> list[MemoryItem]:
        """Compare every fact a fresh item rests on with the graph as it is now, mark stale every item
        one of whose facts changed, and save. Returns the items that went stale, each with the
        exact change, and for a column its formula before and after."""
        current = {key: self.fact(key) for key in self.store.live_keys()}
        found = self.store.invalidate(current)
        self.store.save()
        return [self._explained(entry) for entry in found['stale']]

    def stale(self) -> list[MemoryItem]:
        """Every stale item, with its body and each change explained against the graph now."""
        return [self._explained(entry) for entry in self.store.entries(['stale'])]

    def _explained(self, entry: Mapping[str, Any]) -> MemoryItem:
        item = _item(entry, jsonio.loads(self.store.body(entry['id'])))
        for change in item.changes:
            kind, _, name = str(change['key']).partition(':')
            if change.get('after') is None:
                continue
            if kind == 'column':
                change['formula_after'] = self.formula(name)
            elif kind == 'metric' and 'facts_before' in change:
                change['facts_after'] = self.metrics().get(name)
        return item

    def supersede(self, old: str, new: str) -> None:
        self.store.supersede(old, new)
        self.store.save()

    def drop(self, item_id: str, reason: str) -> None:
        self.store.drop(item_id, reason)
        self.store.save()

    def observe(self, metric: str, value: float) -> dict[str, Any] | None:
        """Keep ``value`` as the latest of ``metric``, and give the band the values before it drew,
        when there were enough."""
        band = self.store.band(metric)
        self.store.observe(metric, value)
        self.store.save()
        return band


def no_link(base: Path, path: Path) -> None:
    """Refuse ``path`` when it, or a directory between ``base`` and it, is a link: what is written
    under ``konstruct-out`` stays there.

    Raises:
        ValueError: It is a link, or is reached through one.
    """
    try:
        parts = path.relative_to(base).parts
    except ValueError:
        parts = ()
    for at in [base.joinpath(*parts[: i + 1]) for i in range(len(parts))] or [path]:
        if at.is_symlink():
            raise ValueError(f'{at} is a link: Konstruct does not write through one')


def _facts_changed(before: Mapping[str, Any], after: Mapping[str, Any]) -> str:
    """What changed between two metrics' facts, in words."""
    parts: list[str] = []
    for key in METRIC_FACTS:
        old, new = before.get(key), after.get(key)
        if old == new:
            continue
        if isinstance(old, list) or isinstance(new, list):
            added = [str(x) for x in new or [] if x not in (old or [])]
            removed = [str(x) for x in old or [] if x not in (new or [])]
            words = []
            if added:
                words.append('added ' + '; '.join(added[:5]))
            if removed:
                words.append('removed ' + '; '.join(removed[:5]))
            parts.append(f'{key}: {", ".join(words)}')
        else:
            parts.append(f'{key} from {old} to {new}')
    return '; '.join(parts) or 'its facts changed'


def _term_digest(term: Node) -> str:
    """The digest of a definition: what it says and requires, not where it is written."""
    shown = {k: v for k, v in (term.attrs or {}).items() if k not in ('line',)}
    return memory_digest(
        jsonio.dumps({'name': term.name, 'definition': term.description, 'attrs': shown}, sort_keys=True)
    )


def _term_node(graph: Graph, name: str) -> Node | None:
    folded = name.strip().lower()
    for node in graph.nodes.values():
        if node.kind == 'term' and (node.name.lower() == folded or node.id == name):
            return node
    return None


def _paths(node: Node) -> list[str]:
    paths = (node.attrs or {}).get('paths') or []
    return [str(p) for p in paths if isinstance(p, str)]


def _query(project: Project, sql: str) -> Any:
    from konstruct.analysis.verify import read_only_query

    dialect = str(project.graph.meta.get('dialect') or 'duckdb')
    try:
        return read_only_query(sql, dialect)
    except Exception:  # not one query that reads: it was never run, so it pins nothing
        return None


def _columns_read(project: Project, sql: str) -> list[Node]:
    """The column nodes a query reads, as Konstruct's lineage resolves them."""
    from konstruct.analysis.answers import Runner

    tree = _query(project, sql)
    columns: list[Node] = [] if tree is None else Runner(project)._columns(tree)
    return columns


def _relations_read(project: Project, sql: str) -> list[Node]:
    """The relations a query reads, its tables and data files, as Konstruct resolves them."""
    from konstruct.analysis.answers import Runner

    tree = _query(project, sql)
    relations: list[Node] = [] if tree is None else Runner(project)._relations(tree)
    return relations

"""The Python API: one object for a project, its graph and every question Konstruct answers.

Example::

    import konstruct

    project = konstruct.Project('path/to/repo')
    project.build(update=True)
    walk = project.impact('orders.amount')
    print(walk.summary())
    for column in walk.columns:
        print(column.label, column.transform, column.path)
"""

from __future__ import annotations

import builtins
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from konstruct.analysis import query
from konstruct.core import jsonio
from konstruct.core.formats import document
from konstruct.core.graph import Graph, Node

if TYPE_CHECKING:
    from konstruct.analysis.answers import AnswerCheck
    from konstruct.analysis.assure import Assured
    from konstruct.analysis.assure import Verified as AssureVerified
    from konstruct.analysis.atlas import Benchmark
    from konstruct.analysis.attest import AttestLedger, AttestSample, AttestVerification
    from konstruct.analysis.checksql import HistoryCheck, SqlCheck
    from konstruct.analysis.compile import Compiled
    from konstruct.analysis.conflict_data import ConflictsOnData
    from konstruct.analysis.conflicts import Conflicts
    from konstruct.analysis.contract import ContractCheck
    from konstruct.analysis.diff import Diff
    from konstruct.analysis.diligence import Packed as DiligencePacked
    from konstruct.analysis.diligence import Verified as DiligenceVerified
    from konstruct.analysis.english import English
    from konstruct.analysis.erasure import ErasureMap
    from konstruct.analysis.explain import Explanation
    from konstruct.analysis.findings import TopFindings
    from konstruct.analysis.gate import Gate
    from konstruct.analysis.handshake import HandshakeAnswer, HandshakeOffer, HandshakeResult
    from konstruct.analysis.heal import Heal
    from konstruct.analysis.history import History
    from konstruct.analysis.joins import Joins
    from konstruct.analysis.laws import Laws
    from konstruct.analysis.lock import LockCheck, LockResult
    from konstruct.analysis.mutation import MutationTesting
    from konstruct.analysis.pledge import (
        PledgeAnswer,
        PledgeOffer,
        PledgeResult,
        PledgeVerification,
        Schedule,
        ScheduleCheck,
    )
    from konstruct.analysis.proofs import Audited, Opened, Proved
    from konstruct.analysis.question import Brief
    from konstruct.analysis.receipts import Receipt, ReceiptCheck
    from konstruct.analysis.redefine import Redefinition
    from konstruct.analysis.release_notes import ReleaseNotes
    from konstruct.analysis.review import Review
    from konstruct.analysis.sensitivity import Sensitivity, Settings
    from konstruct.analysis.simulate import Simulation
    from konstruct.analysis.timeline import Timeline
    from konstruct.analysis.twin import Twin
    from konstruct.analysis.verify import Engine, Verification
    from konstruct.analysis.why import Why
    from konstruct.analysis.whymoved import WhyMoved
    from konstruct.engine.build import BuildResult
    from konstruct.engine.config import Config
    from konstruct.engine.trust import Trust
    from konstruct.engine.watch import Judged
    from konstruct.interfaces.agent import Change
    from konstruct.interfaces.ask import Answer
    from konstruct.interfaces.claude import Client, Limits
    from konstruct.interfaces.crew import CrewRun, Watch
    from konstruct.interfaces.crew_bus import Budget
    from konstruct.interfaces.layout import Style
    from konstruct.plugins.registry import Plugins
    from konstruct.semantics.ontology import Ontology
    from konstruct.semantics.world import Connection, EntityDetail, Metrics

OUT_DIR = 'konstruct-out'


def find_out_dir(start: Path) -> Path:
    """Find the output directory for ``start``.

    Args:
        start: A project root, or any directory inside one.

    Returns:
        The nearest ``konstruct-out`` at or above ``start`` that holds a ``graph.json``, otherwise
        ``start/konstruct-out``.
    """
    start = start.resolve()
    for directory in (start, *start.parents):
        if (directory / OUT_DIR / 'graph.json').is_file():
            return directory / OUT_DIR
        if directory.name == OUT_DIR and (directory / 'graph.json').is_file():
            return directory
    return start / OUT_DIR


@dataclass
class Conformance:
    """What the code says about each metric, key, relationship and column of the semantic layers
    a project's platforms serve (``conform.json``, ``format_version`` 1).

    A metric ``conforms`` when what it computes, composed through the graph from its table's
    relation, is shown to be what the approved definitions and the other implementations of the
    same concept say; ``differs`` when it is not, an error when the match was through the
    columns it reads and a warning when through its name alone; ``unbound`` when there is
    nothing to compare it with; ``unparsed`` when its expression could not be read, which is
    never ``conforms``. "Shown to be the same" carries the error bound of the identity test."""

    documents: list[dict[str, Any]] = field(default_factory=list)
    """Each document read: its platform, name, where it came from and its counts."""
    findings: list[dict[str, Any]] = field(default_factory=list)
    """A finding for each metric, and for each key, relationship and column that is not as the
    code says: its ``kind``, ``name``, ``verdict``, ``severity`` (``error``, ``warning`` or
    ``info``) and ``detail``; for a metric also the expression as the layer wrote it, what the
    code computes (when it differs), what it was compared with and how the match was made, the
    missing filters and the witness."""
    summary: dict[str, int] = field(default_factory=dict)
    """The number of metrics, and of each verdict."""
    inputs: list[str] = field(default_factory=list)
    """The files the layers were read from, relative to the project when inside it."""
    problems: list[str] = field(default_factory=list)
    """What could not be read, and why."""

    @property
    def failing(self) -> list[dict[str, Any]]:
        """The findings that are errors."""
        return [f for f in self.findings if f['severity'] == 'error']

    def to_dict(self) -> dict[str, Any]:
        return {
            'documents': self.documents,
            'summary': self.summary,
            'findings': self.findings,
            'problems': self.problems,
            'inputs': self.inputs,
        }

    def text(self, style: Style | None = None) -> str:
        """The report as text."""
        return str(self)

    def __str__(self) -> str:
        lines: list[str] = []
        for layer in self.documents:
            lines.append(f'{layer["name"]} ({layer["description"]})')
            for item in (f for f in self.findings if f['document'] == layer['key']):
                lines += _conform_lines(item)
            counts = layer['counts']
            lines.append(
                f'  {counts["conforms"]} of {counts["metrics"]} metrics conform; {counts["differs"]} differ, '
                f'{counts["unbound"]} unbound, {counts["unparsed"]} unparsed.'
            )
        lines += [f'could not read {p}' for p in self.problems]
        if not self.documents and not self.problems:
            lines.append('Nothing to check: no semantic view, metric view or Ossie model was given.')
        return '\n'.join(lines)


def _conform_lines(item: dict[str, Any]) -> list[str]:
    kind, name, verdict = item['kind'], item['name'], item['verdict']
    if kind == 'pair':
        one, two = item['layers']
        lines = [
            f'  pair {name}  differs [{item["severity"]}]: {one["name"]} in {one["document"]}',
            f'      and {two["name"]} in {two["document"]}',
        ]
        for missing in item.get('missing_filters', []):
            lines.append(f'      missing filter: {missing["filter"]} ({missing["against"]}: {missing["by"]})')
        if item.get('witness'):
            lines.append(f'      witness: {item["witness"]}')
        return lines
    if kind != 'metric':
        return [f'  {kind} {name}  {verdict}: {item["detail"]}']
    head = f'  metric {name}  {verdict}'
    if verdict == 'differs':
        against = item.get('against') or []
        names = ', '.join(f'{a["name"]} ({a["source"]}, by {a["grade"]})' for a in against)
        head += f' from {names} [{item["severity"]}]'
    elif verdict == 'conforms':
        head += f' (error at most {item.get("error_bound", 0.0):.1e})'
    elif item['detail']:
        head += f': {item["detail"]}'
    lines = [head]
    if item.get('expression'):
        lines.append(f'      view:  {item["expression"]}')
    if item.get('code'):
        lines.append(f'      code:  {item["code"]}')
    for missing in item.get('missing_filters', []):
        lines.append(f'      missing filter: {missing["filter"]} ({missing["against"]}: {missing["by"]})')
    if item.get('witness'):
        lines.append(f'      witness: {item["witness"]}')
    return lines


def _terms(graph: Graph, checker: Any, formulas: Any) -> list[dict[str, Any]]:
    """Every term and Ossie metric of the graph, as what a metric of a layer might be compared
    with; the native core binds them to the metrics (``src/conform/``). Each filter a term
    requires comes with the keys of its conditions, which the core finds among those that hold on
    a metric's rows, and the definitions of its parts, which a layer's own filter may be."""
    found = []
    for node in graph.nodes.values():
        if node.kind != 'term':
            continue
        expression, tokens = node.attrs.get('ossie_expression'), node.attrs.get('ossie_columns')
        formula = None
        if (
            isinstance(expression, str)
            and isinstance(tokens, dict)
            and all(i in graph.nodes for i in tokens.values())
        ):
            try:
                formula = formulas.foreign(
                    expression,
                    {t: graph.nodes[i] for t, i in tokens.items()},
                    dialect=node.attrs.get('formula_dialect'),
                    rows=graph.nodes.get(node.attrs.get('ossie_dataset', '')),
                )
            except ValueError:
                formula = None
        owner = node.attrs.get('owner')
        filters = [
            {
                'text': str(text),
                'keys': checker.filter_keys(node, str(text)),
                'definitions': formulas.condition_parts(str(text)),
            }
            for text in node.attrs.get('filters') or []
        ]
        found.append(
            {
                'name': node.name,
                'names': [node.name, *node.attrs.get('synonyms', [])],
                'source': 'ossie metric' if formula is not None else 'term',
                'owner': owner.get('name') if isinstance(owner, dict) else owner,
                'approved': node.attrs.get('status') == 'approved',
                'path': str(node.path or ''),
                'defined': [
                    e.target for e in graph.out_edges(node.id, 'defines') if e.attrs.get('role') != 'input'
                ],
                'reads': list(tokens.values()) if isinstance(tokens, dict) else [],
                'formula': formula,
                'filters': filters,
            }
        )
    return found


def conform_layers(graph: Graph, ontology: Any, layers: list[tuple[str, dict[str, Any]]]) -> Conformance:
    """Check platform semantic layers against the code. Python parses and resolves (sqlglot, the
    graph, the formulas of the identity test, which filters hold on a column's rows as
    ``check-sql`` says); the native core binds each metric to what might define it, then
    classifies, grades and judges, from plain data."""
    from konstruct import _core
    from konstruct.analysis.checksql import Checker
    from konstruct.analysis.identity import Formulas
    from konstruct.semantics import ossie

    checker = Checker(graph)
    formulas = Formulas(graph)
    request: dict[str, Any] = {
        'claims': [],
        'terms': _terms(graph, checker, formulas),
        'keys': [],
        'joins': [],
        'columns': [],
        'code_joins': [
            {'from': r.columns[0], 'to': r.columns[1], 'cardinality': r.cardinality}
            for r in checker.relationships
            if r.columns
        ],
    }
    unique = set(checker.unique)
    entities = {c: e.name for e in ontology.entities for c in e.key_ids}
    documents: list[dict[str, Any]] = []
    made: dict[tuple[str, str], dict[str, Any]] = {}
    for where, layer in layers:
        key = f'{where}#{layer["name"]}'
        bound = ossie.bind_layer(graph, layer, key, where)
        binding = bound.binding
        request['columns'] += bound.columns
        documents.append(
            {
                'key': key,
                'name': layer['name'],
                'platform': layer['platform'],
                'path': where,
                'description': f'{layer["platform"]} semantic layer, read from {where}',
            }
        )
        view = formulas.condition_parts(layer.get('filter'))
        for item in layer['metrics']:
            resolution = bound.resolution[item['name']]
            claim: dict[str, Any] = {
                'document': key,
                'path': where,
                'name': item['name'],
                'synonyms': item['synonyms'],
                'resolution': resolution,
                'columns': [],
                'view': view,
            }
            # What the metric's own aggregates keep their rows under holds a required filter too.
            tree = bound.trees[item['name']]
            if tree is not None:
                for text in ossie.own_conditions(tree):
                    claim['view'] = [*claim['view'], *formulas.condition_parts(text)]
            request['claims'].append(claim)
            if not resolution['portable'] or resolution['derived'] or resolution['fan_out']:
                continue
            if resolution['unbound_tables'] or resolution['unreadable']:
                continue
            sql, tokens = binding.portable[item['name']]
            columns = {t: graph.nodes[c] for t, c in tokens.items()}
            dialect = ossie.layer_dialect(item, layer)
            try:
                claim['formula'] = formulas.foreign(
                    sql, columns, dialect=dialect, rows=binding.relations.get(item.get('table') or '')
                )
            except ValueError as error:
                resolution['formula_error'] = str(error)
                continue
            claim['columns'] = [c.id for c in columns.values()]
            made[key, item['name']] = {
                'sql': sql,
                'tokens': columns,
                'dialect': dialect,
                'layer': layer,
            }
        _conform_facts(graph, layer, key, bound, request, unique, entities)

    def held(ids: list[str]) -> list[tuple[str, str]]:
        # The conditions that hold on the rows of every one of the columns.
        each = [{c.key: c.text for c in checker.held_filters(graph.nodes[i])} for i in ids]
        common = set.intersection(*(set(h) for h in each)) if each else set()
        return [(k, each[0][k]) for k in sorted(common)]

    answer = json.loads(_core.conform_judge(json.dumps(request), formulas.core, held))
    for item in answer['findings']:
        meta = made.get((item['document'], item['name'])) if item['kind'] == 'metric' else None
        if meta is not None:
            item['expression'] = next(
                m['expr'] for m in meta['layer']['metrics'] if m['name'] == item['name']
            )
            if item['verdict'] == 'differs':
                item['code'] = formulas.shown(
                    meta['sql'], meta['tokens'], meta['dialect'], meta['layer'].get('filter')
                )
        # The indexes are the run's own: the document carries the verdict and witness.
        compared = item.pop('compare', None)
        if compared:
            verdict = formulas.compare(*compared)
            item['verdict_detail'] = verdict.to_dict()
            item['witness'] = str(verdict.witness) if verdict.witness is not None else None
    zero = dict.fromkeys(('metrics', 'conforms', 'differs', 'unbound', 'unparsed'), 0)
    for d in documents:
        d['counts'] = answer['documents'].get(d['key'], zero)
    return Conformance(documents, answer['findings'], answer['summary'])


def _conform_facts(
    graph: Graph,
    layer: dict[str, Any],
    key: str,
    bound: Any,
    request: dict[str, Any],
    unique: set[str],
    entities: dict[str, str],
) -> None:
    """The keys and relationships a layer declares, as the facts the core judges them by: which
    column each is, whether it is unique and whose key it is, and which relationships the code
    has between the columns."""
    binding = bound.binding
    for table in layer['tables']:
        name = table['name']
        if name in binding.unbound:
            continue
        for item in table['fields']:
            owner = bound.owners.get((name, item['name']), name)
            nodes = binding.fields.get((owner, item['name']), [])
            if item['kind'] == 'fact' and len(nodes) == 1 and not binding.missing.get((owner, item['name'])):
                column = nodes[0]
                request['keys'].append(
                    {
                        'document': key,
                        'name': f'{name}.{item["name"]}',
                        'declared': 'fact',
                        'unique': column.id in unique,
                        'entity': entities.get(column.id),
                        'evidence': f'{graph.label(column)} is unique and the key of entity {entities.get(column.id)}',
                    }
                )
        for columns in [table['primary_key'], *table['unique']]:
            if len(columns) != 1:
                continue
            found = binding.fields.get((name, columns[0])) or []
            if len(found) != 1 and name in binding.relations:
                physical = graph.column(binding.relations[name].id, columns[0])
                found = [physical] if physical is not None else []
            if len(found) == 1:
                request['keys'].append(
                    {
                        'document': key,
                        'name': f'{name}.{columns[0]}',
                        'declared': 'primary key' if columns is table['primary_key'] else 'unique key',
                        'unique': found[0].id in unique,
                        'evidence': graph.label(found[0]),
                    }
                )

    def end(table: str, columns: list[str], *, primary: bool = False) -> Any:
        if not columns and primary:
            owner = next((t for t in layer['tables'] if t['name'] == table), None)
            columns = list(owner['primary_key']) if owner else []
        if len(columns) != 1:
            return None
        found = binding.fields.get((table, columns[0])) or []
        if len(found) == 1:
            return found[0]
        relation = binding.relations.get(table)
        return graph.column(relation.id, columns[0]) if relation is not None else None

    for rel in layer['relationships']:
        many, one = end(rel['from'], rel['from_columns']), end(rel['to'], rel['to_columns'], primary=True)
        if many is not None and one is not None:
            request['joins'].append(
                {
                    'document': key,
                    'name': rel['name'],
                    'from': many.id,
                    'to': one.id,
                    'declared': rel.get('cardinality'),
                    'evidence': f'{graph.label(many)} to {graph.label(one)}',
                }
            )


class Project:
    """A repository Konstruct builds a graph for, and every question that can be asked of it.

    Creating a ``Project`` reads nothing. ``build()`` writes the graph; the question methods read it,
    rereading ``graph.json`` whenever a build changes it, and raise :class:`~konstruct.QueryError`
    when there is no graph or a name matches nothing (or several things). Names are accepted as
    the CLI accepts them: ``orders``, ``main.orders``, ``orders.amount``, a dbt source as
    ``source_name.table``, a task as ``dag_id.task_id``, or a node id.

    Every result is a dataclass: ``str(result)`` is the CLI's text and ``result.to_dict()`` the
    JSON that ``--json`` and the MCP server return, which add its ``format_version``. A
    ``graph.json`` written by a newer Konstruct raises :class:`~konstruct.FormatError` rather than
    being misread.

    Args:
        path: The project root, or any directory inside one that has already been built.
        out_dir: Where the graph is written and read. By default, the ``konstruct-out`` directory
            found at or above ``path``, or ``<path>/konstruct-out``.

    Example::

        project = Project('analytics')
        if not project.has_graph() or project.changed_inputs():
            project.build(update=True)
        print(project.explain('orders.amount').composed)
    """

    def __init__(
        self, path: str | Path = '.', *, out_dir: str | Path | None = None, plugins: bool = True
    ) -> None:
        self.path = Path(path).resolve()
        self.use_plugins = plugins
        """Whether the plugins ``konstruct.toml`` enables run; ``False`` is ``--no-plugins``."""
        self._plugins: Plugins | None = None
        if out_dir is not None:
            self.out_dir = Path(out_dir).resolve()
        else:
            found = find_out_dir(self.path)
            self.out_dir = found if (found / 'graph.json').is_file() else self.path / OUT_DIR
        self._graph: Graph | None = None
        self._stamp: tuple[int, ...] | None = None
        self._derived: tuple[tuple[int, int, bytes], Ontology] | None = None
        # What changed_inputs concluded of files beside the inputs, kept between checks.
        self._judged: Judged = {}

    def __repr__(self) -> str:
        return f'Project({str(self.path)!r})'

    @property
    def root(self) -> Path:
        """The directory the graph was built from (``path`` until a graph exists)."""
        graph_root = self.graph.meta.get('root') if self.has_graph() else None
        return Path(graph_root) if graph_root else self.path

    @property
    def graph_path(self) -> Path:
        """The path of ``graph.json`` in the output directory."""
        return self.out_dir / 'graph.json'

    def has_graph(self) -> bool:
        """Whether a graph has been built (``graph.json`` exists)."""
        return self.graph_path.is_file()

    def trust(self, *, revoke: bool = False) -> Trust:
        """Trust the project's own connections and paths, as they are now, and let the build run dbt.

        A repository's ``konstruct.toml`` and ``profiles.yml`` can name warehouses, read
        environment variables into them and point outside the project, and dbt runs the
        repository's macros and models. The build uses those settings, and runs dbt, only once
        the project is trusted, and any change to the settings withdraws the trust until they
        are trusted again. The record does not cover the dbt project's code. It is kept outside
        the repository, in the user's configuration directory.

        Args:
            revoke: Remove the record instead.

        Returns:
            Whether the project is now trusted, the files the trust covers, the environment
            variables their connections read and the dbt projects it lets the build run dbt in.

        Example::

            print(project.trust())  # after reviewing konstruct.toml and profiles.yml
        """
        from konstruct.engine import trust

        return trust.revoke(self.path) if revoke else trust.trust(self.path)

    def config(self) -> Config:
        """The project's configuration: ``konstruct.toml`` (or ``[tool.konstruct]`` in
        ``pyproject.toml``) over the defaults, with nothing discovered yet.

        Raises:
            konstruct.engine.config.ConfigError: The configuration file is invalid.
        """
        from konstruct.engine.config import load_config

        config = load_config(self.path, self.out_dir)
        config.override(plugins=self.use_plugins)
        return config

    def plugins(self) -> Plugins:
        """The plugin registry for this project: Konstruct's own inputs, export formats, gate checks
        and ontology packs, and every installed plugin with whether it runs here and why.

        Example::

            for plugin in project.plugins().installed():
                print(plugin.distribution, plugin.group, plugin.name, plugin.enabled, plugin.reason)
        """
        from konstruct.plugins.registry import Plugins

        if self._plugins is None:
            self._plugins = Plugins.for_config(self.config())
        return self._plugins

    def build(
        self,
        *,
        update: bool = False,
        run_dbt: bool | None = None,
        warehouses: bool = True,
        dialect: str | None = None,
        config: Config | None = None,
        packages: bool | None = None,
        vars: Mapping[str, Any] | None = None,
    ) -> BuildResult:
        """Build the graph and write ``graph.json``, ``REPORT.md`` and ``graph.html``.

        Discovers dbt projects, warehouses, Airflow and Dagster files, SQL files and definitions
        (or reads what the configuration pins), analyses the SQL and writes the outputs. Problems
        with the inputs do not fail the build; they are recorded in ``result.graph.warnings``.

        Args:
            update: Reuse the cached analysis of anything unchanged since the last build.
            run_dbt: Run ``dbt docs generate`` when a project's artefacts are missing or stale.
                ``None`` follows the configuration (on by default).
            warehouses: Read warehouse metadata. ``False`` builds from files alone.
            dialect: The SQL dialect, overriding the one taken from the dbt manifest, the warehouse
                or the dbt profile.
            config: A configuration to build with instead of reading ``konstruct.toml``.
            packages: Fetch the dbt packages a project without a manifest or ``dbt_packages/``
                names, so its models render with their macros. ``None`` follows the configuration
                (``[dbt] fetch_packages``, off by default).
            vars: dbt vars, as ``dbt build --vars`` takes them: what ``var()`` gives in the models
                Konstruct renders itself, and whether a model's ``enabled`` setting enables it,
                over ``[dbt] vars`` and the vars in dbt_project.yml. They are passed to dbt when
                Konstruct runs it.

        Returns:
            The graph, the files written, the time taken, cache use and counts of what was read.

        Example::

            result = project.build(update=True, warehouses=False)
            print(result.inputs, result.graph.warnings)
        """
        from konstruct.engine.build import build

        config = config or self.config()
        config.override(
            run_dbt=run_dbt,
            warehouses=warehouses,
            dialect=dialect,
            plugins=self.use_plugins,
            packages=packages,
            vars=vars,
        )
        result = build(config, update=update)
        self.out_dir = config.out_dir
        self._graph = result.graph
        self._stamp = self._file_stamp()
        return result

    def _file_stamp(self) -> tuple[int, ...] | None:
        try:
            stat = self.graph_path.stat()
        except OSError:
            return None
        # The change time too: a rewrite that keeps the size and resets the modification time
        # still moves it, as nothing but the system can set it.
        return (stat.st_mtime_ns, stat.st_size, stat.st_ctime_ns, stat.st_ino)

    @property
    def graph(self) -> Graph:
        """The built graph, reread whenever ``graph.json`` changes on disk.

        Raises:
            konstruct.QueryError: No graph has been built.
        """
        stamp = self._file_stamp()
        if stamp is None:
            if self._graph is not None:
                return self._graph
            raise query.QueryError(f'no graph at {self.graph_path}; run `konstruct build` first')
        if self._graph is None or stamp != self._stamp:
            self._graph = Graph.read(self.graph_path)
            self._stamp = stamp
        return self._graph

    def changed_inputs(self) -> list[str]:
        """Input files that changed after the graph was built.

        Returns:
            Paths relative to the project root; empty when the graph is up to date or not built.
        """
        from konstruct.engine.watch import changed_inputs

        return changed_inputs(self.graph_path, self.graph, self._judged) if self.has_graph() else []

    def impact(self, ref: str, max_depth: int | None = None) -> query.Walk:
        """Everything downstream of a table, model or column: what a change to it affects.

        For a column: the columns derived from it, the relations that join, filter or group on it,
        and the tests, exposures, orchestration tasks and business terms on anything reached. A
        join key reaching a relation does not mark every column of that relation as affected.

        Args:
            ref: A table, model or column, such as ``orders`` or ``stg_payments.amount``.
            max_depth: Stop after this many steps.

        Returns:
            The walk, grouped into columns, relations, tests, exposures, tasks and terms.

        Raises:
            konstruct.QueryError: ``ref`` matches nothing or several things.

        Example::

            walk = project.impact('stg_payments.amount')
            walk.summary()  # '8 columns, 4 relations, 5 tests, 1 exposure, 2 tasks and ...'
            [column.label for column in walk.columns if column.transform == 'direct']
        """
        return query.impact(self.graph, ref, max_depth)

    def trace(self, ref: str, max_depth: int | None = None) -> query.Walk:
        """Everything upstream of a table, model or column: where its data comes from.

        Each column step is marked ``direct`` (passed through or renamed) or ``transformed``. For
        a column, ``filtered_by`` lists the columns that join or filter its relation, and the tasks
        that build each relation on the way are included.

        Args:
            ref: A table, model or column.
            max_depth: Stop after this many steps.

        Returns:
            The walk upstream.

        Raises:
            konstruct.QueryError: ``ref`` matches nothing or several things.

        Example::

            for column in project.trace('customer_ltv.lifetime_value').columns:
                print(column.depth, column.label, column.transform, column.verified)
        """
        return query.trace(self.graph, ref, max_depth)

    def path_between(self, start: str, end: str) -> query.PathResult:
        """The shortest connection between two nodes, along data flow where there is one.

        Args:
            start: Where the path starts.
            end: Where it ends.

        Returns:
            The steps from ``start`` to ``end``; ``result.found`` is False when they are not
            connected.

        Raises:
            konstruct.QueryError: Either name matches nothing or several things.

        Example::

            path = project.path_between('raw_payments', 'customer_dashboard')
            [step.label for step in path.steps]
        """
        return query.path(self.graph, start, end)

    def search(
        self,
        text: str,
        limit: int = 20,
        kinds: list[str] | None = None,
        mode: query.SearchMode = 'keyword',
    ) -> query.SearchResult:
        """Find nodes whose names, synonyms or descriptions match the words in ``text``, or, with
        ``mode='semantic'``, that match them by meaning.

        Words matching a name count for more than words in a description, rarer words for more
        than common ones, and business terms rank above columns with the same words. Search by
        meaning also finds a node through the abbreviations and synonyms of data work, its
        formula and its lineage (see :func:`konstruct.analysis.semantic.search`), with exact
        names still first; its index is made on first use and saved as ``vectors.bin`` in the
        output directory.

        Args:
            text: The words to look for.
            limit: The most results to return.
            kinds: Only these node kinds, such as ``['column']`` or ``['model', 'table']``.
            mode: ``keyword`` (the default) or ``semantic``.

        Returns:
            Matching nodes, best first, each with a ``score``, and in a search by meaning what
            the match rests on (``matched``).

        Example::

            project.search('lifetime value', kinds=['column']).results[0].label
            project.search('revenue', mode='semantic').results[0].matched
        """
        return query.search(self.graph, text, limit, kinds, mode, self.out_dir)

    def describe(self, ref: str) -> query.Description:
        """One node in detail.

        For a relation: its columns with types and descriptions, tests, the joins, filters and
        grouping that shape its rows, and its immediate neighbours. For a column: its expression
        and the business terms that define it. For a task: what it runs and the tasks around it.
        For a business term: its definition, owner, status and columns.

        Args:
            ref: Any node: a relation, column, task, DAG, test, exposure or term.

        Raises:
            konstruct.QueryError: ``ref`` matches nothing or several things.

        Example::

            orders = project.describe('orders')
            [(c.name, c.data_type) for c in orders.columns]
            orders.conditions  # ['GROUP BY: stg_payments.order_id', 'LEFT JOIN ON: ...']
        """
        return query.describe(self.graph, ref)

    def conflicts(self, limit: int | None = None, *, write: bool = False) -> Conflicts:
        """Columns that appear to be one business idea computed in different ways.

        Computed columns are grouped by what their names mean once qualifiers and synonyms are
        folded together, by business-term synonyms and by shared terms, then compared on their
        formulas in terms of sources, their source columns, and the filters and joins on their
        routes back to source. Pairs that agree, or where one is derived from the other, are left
        out.

        Args:
            limit: The most conflicts to return.
            write: Also write ``CONFLICTS.md`` and ``conflicts.json`` beside the graph, and show the
                conflicts in ``graph.html``.

        Returns:
            The conflicts, ranked by what depends on each side downstream; each one's ``rank``
            orders them by how likely it is two definitions of one number, and ``confident``
            marks those the text lists by default.

        Example::

            for conflict in project.conflicts().conflicts:
                print(conflict.a.label, conflict.b.label)
                for difference in conflict.differences:
                    print(' ', difference.kind, difference.detail, difference.path)
        """
        from konstruct.analysis.conflicts import find_conflicts

        result = find_conflicts(self.graph, limit)
        if write:
            from konstruct.outputs.html import graph_fingerprint, show_conflicts

            jsonio.write_text(self.out_dir / 'CONFLICTS.md', result.markdown())
            # The fingerprint says which graph these are true of, so graph.html shows them only
            # while the graph is unchanged.
            graph_data = self.graph.to_dict()
            fingerprint = graph_fingerprint(self.graph, graph_data)
            data = {**document(result), 'graph': fingerprint}
            jsonio.write_text(self.out_dir / 'conflicts.json', json.dumps(data, indent=1) + '\n')
            show_conflicts(self.graph, self.out_dir, graph_data, fingerprint)
        return result

    def findings(self, limit: int = 6) -> TopFindings:
        """What in the graph is most worth acting on first, as ``konstruct build`` ends with it.

        In this order: up to three conflicts the project's own terms declare, the most
        consequential first (two columns bound to one business term in definitions.yml or a
        vocabulary, or one bound to it and the other, bound to no term of its own, named like it or
        a synonym and a likely measure conflict with it, that compute it differently),
        each with a plain explanation of the difference and how the two differ on the data when
        :meth:`verify_conflicts` last ran them; then at most one finding of each other kind: an
        approved term the code no longer matches, a claim of the graph the data contradicted when
        :meth:`verify` last ran (or that the lineage is unchecked, where there is data to check it
        against), the project's own column (not a dbt package's) whose change reaches the most
        exposures, the column read most directly, and the models whose SQL could not be analysed,
        renders a macro Konstruct does not know, asks the warehouse for the columns of a relation
        or selects * from relations whose columns are unknown, with how many of their columns that
        leaves with no upstream column. Each says what was found and the command that shows more;
        then :attr:`~konstruct.analysis.findings.TopFindings.next` opens graph.html, when one is
        beside the graph. Only the graph and the files earlier runs wrote beside it are read, never
        the warehouse, and a finding that cannot be made (a file an earlier run wrote that cannot
        be read) is left out with a note in
        :attr:`~konstruct.analysis.findings.TopFindings.notes`, so this never raises over one.

        Args:
            limit: The most findings.

        Returns:
            The findings, most useful first.

        Example::

            for finding in project.findings().findings:
                print(finding.kind, finding.text, finding.command)
        """
        from konstruct.analysis.findings import top_findings

        return top_findings(self.graph, self.out_dir, self.root, limit=limit)

    def check_sql(self, sql: str) -> SqlCheck:
        """Check SQL against the project's definitions, keys and relationships, without running it.

        Each statement is read in the graph's dialect. Every output column that aggregates is a
        measure: its formula is composed down to source columns, with the filters on the way, and
        compared with the business term it is named for or the column of the project that already
        holds it. The checks find a measure that leaves out a filter its definition requires or
        computes it differently, a measure named for a term that reads only other terms' columns,
        a result in cents of a column the project reads in whole units, a column of a retired term,
        a sum, count or average over a join that repeats the rows it aggregates, a measure of a
        coarser grain repeated on the rows of a finer one, a join off the columns of a
        relationship, and a relation or column the project does not have. Each finding carries its
        fix, and ``corrected`` holds the SQL with every fix that changes nothing else applied.

        Args:
            sql: One or more statements.

        Returns:
            The findings, errors first. ``passed`` is True when every statement was analysed
            (``checked``) and nothing breaks an approved definition.

        Example::

            result = project.check_sql('select region, sum(amount) as revenue from orders group by 1')
            result.passed
            [(f.rule, f.fix) for f in result.findings]
            result.corrected
        """
        from konstruct.analysis.checksql import check_sql

        return check_sql(self.graph, sql)

    def check_history(
        self, *, days: int | None = None, limit: int = 5000, pseudonymise: bool = False
    ) -> HistoryCheck:
        """Run :meth:`check_sql` over the query history of the project's Snowflake, BigQuery and
        Databricks warehouses, and gather the queries that compute a measure differently from its
        definition (shadow metrics), with how many queries, runs and people each has.

        Reads history metadata only, over the project's own connections, so the project must be
        trusted (``konstruct trust``).

        Args:
            days: How far back to read, by default ``[usage] days`` in ``konstruct.toml``.
            limit: The most distinct query texts to read and check, those run most often first.
            pseudonymise: Count people without naming them, and leave the literals out of the
                example queries.

        Returns:
            The shadow metrics, approved terms first, and how often each term is read through its
            own columns.

        Raises:
            konstruct.QueryError: ``days`` or ``limit`` is below 1, no such warehouse is configured,
                the project is not trusted, or the warehouse refuses the history.

        Example::

            history = project.check_history(days=30, pseudonymise=True)
            [(s.term, s.detail, s.queries, s.users) for s in history.shadow]
        """
        from konstruct.analysis.checksql import check_history
        from konstruct.engine.config import ConfigError
        from konstruct.inputs.usage import HistoryError, MissingDriver, NoHistory, project_history

        if limit < 1:
            raise query.QueryError('the limit must be at least 1 query')
        if days is not None and days < 1:
            raise query.QueryError('the history must cover at least 1 day')
        try:
            history = project_history(self.config(), days=days, max_queries=limit)
        except NoHistory as error:
            raise query.QueryError(str(error)) from error
        except (ConfigError, MissingDriver, HistoryError) as error:
            # An untrusted project, a missing extra, or a connection or query the warehouse refused.
            raise query.QueryError(f'cannot read query history: {error}') from error
        return check_history(self.graph, history, pseudonymise=pseudonymise, limit=limit)

    def _relative(self, path: str) -> str:
        try:
            return str(Path(path).resolve().relative_to(self.path))
        except ValueError:
            return path

    def conform(
        self,
        paths: Sequence[str | Path] = (),
        *,
        warehouse: bool = False,
        views: Sequence[str] = (),
        write: bool = False,
    ) -> Conformance:
        """Check the semantic layers deployed on data platforms against what the code computes.

        Reads Snowflake semantic views (``CREATE SEMANTIC VIEW`` files and the YAML of
        ``SYSTEM$READ_YAML_FROM_SEMANTIC_VIEW``), Databricks metric views (the YAML, or the
        ``CREATE VIEW ... WITH METRICS`` file) and Apache Ossie models. Each metric is composed
        through the graph from its table's relation and compared with the approved definitions
        and the other implementations of the same concept; keys, relationships and columns are
        checked against the code's tests and joins. No model SQL runs, and no expression is
        executed.

        With ``warehouse``, the layers the project's Snowflake and Databricks connections serve
        are read too, by metadata statements only, so the project must be trusted
        (``konstruct trust``).

        Args:
            paths: Files, or folders searched for ``.sql``, ``.yaml`` and ``.yml`` files.
            warehouse: Also read the layers the warehouses serve.
            views: Which views to read from the warehouse (every Snowflake semantic view by
                default; Databricks metric views are read only when named).
            write: Also write ``conform.json`` beside the graph, which ``konstruct gate`` reads
                to hold the files read to the code (see the ``platform-definition-differs`` rule).

        Returns:
            A verdict for every metric (``conforms``, ``differs``, ``unbound``, ``unparsed``),
            key, relationship and column.

        Raises:
            konstruct.QueryError: A path does not exist, the project is not trusted, or the
                warehouse refuses.

        Example::

            result = project.conform(['semantic_views/'])
            for finding in result.failing:
                print(finding['name'], finding['detail'])
        """
        from konstruct.engine.config import ConfigError
        from konstruct.inputs.warehouse import MissingDriver, read_layers, read_semantic_layers

        texts: list[tuple[str, str]] = []
        for item in paths:
            path = Path(item)
            if not path.exists():
                raise query.QueryError(f'{item} does not exist')
            files = sorted(f for f in path.rglob('*') if f.is_file()) if path.is_dir() else [path]
            texts += [
                (self._relative(str(f)), f.read_text(encoding='utf-8-sig', errors='replace'))
                for f in files
                if f.suffix.lower() in ('.sql', '.yaml', '.yml')
            ]
        if warehouse:
            from konstruct.engine.config import discover_warehouses
            from konstruct.inputs.dbt import find_projects

            try:
                config = self.config()
                found = [
                    w
                    for w in discover_warehouses(config, find_projects(config.root))
                    if w.type in ('snowflake', 'databricks')
                ]
                if not found:
                    raise query.QueryError('no Snowflake or Databricks warehouse is configured')
                for served in found:
                    for _, name, body in read_semantic_layers(served.connector(config.root), list(views)):
                        texts.append((f'{served.type}:{name}.yaml', body))
            except (ConfigError, MissingDriver, ValueError) as error:
                raise query.QueryError(f'cannot read the warehouse: {error}') from error
        documents: list[tuple[str, dict[str, Any]]] = []
        problems: list[str] = []
        for where, text in texts:
            layers, more = read_layers(text, where)
            documents += layers
            problems += more
        result = conform_layers(self.graph, self.ontology(), documents)
        result.problems += problems
        result.inputs = [
            self._relative(path) for path, _ in texts if not path.startswith(('snowflake:', 'databricks:'))
        ]
        if write:
            jsonio.write_text(self.out_dir / 'conform.json', json.dumps(document(result), indent=1) + '\n')
        return result

    def ontology(self) -> Ontology:
        """The ontology of the data stack, derived from the graph.

        Entities come from identifier-like columns with uniqueness tests, single-column primary
        keys and identifier fields, terms of kind ``entity`` and the grains of measures;
        measures are business terms with a formula, each bound column with its formula composed
        down to source and how many edges on the way are verified; relationships come from dbt
        ``relationships`` tests and from joins that match a column to an entity's key. The rules
        list what breaks the ontology now. ``konstruct build`` writes the same to ``ontology.yml``.
        It is derived once and kept, for :meth:`entity`, :meth:`metric` and :meth:`relate` too,
        until the graph is reread, gains a node or an edge, or its ``meta`` changes; after editing
        a node or an edge in place, call ``graph.changed()``. Each call returns a copy of its own.

        Returns:
            The entities, measures, relationships and rules.

        Example::

            ontology = project.ontology()
            [(e.name, e.key, e.relations) for e in ontology.entities]
            ontology.measure('customer lifetime value').columns[0].formula
            ontology.violations  # [] when every rule holds
        """
        import copy

        return copy.deepcopy(self._world())

    def entity(self, name: str) -> EntityDetail:
        """One business entity: how it is identified, what describes it, how it relates to the
        others and what is measured about it.

        Args:
            name: The entity's name or its term's (``customer``, ``Customer``, ``customers``);
                case, spaces and underscores are not told apart, and a plural finds the singular.

        Returns:
            The entity with its key, the relations holding it, its confidence and evidence; its
            properties (the columns that describe it, with their descriptions, types and terms);
            the relationships it takes part in; and the metrics whose grain it is.

        Raises:
            konstruct.QueryError: No entity has that name.

        Example::

            customer = project.entity('customer')
            customer.entity.confidence  # 'verified' once konstruct verify confirmed its key
            [p.name for p in customer.properties]
        """
        from konstruct.semantics.world import entity

        return entity(self.graph, name, self._world())

    def _world(self) -> Ontology:
        """The ontology of the current graph, derived once and kept while the graph and its
        ``meta`` are unchanged, so the MCP server and a script asking many questions derive it
        once; callers get copies, never the kept one. A graph reread from ``graph.json``, a node or
        edge added, or a change to ``meta`` (verify's checks) derives it again. A node or edge
        edited in place is seen once ``graph.changed()`` is called, as every query's index needs."""
        import hashlib

        from konstruct.semantics.ontology import derive

        graph = self.graph
        meta = hashlib.blake2b(jsonio.dumps(graph.meta).encode('utf-8'), digest_size=16).digest()
        key = (id(graph), graph._versions['graph'], meta)
        if self._derived is None or self._derived[0] != key:
            self._derived = (key, derive(graph))
        return self._derived[1]

    def metric(self, name: str | None = None, limit: int | None = None) -> Metrics:
        """The business metrics, or those a name finds, each with its definition, formula, grain,
        filters, owner, status and confidence.

        Metrics are the ontology's measures, those dbt's semantic layer, Looker and Power BI
        define, and proposals Konstruct reads from the code where nothing defines one: aggregate
        columns with a grain, numeric columns named as measures and the count of each entity. A
        proposal is ``inferred``, has no status and is never approved.

        Args:
            name: A metric's name, or a column that holds it (``orders.amount``); all of them when
                left out.
            limit: At most this many metrics; ``total`` still counts every one found.

        Returns:
            The metrics found: defined ones first, then proposals.

        Raises:
            konstruct.QueryError: ``name`` finds no metric.

        Example::

            [m.name for m in project.metric().metrics if m.proposed]
            project.metric('lifetime value').metrics[0].formula
        """
        from konstruct.semantics.world import metrics

        return metrics(self.graph, name, self._world(), limit)

    def benchmark(self, name: str | None = None, *, atlas: str | Path | bytes | None = None) -> Benchmark:
        """The project's metrics against how the public dbt projects in Konstruct's definition atlas
        define the same metric: for each metric the atlas holds a concept for, the variants the
        world uses and how many projects use each, which variant yours is, how it differs from the
        most common one (a filter added or missing, another denominator, distinct or non-distinct
        counting, NULL handling, grain) and the nearest public projects, with links.

        Args:
            name: A metric's name, or a column that holds it; every metric when left out.
            atlas: Another atlas file, in place of the one shipped in the package.

        Returns:
            The metrics matched, and the names of those the atlas has no concept for.

        Raises:
            konstruct.QueryError: ``name`` finds no metric.
            konstruct.analysis.atlas.AtlasError: The atlas cannot be read.

        Example::

            churn = project.benchmark('churn').metrics[0]
            [d.detail for d in churn.differences]
        """
        from konstruct.analysis.atlas import benchmark

        return benchmark(self, name, atlas=atlas)

    def handshake_start(
        self,
        entity: str,
        key: str,
        output: str | Path = 'offer.kh',
        *,
        sum: str | None = None,
        table: str | None = None,
        column: str | None = None,
        file: str | Path | None = None,
        warehouse: str | None = None,
        state: str | Path = 'konstruct-handshake.state',
        normaliser: str | None = None,
        pad: int = 1000,
        min_overlap: int = 10,
        valid_for: int = 7 * 24 * 3600,
    ) -> HandshakeOffer:
        """Make an offer for a private data handshake: this side's identifiers, blinded by a secret
        only it holds, in a file to send to the other side.

        The entity's key column comes from the ontology unless ``table`` and ``column`` (or
        ``file``) name the data. The secret is kept in ``state`` (created new, mode 0600) until
        :meth:`handshake_finish`. See ``docs/guide/handshake.md`` for what each file reveals.

        Args:
            entity: What the identifiers identify (``customer``).
            key: The entity's column that identifies one instance (``email``).
            output: The offer file to write.
            sum: A metric to ask the other side to total over the overlap.
            table: A relation to read instead of the ontology's.
            column: Its identifier column.
            file: A ``.csv``, ``.tsv`` or ``.parquet`` file to read instead.
            warehouse: A DuckDB file or ``postgresql://`` URL (default: the project's).
            state: Where the secret is kept.
            normaliser: How identifiers are written (``email``, ``email+plus+dots``, ``phone:44``,
                ``text`` or ``exact``); inferred from the key's name when left out.
            pad: Round the list up to a multiple of this.
            min_overlap: The smallest overlap shown.
            valid_for: Seconds the offer can be answered for.

        Raises:
            konstruct.analysis.handshake.HandshakeError: The data cannot be read or the core
                refused the request.
        """
        from konstruct.analysis import handshake

        source = handshake.Source(table, column, None, str(file) if file else None, warehouse)
        return handshake.start(
            source,
            entity=entity,
            key=key,
            output=output,
            state=state,
            sum=sum,
            normaliser=normaliser,
            pad=pad,
            min_overlap=min_overlap,
            valid_for=valid_for,
            project=self,
        )

    def handshake_answer(
        self,
        offer: str | Path,
        output: str | Path = 'answer.kh',
        *,
        key: str | None = None,
        table: str | None = None,
        column: str | None = None,
        sum_column: str | None = None,
        file: str | Path | None = None,
        warehouse: str | None = None,
        state: str | Path = 'konstruct-handshake.state',
        no_sum: bool = False,
        scale: int = 2,
        normaliser: str | None = None,
        pad: int | None = None,
        min_overlap: int = 10,
    ) -> HandshakeAnswer:
        """Answer an offer of a private data handshake.

        With a sum asked for, the values come from the ontology's metric of the offer's name, or
        from ``sum_column``, and are encrypted so that only this side can read their total.

        Raises:
            konstruct.analysis.handshake.HandshakeError: The offer is expired, too small, hostile
                or disagrees with the settings, or the data cannot be read.
        """
        from konstruct.analysis import handshake

        source = handshake.Source(table, column, sum_column, str(file) if file else None, warehouse)
        return handshake.answer(
            offer,
            source,
            output=output,
            key=key,
            state=state,
            no_sum=no_sum,
            scale=scale,
            normaliser=normaliser,
            pad=pad,
            min_overlap=min_overlap,
            project=self,
        )

    def handshake_finish(
        self,
        file: str | Path,
        *,
        state: str | Path = 'konstruct-handshake.state',
        receipt: str | Path | None = None,
    ) -> HandshakeResult:
        """Finish a private data handshake with an answer (the side that made the offer) or a
        receipt (the side that answered), and delete the secret.

        Raises:
            konstruct.analysis.handshake.HandshakeError: The file is hostile, expired or for another
                handshake, or the state file is missing.
        """
        from konstruct.analysis import handshake

        return handshake.finish(file, state=state, receipt=receipt)

    def pledge_check(self, schedule: Schedule) -> ScheduleCheck:
        """Read a collateral schedule as a pledge check would: its assets, each key refused with the
        reason (a VIN of the wrong length or with I, O or Q, an invoice date that is not year first),
        the VINs whose check digit is wrong, and the keys named on more than one row. Nothing is
        written or sent.

        Raises:
            konstruct.analysis.pledge.PledgeError: The file or a column cannot be read.

        Example::

            from konstruct.analysis.pledge import Schedule

            project.pledge_check(Schedule('book.csv', ['vin'], advanced='advanced', kind='vehicle'))
        """
        from konstruct.analysis import pledge

        return pledge.check(schedule)

    def pledge_offer(
        self,
        schedule: Schedule,
        output: str | Path = 'offer.kp',
        *,
        sign_key: str | Path,
        state: str | Path = 'konstruct-pledge.state',
        borrower: str | None = None,
        facility: str | None = None,
        sum: bool = True,
        reveal_matches: bool = False,
        pad: int = 100,
        min_overlap: int = 1,
        valid_for: int = 7 * 24 * 3600,
    ) -> PledgeOffer:
        """Offer a pledge check to another lender to the same borrower: every key of this lender's
        collateral schedule, blinded by a secret only it holds, in a file to send. The secret is
        kept in ``state`` (created new, mode 0600) until :meth:`pledge_finish`. See
        ``docs/guide/pledge.md`` for what each file reveals.

        Args:
            schedule: The schedule and the columns of its keys and amounts.
            output: The offer file to write.
            sign_key: The file of the ed25519 key the receipt will be signed with. The offer names
                its public key, and the other lender countersigns only a receipt it signed.
            state: Where the secret is kept.
            borrower: The borrower, as both lenders name it; written into the receipt.
            facility: This lender's facility; written into the receipt.
            sum: Ask the other lender for its amounts advanced, encrypted so only it reads the total.
            reveal_matches: Ask to learn which of this lender's own assets the other holds. It
                takes effect only if the other lender consents with the same option.
            pad: Round the number of keys up to a multiple of this.
            min_overlap: The smallest count shown; one is allowed.
            valid_for: Seconds the offer can be answered for.

        Raises:
            konstruct.analysis.pledge.PledgeError: The schedule cannot be read or the core refused
                the request.
        """
        from konstruct.analysis import pledge

        return pledge.offer(
            schedule,
            sign_key=sign_key,
            output=output,
            state=state,
            borrower=borrower,
            facility=facility,
            sum=sum,
            reveal_matches=reveal_matches,
            pad=pad,
            min_overlap=min_overlap,
            valid_for=valid_for,
        )

    def pledge_answer(
        self,
        offer: str | Path,
        schedule: Schedule,
        output: str | Path = 'answer.kp',
        *,
        state: str | Path = 'konstruct-pledge.state',
        facility: str | None = None,
        no_sum: bool = False,
        reveal_matches: bool = False,
        pad: int | None = None,
        min_overlap: int = 1,
    ) -> PledgeAnswer:
        """Answer a pledge offer with this lender's schedule. Its amounts advanced are sent
        encrypted so that only this lender reads their total over the shared assets;
        ``reveal_matches`` consents to the other lender learning which of its own assets this
        lender holds.

        Raises:
            konstruct.analysis.pledge.PledgeError: The offer is expired, hostile or disagrees with
                the request, or the schedule cannot be read.
        """
        from konstruct.analysis import pledge

        return pledge.answer(
            offer,
            schedule,
            output=output,
            state=state,
            facility=facility,
            no_sum=no_sum,
            reveal_matches=reveal_matches,
            pad=pad,
            min_overlap=min_overlap,
        )

    def pledge_finish(
        self,
        file: str | Path,
        *,
        state: str | Path = 'konstruct-pledge.state',
        receipt: str | Path | None = None,
        sign_key: str | Path | None = None,
    ) -> PledgeResult:
        """Finish a pledge check with an answer (the lender that offered) or a receipt (the lender
        that answered), and delete the secret. ``receipt`` and ``sign_key`` write the receipt signed
        with the ed25519 key in that file, or countersign the receipt received.

        Raises:
            konstruct.analysis.pledge.PledgeError: The file is hostile, altered, expired or for
                another check, or the state file is missing.
        """
        from konstruct.analysis import pledge

        return pledge.finish(file, state=state, receipt=receipt, sign_key=sign_key)

    def pledge_verify(
        self,
        receipt: str | Path,
        *,
        starter_key: str | None = None,
        answerer_key: str | None = None,
        schedule: Schedule | None = None,
        opening: str | None = None,
    ) -> PledgeVerification:
        """Check a pledge receipt without either schedule: its id, each signature in its role, that
        the starter signed with the key its offer named, that ``starter_key`` and ``answerer_key``
        (64 hexadecimal digits each) signed as those roles and, with ``schedule`` and its
        ``opening``, that the schedule file, read with the same keys, columns, kind and scale, is
        the one a lender committed to.

        Raises:
            konstruct.analysis.pledge.PledgeError: A public key, the schedule or the opening cannot
                be read.
        """
        from konstruct.analysis import pledge

        return pledge.verify(
            receipt, starter_key=starter_key, answerer_key=answerer_key, schedule=schedule, opening=opening
        )

    def attest_build(
        self,
        start: str,
        end: str,
        *,
        receipts: Sequence[str | Path] | None = None,
        sign_key: str | Path | None = None,
        output: str | Path | None = None,
    ) -> AttestLedger:
        """The ledger of Konstruct's agent runs issued from ``start`` to ``end`` (days, YYYY-MM-DD,
        inclusive): each run's measures, read from its record in ``receipts`` (``konstruct-out/runs/``
        by default), a Merkle sum tree over them, the period's totals and rates, every file found and
        every file left out with the reason, and the definitions changed since a run cited them.
        With ``sign_key`` (an ed25519 key file the user supplies) it is signed and written to
        ``output`` (``konstruct-out/attest/ledger.json`` by default); without, nothing is written.

        Raises:
            konstruct.analysis.attest.AttestError: The period, the key or a directory cannot be
                read, or the ledger cannot be written.
        """
        from konstruct.analysis import attest

        return attest.build(self, start, end, receipts=receipts, sign_key=sign_key, output=output)

    def attest_verify(
        self,
        file: str | Path,
        *,
        public_key: str | None = None,
        receipts: Sequence[str | Path] | None = None,
        seed: str | None = None,
        ledger: str | Path | None = None,
    ) -> AttestVerification:
        """Check an attest ledger or sample without the run records: its form, counts, totals, root, time
        of making, drift, id and signature (``public_key``, 64 hexadecimal digits, pins the
        signer); with ``receipts``, every run's record and measures again and every file found;
        for a sample, the draw and each run's measured part and path to the signed root, and with
        ``seed`` and ``ledger`` that it was drawn with that seed from that ledger. With a graph,
        also the definitions the runs cited that have changed since.

        Raises:
            konstruct.analysis.attest.AttestError: The public key, the ledger or a directory of
                records cannot be read.
        """
        from konstruct.analysis import attest

        return attest.verify(
            file, public_key=public_key, receipts=receipts, project=self, seed=seed, ledger=ledger
        )

    def attest_sample(
        self,
        ledger: str | Path,
        size: int,
        *,
        seed: str,
        selection: str = 'value',
        full: bool = False,
        receipts: Sequence[str | Path] | None = None,
        output: str | Path | None = None,
    ) -> AttestSample:
        """A sample of a ledger's runs: ``size`` points of the money at stake (``selection``
        ``value``, monetary unit sampling, which never draws a run with none at stake) or ``size``
        runs (``uniform``), drawn from the ledger's root and ``seed``, at least 16 bytes of the
        sampler's own text chosen after it received the signed ledger, each run written with its
        record's measured part (the numbers it stated and the cells they were computed from) and
        its path to the root to ``output`` (``konstruct-out/attest/sample.json`` by default); with
        ``full``, its whole record too.

        Raises:
            konstruct.analysis.attest.AttestError: The seed is too short, the ledger does not hold,
                or a drawn run's record is not among the records.
        """
        from konstruct.analysis import attest

        return attest.sample(
            ledger,
            size=size,
            selection=selection,
            seed=seed,
            full=full,
            receipts=receipts,
            project=self,
            output=output,
        )

    def brief(self, question: str, hide: Sequence[str] = ()) -> Brief:
        """What an answer to one business question needs: the business terms it names (by name,
        synonym or acronym) or means, each with what it is built from and its formula, the tables
        and columns that hold them with what each column means, the values a label column takes
        and its declared foreign keys, and how the tables join.

        Args:
            question: The question, in the user's words.
            hide: Terms to leave out, as if their definitions were unknown: they and every term
                reachable only through them are not shown, and the formula of every term built from
                one is kept back (``formula_hidden``).

        Returns:
            The brief, with ``terms``, ``tables`` and ``joins``.

        Raises:
            konstruct.QueryError: A name in ``hide`` is no term.

        Example::

            brief = project.brief('average SNQI by channel', hide=['SNQI'])
            [t.name for t in brief.terms]
        """
        from konstruct.analysis.question import brief

        return brief(self.graph, question, hide, self._world(), self.out_dir)

    def relate(self, start: str, end: str) -> Connection:
        """How two business entities connect: the relationships between them, the cardinality
        and confidence of the path, and the SQL joins that follow it.

        Args:
            start: The entity to start from, named as :meth:`entity` takes it, or a table no
                entity holds.
            end: The entity or table to reach. A table is joined over the foreign keys the
                warehouse declares and the project's ``relationships`` tests, the fewest of them.

        Returns:
            The shortest path of relationships, the most trusted of the shortest, with whether it
            fans out (``one-to-many``: aggregate before joining) and the joins; ``found`` is
            false when no relationship connects them.

        Raises:
            konstruct.QueryError: ``start`` or ``end`` is no entity or table.

        Example::

            connection = project.relate('customer', 'payment')
            print(connection.join)  # FROM ... AS customers JOIN ... AS orders ON ...
        """
        from konstruct.semantics.world import relate

        return relate(self.graph, start, end, self._world())

    def joins(
        self,
        *,
        warehouse: str | Path | None = None,
        rows: int = 1_000_000,
        timeout: float = 30.0,
        budget: float = 600.0,
        min_containment: float = 0.95,
        sketch_size: int = 2048,
        names: bool = True,
        min_confidence: str = 'medium',
    ) -> Joins:
        """The joins the data supports, with the evidence for each.

        Reads the values of every column read-only (one bounded ``select`` per table, from the
        DuckDB file or Postgres database the build read, and the CSV files of dbt seeds the
        warehouse does not hold), sketches them in the Rust core and compares the columns that can
        join: a column whose distinct values are contained in a key column's, which is unique,
        is proposed as referring to it. Each proposal says how its columns compare with the
        graph's relationships: ``known``, ``new`` or ``contradicts`` (the graph declares the reverse),
        and declared relationships the data does not bear out are listed apart.

        Args:
            warehouse: A DuckDB file or a ``postgresql://`` URL. By default, the warehouse the
                build read, or else the project's dbt seeds alone.
            rows: The most rows read from a table; 0 reads them all.
            timeout: The longest one statement may run, in seconds.
            budget: The longest the reading may take in all, in seconds; tables left are named in
                ``notes``.
            min_containment: The least share of a column's distinct values found in a key.
            sketch_size: The hashes kept per column; an estimate's error falls with its root.
            names: Whether agreeing names (``customer_id`` and ``customers.id``) add to a score.
            min_confidence: The lowest confidence reported (``low``, ``medium`` or ``high``); the
                count of those below it is in ``stats['below_confidence']``.

        Returns:
            The proposals, best first, each with containment and its 95% interval, distinct
            counts, cardinality, confidence and status.

        Raises:
            konstruct.QueryError: An option is out of range, no warehouse and no seed file was
                found, ``warehouse`` is not a DuckDB file or a Postgres URL, or no table could be
                read.

        Example::

            for join in project.joins().joins:
                print(join.via, join.cardinality, join.confidence, join.status)
        """
        from konstruct.analysis import joins as joins_module
        from konstruct.analysis.seedfiles import seed_files

        joins_module.check_options(
            rows=rows,
            timeout=timeout,
            budget=budget,
            min_containment=min_containment,
            sketch_size=sketch_size,
            min_confidence=min_confidence,
        )
        seeds = seed_files(self.graph, self.root)
        target: str | None
        try:
            found = self._target(warehouse)
        except query.QueryError:
            if warehouse is not None or not seeds:
                raise
            target = None
        else:
            if not isinstance(found, str):
                raise query.QueryError('joins reads a DuckDB file or a Postgres database')
            target = found
        if target and not target.startswith(('postgres://', 'postgresql://')) and not Path(target).is_file():
            raise query.QueryError(f'no DuckDB file at {target}')
        result = joins_module.find(
            self.graph,
            self.root,
            target,
            self._world(),
            seeds=seeds,
            rows=rows,
            timeout=timeout,
            budget=budget,
            min_containment=min_containment,
            sketch_size=sketch_size,
            use_names=names,
            min_confidence=min_confidence,
        )
        if target is not None:
            result.source = result.source.replace(Path(target).name, self._shown(target, Path(target).name))
        return result

    def sensitivity(self, ref: str | None = None) -> Sensitivity:
        """Where sensitive data is, where the column lineage takes it and where a transform stops it.

        A column is marked sensitive by a business term with a ``sensitivity`` (in
        ``definitions.yml`` or an ontology pack) that binds it, or by a warehouse tag or masking
        policy on it. Every column computed from a sensitive column is sensitive too, a hashed one
        as pseudonymised, unless every read of it is inside a function ``[sensitivity] sanitisers``
        names or an aggregate over groups the SQL requires to hold at least ``[sensitivity] k``
        rows. Built relations and exposures that receive it are checked against
        ``[sensitivity] holders``.

        Args:
            ref: A table, model or column to report on alone. By default, the whole graph.

        Returns:
            The sensitive columns with their marks, sources and paths, the reads a sanitiser stops,
            the exposures that show the data, the columns that only join or filter, the unmasked
            copies of masked columns, and the relations whose lineage is not known.

        Raises:
            konstruct.QueryError: ``ref`` matches nothing, or several things.
            konstruct.engine.config.ConfigError: ``[sensitivity]`` in konstruct.toml is invalid.

        Example::

            result = project.sensitivity()
            [(c.label, c.sensitivity, c.held) for c in result.unheld]
        """
        from konstruct.analysis.sensitivity import sensitivity

        return sensitivity(self.graph, self._sensitivity_settings(), ref)

    def erasure(self, ref: str, *, levels: int = 3) -> ErasureMap:
        """Where one person's data ends up: every relation holding their rows, for an erasure request.

        Follows the key up and down the column lineage (copies, transformed copies and hashed
        copies), across every key column of its entity, through the foreign keys that refer to it,
        and on to the rows the person owns (an order's payments), as the ontology derives them.

        Args:
            ref: A key column (``customers.customer_id``), an entity (``customer``) or a relation,
                for the key of its entity.
            levels: How many steps of owned rows to follow.

        Returns:
            Each relation with the columns holding the key and how, its sensitive columns, and
            the action it needs (``delete``, ``rebuild``, ``full refresh`` or ``none`` for a view),
            and the exposures that show the data.

        Raises:
            konstruct.QueryError: ``ref`` matches nothing, several things, or a relation with no key.

        Example::

            for holding in project.erasure('customer').holdings:
                print(holding.relation, holding.action, [k.column for k in holding.keys])
        """
        from konstruct.analysis.erasure import erasure

        return erasure(self.graph, ref, self._sensitivity_settings(), levels=levels)

    def _sensitivity_settings(self) -> Settings:
        """``[sensitivity]`` in the project's configuration."""
        from konstruct.analysis.sensitivity import Settings

        return Settings.read(self.config().sections.get('sensitivity'))

    def compile_metric(
        self,
        metric: str,
        *,
        by: Sequence[str] = (),
        where: Sequence[str] = (),
        since: str | None = None,
        until: str | None = None,
        time: str | None = None,
        dialect: str | None = None,
    ) -> Compiled:
        """A metric, grouped and filtered by the business's entities and properties, compiled to
        SQL without running it.

        The SQL reads the metric from the relation that holds it and joins only along relationships the
        project shows many-to-one or one-to-one, each onto a key a test, a primary key something
        enforces or ``konstruct verify`` shows unique; it refuses to add up a value its lineage shows
        copied from another grain, and it always applies the filters the metric's definition requires.
        What it rests on is what the project states and Konstruct reads: a key that repeats despite its
        test can still repeat rows. The result lists every fact it rests on with its confidence, and
        flags those that are only inferred, and a ``where`` condition on a joined property, which leaves
        out the rows that find no match. A query whose joins could repeat rows, that rests on a check
        ``konstruct verify`` failed, or that asks for what cannot be placed is refused, with the reason
        and the link, and has no SQL; so is a condition that is not one SQL condition, a date that is
        not ``YYYY-MM-DD`` and a dialect sqlglot does not know.

        Args:
            metric: The metric's name or synonym, or a column holding it, as :meth:`metric` takes it.
            by: Entities (``customer``, for its key), properties (``customer.first_name``, or
                ``first_name`` when one entity reached has it) and time grains (``month``, or
                ``order_date:month``) to group by.
            where: Conditions on properties, as SQL (``customer.first_name = 'Michael'``).
            since: The first date covered, ``YYYY-MM-DD``.
            until: The date after the last one covered.
            time: The property that dates the metric, for a grain or a range; by default the one
                date or time column of the metric's relation.
            dialect: The SQL dialect to write, by default the project's.

        Returns:
            The SQL, the relationships its joins follow, the required filters it added, the facts
            with their confidence, the flags and anything refused.

        Raises:
            konstruct.QueryError: ``metric`` finds no metric.

        Example::

            result = project.compile_metric('lifetime value', by=['customer.first_name'])
            print(result.sql)
            result.confidence, result.flags, result.refused
        """
        from konstruct.analysis.compile import OntologyQuery, compile_query

        asked = OntologyQuery(metric, list(by), list(where), since, until, time)
        return compile_query(self.graph, asked, dialect=dialect, ontology=self._world())

    def define(self, ref: str) -> query.Definitions:
        """The business definition of a term, or the terms that define a column.

        Looks ``ref`` up as a term name or synonym first (case and spacing ignored), then as a
        column or relation, returning the terms bound to it.

        Args:
            ref: A term (``lifetime value``), a synonym (``LTV``) or a column (``orders.amount``).

        Returns:
            The matching terms, approved first and retired last, with their definition, owner,
            status, grain, required filters and columns. ``terms`` is empty when a column is not
            bound to any term.

        Raises:
            konstruct.QueryError: Nothing matches ``ref``, or it names several columns.

        Example::

            term = project.define('lifetime value').terms[0]
            term.status, term.owner, [c.label for c in term.columns]
        """
        return query.define(self.graph, ref)

    def redefine(
        self,
        term: str,
        *,
        where: str | None = None,
        formula: str | None = None,
        dialect: str | None = None,
    ) -> Redefinition:
        """What changing a business term's meaning would change in every tool, and its proof.

        Finds every implementation of the term among the columns of SQL, dbt models and Airflow
        DAGs and the measures of LookML and Power BI: the columns bound to it, and every column or
        measure whose formula is the term's by the identity test, whatever it is called. Each one
        that can be rewritten exactly gets a text edit at the span of its condition or expression,
        in its own syntax (SQL, Jinja SQL, SQL in an Airflow DAG, LookML); the rest, Power BI measures
        included (DAX is not SQL, so a rewrite of it could not be proved), are
        reported with their file and line, and the certificate's ``searched`` names each input
        searched, each measure found and not read, and what is not searched. The project is built before and after the edits in
        a temporary copy, which proves that each rewritten implementation now computes the new
        definition and that no column that does not depend on one has changed. Nothing in the
        project is written: ``result.apply()`` writes the files and ``result.diff`` is the patch.

        Args:
            term: A term of ``definitions.yml`` or a glossary (its name or a synonym), or a column.
            where: The term's new filter, as a SQL condition (``order_date >= current_date - 30``).
            formula: The term's new formula, as a SQL expression (``sum(amount) - sum(refunds)``).
                Give exactly one of ``where`` and ``formula``.
            dialect: The SQL dialect, when the graph does not say.

        Returns:
            The certificate (``result.to_dict()``, and ``str(result)`` for text), the unified diff
            and the new text of each file.

        Raises:
            konstruct.QueryError: The term is unknown or bound to no formula, or the change is
                not exactly one of ``where`` and ``formula``.

        Example::

            result = project.redefine('active customers', where='order_date >= current_date - 30')
            print(result)
            if result.proved:
                result.apply()
        """
        from konstruct.analysis.redefine import redefine

        def build(root: Path) -> Graph:
            return Project(root, plugins=self.use_plugins).build(run_dbt=False, warehouses=False).graph

        return redefine(
            self.root, self.graph, term, where=where, formula=formula, dialect=dialect, build=build
        )

    def history(self, ref: str, *, limit: int = 50) -> History:
        """When a column's formula changed, and who changed the business terms bound to it.

        Reads the git history of the file that defines the column and of each ``definitions.yml``
        that binds a term to it. The formula is worked out at each commit, so a commit that only
        reformats the SQL is not a change; uncommitted edits are the last entry.

        Args:
            ref: A column, such as ``customers.lifetime_value``.
            limit: The most commits to read for each file.

        Returns:
            The formula changes and term changes, oldest first, each with its commit's author and
            date, and whether a bound term was approved after the latest formula change.

        Raises:
            konstruct.QueryError: ``ref`` is not a column, or matches nothing or several things,
                or ``limit`` is below 1.

        Example::

            history = project.history('customers.lifetime_value')
            [(c.commit.author, c.before, c.after) for c in history.formulas]
            history.last_approval.commit.author if history.last_approval else None
        """
        from konstruct.analysis.history import history

        if limit < 1:
            raise query.QueryError('the limit must be at least 1 commit')
        node = query.resolve_one(self.graph, ref)
        if node.kind != 'column':
            raise query.QueryError(
                f'{ref!r} is a {node.kind}; history takes a column such as {self.graph.label(node)}.<column>'
            )
        return history(self.graph, self.root, node, limit=limit)

    def explain(self, ref: str) -> Explanation:
        """How a column is calculated.

        Returns the column's expression with CTEs, subqueries and aliases inlined, the same
        formula composed through every model upstream until only source columns remain, and step
        by step each column on the way with the joins, filters and grouping of its relation.

        Args:
            ref: A column, such as ``orders.credit_card_amount``.

        Returns:
            The explanation. ``composed`` is None for a source column, and ``complete`` is False
            when some column on the way has no recorded expression.

        Raises:
            konstruct.QueryError: ``ref`` is not a column, or matches nothing or several things.

        Example::

            explanation = project.explain('customer_ltv.lifetime_value')
            explanation.expression  # 'customers.customer_lifetime_value'
            explanation.composed    # 'SUM(raw_payments.amount / 100)'
            [step.conditions for step in explanation.steps]
        """
        from konstruct.analysis.explain import explain

        node = query.resolve_one(self.graph, ref)
        if node.kind != 'column':
            raise query.QueryError(
                f'{ref!r} is a {node.kind}; explain takes a column such as {self.graph.label(node)}.<column>'
            )
        return explain(self.graph, node)

    def english(self, ref: str) -> English:
        """A column's formula in plain English, worded from the formula by a fixed grammar.

        The formula is composed down to source columns, as :meth:`explain` gives it, and each kind
        of expression has one wording, with brackets where the SQL's grouping matters, so the
        sentence says what the SQL says and nothing more. A part with no wording is quoted as SQL
        and listed in ``verbatim``. The joins, filters and grouping of every relation on the way,
        the grain of the column's relation and the required filters of each bound business term
        are worded the same way.

        Args:
            ref: A column, such as ``orders.credit_card_amount``.

        Returns:
            The sentence, the conditions of each relation in English, the grain, the bound terms and
            the column each wording names.

        Raises:
            konstruct.QueryError: ``ref`` is not a column, or matches nothing or several things.

        Example::

            result = project.english('orders.credit_card_amount')
            result.english
            # "the sum of ([amount] divided by 100 if [payment method] is 'credit_card', else 0)"
            [(n.wording, n.column) for n in result.names]  # [('[amount]', 'raw_payments.amount'), ...]
        """
        from konstruct.analysis.english import english

        node = query.resolve_one(self.graph, ref)
        if node.kind != 'column':
            raise query.QueryError(
                f'{ref!r} is a {node.kind}; explain takes a column such as {self.graph.label(node)}.<column>'
            )
        return english(self.graph, node, ontology=self.ontology())

    def receipt(
        self,
        refs: Sequence[str],
        *,
        question: str | None = None,
        answer: str | None = None,
        write: bool = True,
    ) -> Receipt:
        """A receipt for an answer: what it rests on, recorded so that :meth:`check_receipts` can
        say later whether that still holds.

        For each column ``refs`` names (directly, or through a relation, an exposure or a business
        term), the receipt records its formula composed down to source columns, the joins,
        filters and grouping that decide its rows, its source columns, its type, the terms bound
        to it with their status and owner, and whether ``konstruct verify`` confirmed its
        lineage; and the build it answered from. It is appended to
        ``konstruct-out/receipts/<date>.jsonl`` with a digest of its contents.

        Args:
            refs: What the answer rests on: columns, relations, exposures or business terms.
            question: The question answered, recorded as given.
            answer: The answer given, recorded as given.
            write: False to make the receipt without recording it.

        Returns:
            The receipt, with ``citation``, a paragraph to put under the answer.

        Raises:
            konstruct.QueryError: A name matches nothing or several things, or names something
                an answer cannot rest on, or ``refs`` is empty.

        Example::

            receipt = project.receipt(['customers.customer_lifetime_value'], question='LTV of 3?')
            print(receipt.citation)
        """
        from konstruct.analysis.receipts import DIRECTORY, issue

        return issue(
            self.graph,
            self.root,
            self.out_dir / DIRECTORY,
            list(refs),
            graph_file=self.graph_path,
            question=question,
            answer=answer,
            write=write,
        )

    def receipts(self, ids: Sequence[str] | None = None) -> list[Receipt]:
        """The receipts issued for this project, in the order issued, or those ``ids`` name
        (each an id, or the start of one, such as ``r-7f3a``).

        Raises:
            konstruct.QueryError: An id names no receipt, or several, or a receipt it names does
                not match its digest or cannot be read.
        """
        from konstruct.analysis.receipts import DIRECTORY, read

        return read(self.out_dir / DIRECTORY, list(ids) if ids else None, root=self.root)

    def check_receipts(
        self, ids: Sequence[str] | None = None, *, history: bool = True, refresh: bool = True
    ) -> ReceiptCheck:
        """Whether what each receipt's answer rests on still holds in the current graph.

        A receipt is stale when a column it rests on was removed, or its formula, row conditions,
        sources or type changed, or an approved term it rests on changed its meaning or status;
        tampered when its record does not match its digest. A rebuild that changes none of these
        leaves it holding. A graph older than its inputs cannot say a receipt holds, so the graph
        is brought up to date first, as ``build(update=True)`` does; with ``refresh`` False, a
        receipt it would say holds is unchecked instead.

        Args:
            ids: Only these receipts (each an id or the start of one); by default, every one.
            history: Read git history to say which commit changed what.
            refresh: Update the graph first when inputs changed since it was built.

        Returns:
            Each receipt with its status, what changed and who changed it; ``passed`` is True
            when every one holds.

        Raises:
            konstruct.QueryError: An id names no receipt, or several.

        Example::

            result = project.check_receipts()
            [(r.id, r.status, [c.reasons for c in r.changes]) for r in result.receipts]
        """
        from konstruct.analysis.receipts import DIRECTORY, check

        changed = self.changed_inputs()
        if changed and refresh:
            self.build(update=True)
            changed = self.changed_inputs()
        return check(
            self.graph,
            self.root,
            self.out_dir / DIRECTORY,
            list(ids) if ids else None,
            graph_file=self.graph_path,
            history=history,
            changed_inputs=changed,
        )

    def export(
        self,
        fmt: str,
        *,
        select: str | None = None,
        columns: bool = False,
        namespace: str | None = None,
    ) -> str:
        """The graph in a format other tools read.

        Args:
            fmt: ``openlineage`` (JSON lines of static ``JobEvent`` objects with schema and column
                lineage facets), ``mermaid``, ``dot``, ``csv`` (one row per column edge), or the
                ontology as ``ossie`` (an Apache Ossie semantic model), ``owl`` (OWL 2 in Turtle),
                ``semantic-view`` (a Snowflake ``CREATE SEMANTIC VIEW`` statement) or
                ``metric-view`` (Databricks metric views), ``odcs`` (ODCS 3.2 data contracts, one YAML
                document per model that holds an entity or a measure), or a format a plugin the
                project enables adds.
            select: Only the lineage, both directions, of this table or column (not for the
                ontology formats).
            columns: For ``mermaid`` and ``dot``, draw columns and column lineage.
            namespace: For ``openlineage``, the dataset namespace (default ``<dialect>://konstruct``);
                for ``owl``, the ontology's IRI (default ``urn:konstruct:<project>``).

        Returns:
            The export as text.

        Raises:
            konstruct.outputs.export.ExportError: ``fmt`` is not one of the formats, ``select`` is given
                with an ontology format, the ontology has no entities or measures to export, or a
                plugin's format failed. It is a ``ValueError``.
            konstruct.QueryError: ``select`` matches nothing or several things.

        Example::

            Path('lineage.jsonl').write_text(project.export('openlineage', namespace='duckdb://shop'))
            print(project.export('mermaid', select='orders.amount', columns=True))
            Path('shop.ttl').write_text(project.export('owl', namespace='https://example.com/shop'))
        """
        from konstruct.outputs.export import export

        node = query.resolve_one(self.graph, select) if select else None
        return export(
            self.graph, fmt, select=node, columns=columns, namespace=namespace, plugins=self.plugins()
        )

    def check_contract(self, contract: str | Path) -> ContractCheck:
        """Test the claims of an ODCS data contract against the graph.

        The contract's columns and their types, its keys, the columns that never hold a null, its
        relationships and its measures are each checked against what the graph knows, without
        reading the warehouse. A claim is ``contradicted`` when the graph holds the opposite (or is
        in the wrong shape) and ``unsupported`` when nothing in it says so. Konstruct runs no quality
        rule: each is listed in :attr:`~konstruct.analysis.contract.ContractCheck.not_run`.

        Args:
            contract: The contract's text (one YAML document, or several), or a ``Path`` to read it from.

        Returns:
            The claims tested, the findings and the quality rules that were not run.

        Raises:
            konstruct.QueryError: The file cannot be read, or is not YAML or not a data contract.

        Example::

            result = project.check_contract(Path('contracts/orders.yml'))
            assert result.ok, str(result)
        """
        from konstruct.analysis.contract import check_contract

        try:
            text = contract.read_text(encoding='utf-8') if isinstance(contract, Path) else contract
            return check_contract(self.graph, text, self.ontology())
        except (OSError, ValueError) as error:
            raise query.QueryError(str(error)) from error

    def list(self, kinds: list[str] | None = None) -> query.Listing:
        """Every node of the given kinds.

        Args:
            kinds: Node kinds such as ``['model']`` or ``['task', 'dag']``. By default, tables,
                models, sources, seeds and snapshots.

        Example::

            [item.label for item in project.list(['model']).items]
        """
        return query.list_nodes(self.graph, kinds)

    def verify(
        self,
        *,
        warehouse: str | Path | None = None,
        seed: int = 1729,
        max_rows: int = 10000,
        models: Sequence[str] | None = None,
        write: bool = True,
        ontology: bool = True,
    ) -> Verification:
        """Check the graph's column lineage against the data.

        For every dbt model and SQL-built table, copies its inputs (DuckDB), works inside a
        transaction that is rolled back (Postgres), or copies a sample of each input into an
        in-memory DuckDB database (Snowflake, BigQuery, Databricks, Trino), perturbs one input
        column at a time by shifting, nulling and shuffling it, reruns the model's SQL and records
        which outputs change. A claimed edge is confirmed when its output changes; an observed influence the
        graph does not claim is reported as unexplained.

        Args:
            warehouse: A DuckDB file, a ``postgresql://`` URL, or ``snowflake``, ``bigquery``,
                ``databricks`` or ``trino`` for the configured warehouse of that type, sampled. By default,
                the DuckDB or Postgres warehouse the build read.
            seed: The random seed, so a run can be repeated exactly.
            max_rows: The most rows sampled from any input.
            models: Only these models or tables; the ontology's keys and relationships are
                checked only where all their tables are among them.
            write: Write ``VERIFY.md`` and ``verify.json``, and mark verified edges in
                ``graph.json``, ``graph.html``, ``explain.json`` and ``ontology.yml``.
            ontology: Also check each key and relationship of the ontology over its whole tables,
                on DuckDB and Postgres; ``False`` reads only what the lineage check needs.

        Returns:
            One result per model, with ``totals()`` across them.

        Raises:
            konstruct.QueryError: No warehouse was found.

        Example::

            result = project.verify(seed=7)
            result.totals()  # {'claimed': 36, 'confirmed': 36, 'unexplained': 0, ...}
        """
        from konstruct.analysis.verify import annotate, verify
        from konstruct.outputs.html import viewer_data, write_html, write_viewer_data
        from konstruct.semantics.ontology import derive as derive_ontology

        graph = self.graph
        target = self._target(warehouse)
        result = verify(
            graph,
            self.root,
            target,
            seed=seed,
            max_rows=max_rows,
            only=list(models) if models else None,
            ontology=ontology,
        )
        result.warehouse = self._shown(target, result.warehouse)
        if write:
            annotate(graph, result)
            page, explain = self.out_dir / 'graph.html', self.out_dir / 'explain.json'
            shown = page.is_file() or explain.is_file()
            derived = derive_ontology(graph) if shown or (self.out_dir / 'ontology.yml').is_file() else None
            data = viewer_data(graph, self.out_dir, ontology=derived) if shown else None
            if data is not None:
                # Before graph.json, as the build writes it: `konstruct serve` reloads explain.json
                # when graph.json changes.
                write_viewer_data(data, explain)
            graph.write(self.graph_path)
            self._stamp = self._file_stamp()
            if data is not None and page.is_file():
                write_html(graph, page, data=data)
            if derived is not None and (self.out_dir / 'ontology.yml').is_file():
                derived.write(self.out_dir / 'ontology.yml')
            jsonio.write_text(self.out_dir / 'VERIFY.md', result.markdown())
            jsonio.write_text(self.out_dir / 'verify.json', json.dumps(document(result), indent=1) + '\n')
        return result

    def mutate(
        self,
        *,
        warehouse: str | Path | None = None,
        seed: int = 1729,
        max_rows: int = 1000,
        max_mutants: int = 30,
        operators: Sequence[str] | None = None,
        models: Sequence[str] | None = None,
        suggest: bool = True,
        write: bool = True,
    ) -> MutationTesting:
        """Mutation test the project's dbt tests: would they fail if a model were wrong?

        For each dbt model, makes small semantic mutants of its compiled SQL (an aggregate swapped,
        a filter or join condition dropped or negated, a join type, a comparison or a date moved, a
        COALESCE removed, a CASE branch dropped), runs each in verify's read-only engines on a
        sample of the model's inputs, and runs the dbt data tests and unit tests that read the model
        against it. A mutant is killed when a test fails on it. For each survivor, a test that
        would have killed it is suggested.

        Args:
            warehouse: As for :meth:`verify`.
            seed: The seed of the mutant sample, so a run can be repeated exactly.
            max_rows: The most rows sampled from any input.
            max_mutants: The most mutants run per model.
            operators: The kinds of mutation to make (by default all of
                :data:`konstruct.core.mutate.OPERATORS`).
            models: Only these models.
            suggest: Find, for each survivor, a test that would kill it.
            write: Write ``MUTATION.md`` and ``mutation.json``.

        Returns:
            One result per model, with ``totals()`` and ``score`` across them.

        Raises:
            konstruct.QueryError: No warehouse was found, or an operator is unknown.

        Example::

            result = project.mutate(models=['orders'], max_mutants=10)
            result.score  # killed / (killed + survived)
        """
        from konstruct.analysis.mutation import mutate
        from konstruct.core.mutate import OPERATORS

        chosen = tuple(operators) if operators else OPERATORS
        unknown = sorted(set(chosen) - set(OPERATORS))
        if unknown:
            raise query.QueryError(
                f'unknown mutation operator {unknown[0]!r}; choose from {", ".join(OPERATORS)}'
            )
        target = self._target(warehouse)
        result = mutate(
            self.graph,
            self.root,
            target,
            seed=seed,
            max_rows=max_rows,
            max_mutants=max_mutants,
            operators=chosen,
            only=list(models) if models else None,
            suggest=suggest,
            settings=self._sensitivity_settings(),
        )
        result.warehouse = self._shown(target, result.warehouse)
        if write:
            self.out_dir.mkdir(parents=True, exist_ok=True)
            jsonio.write_text(self.out_dir / 'MUTATION.md', result.markdown())
            jsonio.write_text(self.out_dir / 'mutation.json', json.dumps(document(result), indent=1) + '\n')
        return result

    def why(
        self,
        column: str,
        where: Mapping[str, str],
        *,
        warehouse: str | Path | None = None,
        limit: int = 50,
        max_rows: int = 1_000_000,
    ) -> Why:
        """The source rows behind one value of a column, each with its share, and the related rows
        a filter or a join left out, with the reason.

        The value is the row of the column's model that ``where`` picks (``{'customer_id': '42'}``).
        Runs read-only in verify's engines: the model's SQL is composed down to source tables, each
        source is copied for the key alone where that is exact, and the computing step is rerun with
        each row carrying the ids of its source rows.

        Args:
            column: A column, such as ``customer_ltv.lifetime_value``.
            where: Output columns of the model and the values that pick one row.
            warehouse: As for :meth:`verify`. A dbt seed a DuckDB warehouse does not hold is read
                from its CSV file, and with no warehouse at all, the project's seeds alone.
            limit: The most rows listed in each table.
            max_rows: The most rows copied from any source.

        Returns:
            The value, its contributing rows with their shares, and the rows left out. Values of
            sensitive columns (see :meth:`sensitivity`) are masked, and so is every share when any
            column the value is computed from is sensitive; ``masked`` names what was masked.

        Raises:
            konstruct.QueryError: The column is not built by SQL that verify can rerun, the key does
                not lead to the rows that compute it, or the SQL is of a shape whose rows cannot be
                traced.

        Example::

            result = project.why('customer_ltv.lifetime_value', {'customer_id': '3'})
            result.value, [c.values for c in result.contributions]
        """
        from konstruct.analysis.why import why

        target = self._seeded(warehouse)
        result = why(
            self.graph,
            self.root,
            target,
            column,
            dict(where),
            limit=limit,
            max_rows=max_rows,
            settings=self._sensitivity_settings(),
        )
        result.warehouse = self._shown(target, result.warehouse)
        return result

    def whymoved(
        self,
        metric: str,
        period_a: str | None = None,
        period_b: str | None = None,
        *,
        warehouse: str | Path | None = None,
        time: str | None = None,
        agg: str = 'sum',
        base: str | None = None,
        segments: int = 5,
        depth: int = 3,
        budget: float = 10.0,
        max_rows: int = 10_000_000,
    ) -> WhyMoved:
        """Why a metric moved between two periods: the change split exactly over the source rows
        that moved it, with the path through the code that carries each part.

        The column's SQL is composed down to source tables and run read-only in verify's sandbox.
        The change of its value is split over the combinations of values of the source columns
        its filters, joins and group-bys read (additively for a sum or a count; by Shapley values
        over the sums where the formula multiplies or divides, and by rate and mix for a ratio),
        and the segments that explain most of it are searched for. Each is given the loader of its
        source, the models, files and tasks on the way, and facts of the data (rows that stopped
        arriving, nulls that appeared, a join that fans out).

        Args:
            metric: A column, such as ``order_revenue.revenue``.
            period_a: A date (``2026-01-05``) or a range (``2026-01-05..2026-01-11``) on the
                metric's time column.
            period_b: The period compared with it.
            warehouse: As for :meth:`verify`.
            time: The column of the metric's model the periods are on, when Konstruct cannot tell
                from its grain and names.
            agg: ``sum`` (default), ``avg`` or ``count`` of a column that is computed row by row.
            base: A commit: compare the metric's definition there with the definition now, on
                today's data (``period_a`` limits the rows to a period, and ``period_b`` is not given).
            segments: The most segments returned.
            depth: The most source columns one segment fixes.
            budget: The seconds the search may take.
            max_rows: The most rows copied from any source.

        Returns:
            The values, the waterfall's contributors and the arithmetic that split the change.

        Raises:
            konstruct.QueryError: The column is not built by SQL verify can rerun, is not a sum of
                rows, or the periods do not fit the data.

        Example::

            result = project.whymoved('order_revenue.revenue', '2026-01-05..2026-01-11', '2026-01-12..2026-01-18')
            result.change, [c.label() for c in result.contributors]
        """
        from konstruct.analysis.whymoved import whymoved

        target = self._seeded(warehouse)
        base_sql = self._definition_at(metric, base) if base else None
        result = whymoved(
            self.graph,
            self.root,
            target,
            metric,
            period_a,
            period_b,
            time_column=time,
            agg=agg,
            base_sql=base_sql,
            base=base,
            max_rows=max_rows,
            segments=segments,
            depth=depth,
            budget=budget,
            settings=self._sensitivity_settings(),
        )
        result.warehouse = self._shown(target, result.warehouse)
        return result

    def prove(
        self,
        metric: str,
        where: Mapping[str, str] | None = None,
        *,
        as_of: str | None = None,
        sign_key: str | Path | None = None,
        warehouse: str | Path | None = None,
        out: str | Path | None = None,
        max_rows: int = 1_000_000,
        write: bool = True,
    ) -> Proved:
        """A proof that a metric's value was computed by its formula over specific rows.

        The metric is computed in verify's read-only sandbox (see :meth:`why`), and the source
        rows that make it up are committed to in a Merkle sum tree with BLAKE2b: the proof
        (``.kproof``) holds the result, the formula composed down to source columns and its
        digest, the lineage, the root and the code's commit; the data file (``.kdata``, beside
        it) holds the rows, which the holder keeps. :meth:`audit` checks a proof without the
        warehouse. SUM, COUNT, MIN, MAX, AVG and ratios of them are proven.

        Args:
            metric: A column, such as ``revenue.total_revenue``, or the name of a metric that
                one column holds.
            where: Output columns of the metric's model and the values that pick its row, when it
                has more than one.
            as_of: The reporting date or period the holder states, recorded and signed.
            sign_key: A file holding an ed25519 key you supply (64 hexadecimal digits, a PKCS#8
                PEM or 32 raw bytes) to sign with. No key is generated or kept.
            warehouse: As for :meth:`verify`.
            out: Where to write the proof; by default ``konstruct-out/proofs/<metric>.kproof``.
            max_rows: The most rows copied from any source.
            write: False to make the proof without writing it.

        Raises:
            konstruct.QueryError: The metric is not an aggregate that decomposes, its SQL cannot
                be traced, or the rows do not give its value.

        Example::

            proved = project.prove('revenue.total_revenue', sign_key='audit.key')
            proved.path, proved.result, proved.leaves
        """
        from konstruct.analysis import proofs

        target = self._seeded(warehouse)
        proved = proofs.prove(
            self.graph,
            self.root,
            target,
            self._metric_column(metric),
            where,
            as_of=as_of,
            sign_key=Path(sign_key) if sign_key else None,
            max_rows=max_rows,
            settings=self._sensitivity_settings(),
        )
        if write:
            path = Path(out) if out else proofs.default_path(proved, self.out_dir / 'proofs')
            proofs.write(proved, path, self.path)
        return proved

    def _metric_column(self, name: str) -> Node:
        """The column a metric is: the column ``name`` names, or the first that holds the metric."""
        try:
            node = query.resolve_one(self.graph, name)
            if node.kind == 'column':
                return node
        except query.QueryError:
            pass
        for found in self.metric(name).metrics:
            for column in found.columns:
                if column.id and column.id in self.graph.nodes:
                    return self.graph.nodes[column.id]
        raise query.QueryError(f'{name} is not a column or a metric that a column holds')

    def open_proof(
        self, request: str | Path, data: str | Path | None = None, out: str | Path | None = None
    ) -> Opened:
        """The holder's answer to an auditor's sample request: the leaves it asks for, each with
        its Merkle path, from the data file :meth:`prove` wrote (by default beside the request,
        with the suffix ``.kdata``). Written beside the request as ``.kopen`` unless ``out`` says.

        Raises:
            konstruct.QueryError: A file cannot be read, or the data is not the committed rows.
        """
        from konstruct.analysis import proofs

        return proofs.open_sample(Path(request), Path(data) if data else None, Path(out) if out else None)

    def audit(
        self,
        proof: str | Path,
        *,
        public_key: str | None = None,
        sample: int | None = None,
        method: str = 'both',
        data: str | Path | None = None,
        seed: str | None = None,
        accept_unchecked: bool = False,
        accept: Sequence[str] = (),
        key_file: bool = False,
        code: bool = False,
    ) -> Audited:
        """Check a proof: its structure, id, signature, that the shares, filters and result formula
        it evaluates are what its composed formula and conditions give, that its sum tree
        aggregates to its result, and that what it states of a row can be evaluated. Needs no
        warehouse and no graph unless ``code`` is True.

        Args:
            proof: A ``.kproof`` file.
            public_key: The public key (64 hexadecimal digits, or with ``key_file`` a PEM public
                key file) the proof must be signed by.
            sample: Write a request for this many random leaves and, by ``method``, as many points
                of the total amount, beside the proof, drawn from a seed chosen now (``seed``, in
                hexadecimal digits, at least 16 bytes, or random).
            method: What the sample draws: ``both`` (leaves chosen uniformly, which bound how many
                are bad, and points of the total amount, which bound a node that states a large
                sum) or ``leaves``. ``units`` alone is refused: points do not find an error towards
                zero.
            data: The folder the holder's openings (``.kopen``) are in: check them against the
                request issued earlier.
            accept_unchecked: Accept every category of what an auditor cannot evaluate (a share
                or filter outside the formula language, a condition no row decides) without
                checking it; the result names what was passed over. The result formula is derived
                and never accepted unchecked.
            accept: The categories to accept, by name (``having``, ``window``, ``limit``,
                ``distinct``, ``nested``, ``share``, ``filter``, ``condition``), as the failed
                check lists them.
            key_file: Read ``public_key`` from a file where it is not 64 digits.
            code: Also compare the proof's formula with this project's code as it is now, as the
                lineage lockfile compares a pin, and say what changed.

        Raises:
            konstruct.QueryError: A file cannot be read.
        """
        from konstruct.analysis import proofs

        return proofs.audit(
            Path(proof),
            public_key=public_key,
            sample=sample,
            method=method,
            data=Path(data) if data else None,
            seed=seed,
            accept_unchecked=accept_unchecked,
            accept=accept,
            allow_key_file=key_file,
            graph=self.graph if code else None,
            root=self.root if code else None,
        )

    def assure_run(
        self,
        *,
        period: str,
        materiality: str | float,
        period_end: str | None = None,
        confidence: float = 0.95,
        expected: str | float = 0,
        request: str | Path | Mapping[str, Any] | None = None,
        journal: Mapping[str, Any] | None = None,
        confirmations: Mapping[str, Any] | None = None,
        seed: str | None = None,
        sign_key: str | Path | None = None,
        out: str | Path | None = None,
        private: str | Path | None = None,
        warehouse: str | Path | None = None,
        model: bool = False,
        client: Any = None,
        claude_model: str | None = None,
        limits: Any = None,
    ) -> Assured:
        """An audit of the company's financial statement lines that anyone can check: each line
        mapped to its governed definition and proved for the period, revenue sampled by monetary
        unit on its proof's sum tree and vouched to the committed customer master, the journal
        tested, cash receipts and receivables reconciled to what a counterparty confirmed through
        the private data handshake, and an opinion, in one signed directory that
        :meth:`assure_verify` checks without the data.

        Args:
            period: The fiscal period, as the models' period column names it (``FY2026``).
            materiality: The amount above which a misstatement matters.
            period_end: The period's last day (default: 31 December of the period's year).
            confidence: The confidence of the sample (default 0.95).
            expected: The misstatement expected, which enlarges the sample.
            request: A request file (JSON or YAML with ``lines`` and ``journal``) or its contents.
            journal: The journal tests' configuration, merged over the defaults.
            confirmations: Each reconciled line (``cash_receipts``, ``receivables``) to a
                :class:`konstruct.analysis.assure.Confirmation` or a mapping with ``receipt``,
                ``state`` and ``total``.
            seed: Hexadecimal digits the auditor mixes into the sample's seed, with the root.
            sign_key: The ed25519 key file the proofs and the audit are signed with.
            out: The audit's directory (default ``konstruct-out/assure/audit``).
            private: Where the committed rows are kept (default beside the audit, never inside).
            warehouse: As for :meth:`verify`.
            model: True to have the crew (a lead, a substantive tester, a controls tester and the
                Auditor) plan the procedures and write the findings; by default no model is used.
            client: The Claude client (a :class:`konstruct.interfaces.claude.Replay` in tests).
            claude_model: The Claude model, when ``model`` is True.
            limits: The :class:`konstruct.interfaces.claude.Limits` of each agent's run.

        Raises:
            konstruct.analysis.assure.AssureError: The request, an amount, a confirmation or a
                directory is refused.

        Example::

            audit = project.assure_run(period='FY2026', materiality=100_000, sign_key='audit.key')
            audit.opinion['line']
        """
        from konstruct.analysis import assure

        name = None
        if isinstance(request, (str, Path)):
            name = Path(request).name
            request = assure.read_request(request)
        confirmed: dict[str, assure.Confirmation] = {}
        for key, given in (confirmations or {}).items():
            if isinstance(given, assure.Confirmation):
                confirmed[key] = given
            else:
                confirmed[key] = assure.Confirmation(
                    Path(given['receipt']), Path(given['state']), given.get('total')
                )
        try:
            extra = bytes.fromhex(seed) if seed else b''
        except ValueError as error:
            raise assure.AssureError('--seed is hexadecimal digits') from error
        common: dict[str, Any] = {
            'period': period,
            'materiality': materiality,
            'period_end': period_end,
            'confidence': confidence,
            'expected': expected,
            'request': request,
            'request_name': name,
            'journal_config': journal,
            'confirmations': confirmed,
            'auditor_seed': extra,
            'sign_key': Path(sign_key) if sign_key else None,
            'out': Path(out) if out else None,
            'private': Path(private) if private else None,
            'warehouse': warehouse,
        }
        if model:
            from konstruct.interfaces import assure as crew
            from konstruct.interfaces.claude import DEFAULT_MODEL

            return crew.run(self, **common, client=client, model=claude_model or DEFAULT_MODEL, limits=limits)
        return assure.run(self, **common)

    def assure_confirm(
        self,
        offer: str | Path,
        *,
        table: str,
        key: str,
        amount: str,
        output: str | Path = 'answer.kh',
        state: str | Path = 'konstruct-handshake.state',
        warehouse: str | Path | None = None,
        min_overlap: int = 10,
    ) -> HandshakeAnswer:
        """The auditor's answer to a counterparty's confirmation offer: each ``key`` of ``table``
        with its total ``amount``, as ``KEY:AMOUNT``, blinded, with the amounts encrypted for the
        total over what both sides hold alike. The counterparty finishes and sends a receipt,
        which :meth:`assure_run` reads.

        Raises:
            konstruct.analysis.assure.AssureError: The rows cannot be read or the offer is refused.
        """
        from konstruct.analysis import assure

        return assure.answer_confirmation(  # type: ignore[no-any-return]
            self,
            offer,
            table=table,
            key=key,
            amount=amount,
            output=output,
            state=state,
            warehouse=warehouse,
            min_overlap=min_overlap,
        )

    def assure_verify(
        self,
        audit: str | Path,
        *,
        public_key: str | None = None,
        accept: Sequence[str] = (),
        allow_unsigned: bool = False,
        key_file: bool = False,
        seed: str | bytes | None = None,
    ) -> AssureVerified:
        """Check an audit without the company's data: every proof, the signature, the sample's
        size and draw (reproduced from the commitment's root), its openings, evidence and
        projection, each journal test flag against the row it opens, each reconciliation's
        receipt and arithmetic, and the opinion; which conclusions hold.

        Args:
            audit: The audit's directory, or its ``assure.json``.
            public_key: The key it must be signed by (64 hexadecimal digits, or with ``key_file``
                a PEM public key file).
            accept: The categories of what a proof cannot recompute that you accept.
            allow_unsigned: Check an unsigned audit instead of failing it.
            key_file: Read ``public_key`` from a file.
            seed: The seed the auditor gave the run (hexadecimal or bytes): the check fails unless
                the sample was drawn with it.

        Without ``public_key`` the result shows only that the file is self-consistent and is never
        ``complete``: anyone with a key could have made and signed it.

        Raises:
            konstruct.analysis.assure.AssureError: The directory holds no audit, or the files it
                names are too large together.
        """
        from konstruct.analysis import assure

        return assure.verify(
            audit,
            public_key=public_key,
            accept=accept,
            allow_unsigned=allow_unsigned,
            allow_key_file=key_file,
            seed=seed,
        )

    def diligence_pack(
        self,
        *,
        request: str | Path | Mapping[str, Any] | None = None,
        as_of: str | None = None,
        periods: str = 'monthly',
        count: int | None = None,
        sign_key: str | Path | None = None,
        out: str | Path | None = None,
        private: str | Path | None = None,
        warehouse: str | Path | None = None,
        model: bool = False,
        client: Any = None,
        claude_model: str | None = None,
        limits: Any = None,
    ) -> DiligencePacked:
        """A diligence pack: each requested KPI mapped to the company's governed definition (or
        reported missing), computed for each period in verify's read-only sandbox, proven and
        signed with :meth:`prove`, and set against the standard definition, in one directory a
        counterparty checks with :meth:`diligence_verify` without the data.

        Args:
            request: A request file (JSON or YAML with ``kpis``) or its contents; the standard
                KPI list when left out.
            as_of: The reporting date; the periods end with the one that holds it.
            periods: ``monthly`` or ``quarterly``.
            count: How many periods (default 12 months or 4 quarters).
            sign_key: The ed25519 key file the proofs and the pack are signed with.
            out: The pack's directory (default ``konstruct-out/diligence/pack``).
            private: Where the committed rows are kept (default beside the pack, never inside).
            warehouse: As for :meth:`verify`.
            model: True to have Claude map the KPIs and write the summary; by default each KPI
                is mapped by its names, with no model.
            client: The Claude client (a :class:`konstruct.interfaces.claude.Replay` in tests).
            claude_model: The Claude model, when ``model`` is True.
            limits: The :class:`konstruct.interfaces.claude.Limits` of the run.

        Raises:
            konstruct.analysis.diligence.DiligenceError: The request, a period or a directory is
                refused.

        Example::

            packed = project.diligence_pack(as_of='2026-09-30', sign_key='company.key')
            packed.directory, [k['status'] for k in packed.kpis]
        """
        from konstruct.analysis import diligence

        name = None
        if isinstance(request, (str, Path)):
            name = Path(request).name
            request = diligence.read_request(request)
        common: dict[str, Any] = {
            'request': request,
            'request_name': name,
            'as_of': as_of,
            'period_kind': periods,
            'count': count,
            'sign_key': Path(sign_key) if sign_key else None,
            'out': Path(out) if out else None,
            'warehouse': warehouse,
        }
        if model:
            from konstruct.interfaces import diligence as agent
            from konstruct.interfaces.claude import DEFAULT_MODEL

            return agent.run(
                self,
                **common,
                private_dir=Path(private) if private else None,
                client=client,
                model=claude_model or DEFAULT_MODEL,
                limits=limits,
            )
        return diligence.pack(self, **common, private=Path(private) if private else None)

    def diligence_open(
        self, requests: str | Path, private: str | Path | None = None
    ) -> builtins.list[Opened]:
        """The company's answer to a counterparty's sample requests: each ``.krequest`` in
        ``requests`` opened from the committed rows in ``private`` (by default the directory
        :meth:`diligence_pack` kept them in), written beside it as ``.kopen``."""
        from konstruct.analysis import diligence

        where = Path(private) if private else self.out_dir / 'diligence' / 'pack-private'
        return diligence.open_requests(Path(requests), where)

    def diligence_verify(
        self,
        pack: str | Path,
        *,
        public_key: str | None = None,
        sample: int | None = None,
        method: str = 'both',
        seed: str | None = None,
        data: str | Path | None = None,
        accept: Sequence[str] = (),
        allow_unsigned: bool = False,
        key_file: bool = False,
    ) -> DiligenceVerified:
        """Check a diligence pack without the company's data: every proof's audit, the pack's id
        and signature, each figure against its proof, the deviations from the standard
        definitions run again, and a verdict per KPI (``verified``, ``verified_with_deviation``,
        ``failed`` or ``missing``), with a headline of how many requested KPIs are proved.

        Args:
            pack: The pack's directory, or its ``pack.json``.
            public_key: The key the pack must be signed by (64 hexadecimal digits, or with
                ``key_file`` a PEM public key file).
            sample: Write a sample request for this many rows of each proof, to send to the
                company.
            method: What the sample draws, as for :meth:`audit`.
            seed: The sample's seed, in hexadecimal digits.
            data: The folder of the company's answers (``.kopen``) to check.
            accept: The categories of what a proof cannot recompute that you accept, as for
                :meth:`audit` (``nested`` for an aggregate of aggregates).
            allow_unsigned: Check an unsigned pack instead of failing it.
            key_file: Read ``public_key`` from a file.

        Raises:
            konstruct.analysis.diligence.DiligenceError: The directory holds no pack.
        """
        from konstruct.analysis import diligence

        return diligence.verify(
            pack,
            public_key=public_key,
            sample=sample,
            method=method,
            seed=seed,
            data=data,
            accept=accept,
            allow_unsigned=allow_unsigned,
            allow_key_file=key_file,
        )

    def verify_conflicts(
        self,
        *,
        warehouse: str | Path | None = None,
        limit: int | None = 50,
        max_rows: int = 1_000_000,
        models: Sequence[str] | None = None,
        write: bool = True,
        every: bool = False,
    ) -> ConflictsOnData:
        """Run each measure conflict :meth:`conflicts` finds on the same rows, and say whether, and
        where, the two definitions disagree on the data.

        Both sides' models are composed down to source tables and run read-only in verify's
        engines, on one copy of each source. The rows are matched by a column that identifies the
        rows of both (a key in the derived ontology, or a column named like an identifier, unique
        in both outputs); the run counts the rows whose values differ and the rows only one side
        has, gives both totals and lists up to five rows that differ most. A dbt seed the warehouse
        does not hold is read from its CSV file, so a project with seeds runs with no warehouse at
        all.

        Args:
            warehouse: As for :meth:`verify`; by default the warehouse the build read, or else the
                project's dbt seeds alone.
            limit: The most pairs run, the most consequential first.
            max_rows: The most rows copied from any source.
            models: Only the pairs with a column of one of these models or tables.
            write: Write ``conflict_data.json`` beside the graph, which the findings after a build
                read.
            every: Also run the pairs that share only a name and read no source column in common.

        Returns:
            One result per pair, with ``counts()`` across them.

        Raises:
            konstruct.QueryError: There are pairs to run but no warehouse and no seeds, or a model
                named in ``models`` is not in the graph.

        Example::

            for pair in project.verify_conflicts().pairs:
                print(pair.a, pair.b, pair.summary())
        """
        from konstruct.analysis.conflict_data import conflicts_on_data, remote
        from konstruct.analysis.conflicts import find_conflicts

        graph = self.graph
        touching: set[str] | None = None
        if models:
            touching = set()
            for name in models:
                found = [n for n in graph.relations() if name in (n.name, n.id, graph.label(n))]
                if not found:
                    raise query.QueryError(f'no model or table named {name!r}')
                touching |= {c.id for n in found for c in graph.columns_of(n.id)}
        target: str | Engine | None
        try:
            target = self._target(warehouse)
        except query.QueryError:
            if warehouse is not None:
                raise
            target = None  # the seeds alone, if there are any
        if warehouse is None and isinstance(target, str) and not remote(target) and not Path(target).exists():
            target = None
        result = conflicts_on_data(
            graph,
            self.root,
            target,
            conflicts=find_conflicts(graph, touching=touching),
            limit=limit,
            every=every,
            max_rows=max_rows,
            settings=self._sensitivity_settings(),
        )
        if isinstance(target, str) and not remote(target):
            shown = self._shown(target, str(target))
            result.warehouse = result.warehouse.replace(str(target), shown, 1)
        if write:
            jsonio.write_text(
                self.out_dir / 'conflict_data.json', json.dumps(document(result), indent=1) + '\n'
            )
        return result

    def release_notes(
        self, since: str | None = None, *, until: str | None = None, limit: int = 200
    ) -> ReleaseNotes:
        """The changes to formulas, rows and business terms in a range of commits, newest first.

        Each dbt model and SQL file a commit changed is compared with its parent by canonical
        expressions, as :meth:`diff` compares a branch, so reformatting is not a change. Each changed
        column, and each relation whose joins, filters or grouping changed, is an entry with the
        formula or conditions before and after as SQL and in plain English, the commit's author and
        date, what it affects downstream (columns, exposures and their owners, business terms), and
        for each business term bound to it or downstream of it the commit that approved the term
        after the change, if one has. Changes to the business terms themselves are entries too.
        Reads only git and the graph.

        Args:
            since: A commit, tag or date (``2026-10-01``) the range starts after; by default the
                latest tag, or the whole history when there is none.
            until: A commit, tag or date the range ends at (default HEAD).
            limit: The most commits read.

        Returns:
            The entries, newest commit first. ``markdown()`` gives them as Markdown to post.

        Raises:
            konstruct.QueryError: ``since`` or ``until`` is not a commit, tag or date, the project is
                not in a git repository, or ``limit`` is below 1.

        Example::

            notes = project.release_notes('v1.4')
            [(c.commit.author, c.headline(), c.after_english) for c in notes.changes]
            print(notes.markdown())
        """
        from konstruct.analysis.diff import DiffError
        from konstruct.analysis.release_notes import release_notes

        if limit < 1:
            raise query.QueryError('the limit must be at least 1 commit')
        try:
            return release_notes(self.graph, self.root, since=since, until=until, limit=limit)
        except DiffError as error:
            raise query.QueryError(str(error)) from error

    def timeline(
        self,
        since: str | None = None,
        *,
        until: str | None = None,
        paths: Sequence[str] = (),
        limit: int = 50,
    ) -> Timeline:
        """How the business's meaning changed, commit by commit.

        Builds the world (entities, relationships, properties and metrics) at each commit from that
        commit's own files and compares it with the world at the commit before: what was added,
        removed, renamed or changed, a formula or the rows a metric is computed over, required
        filters, trust, and each definition's status, owner and approval date, with the commit's
        author, co-authors and date and in plain English. A commit that changes none of that, such
        as one that only reformats SQL, has no entry. dbt models are rendered with each commit's
        macros and today's manifest; nothing runs dbt or connects to a warehouse. Each commit's
        world is kept in the user's cache directory, so a second call builds only new commits.

        Args:
            since: A commit, tag or date (``2026-10-01``) the range starts after; by default the
                whole history.
            until: A commit, tag or date the range ends at (default HEAD).
            paths: Only commits that changed these files or directories, relative to the project.
            limit: The most commits read, the most recent.

        Returns:
            The entries, oldest first; ``release_notes()`` gives a sentence for each metric change
            and ``markdown()`` the whole as Markdown to post.

        Raises:
            konstruct.QueryError: ``since`` or ``until`` is not a commit, tag or date, the project is
                not in a git repository, or ``limit`` is below 1.

        Example::

            timeline = project.timeline('v1.4')
            [(e.commit.author, [c.headline() for c in e.changes]) for e in timeline.entries]
            timeline.release_notes()
        """
        from konstruct.analysis.diff import DiffError
        from konstruct.analysis.timeline import timeline

        if limit < 1:
            raise query.QueryError('the limit must be at least 1 commit')
        try:
            return timeline(self.root, since=since, until=until, paths=paths, limit=limit, graph=self.graph)
        except DiffError as error:
            raise query.QueryError(str(error)) from error

    def timeline_effect(
        self,
        since: str | None = None,
        *,
        until: str | None = None,
        paths: Sequence[str] = (),
        limit: int = 50,
        warehouse: str | Path | None = None,
        max_rows: int = 1_000_000,
    ) -> Timeline:
        """The timeline, with what each change to a metric's formula or rows does on today's data.

        For each such change, the change in the same commit to one of the metric's columns or
        relations, or to one upstream of them, is run as it was before the commit and as it was
        after on the same data, as :meth:`effect` runs it: read-only in verify's engines, the tables
        it reads copied, nothing written to the warehouse.

        Args:
            since: As for :meth:`timeline`.
            until: As for :meth:`timeline`.
            paths: As for :meth:`timeline`.
            limit: As for :meth:`timeline`.
            warehouse: As for :meth:`verify`.
            max_rows: The most rows copied from any table.

        Returns:
            The timeline, each metric change of formula or rows with its ``effect``, and its release
            notes saying what the change does on today's data.

        Raises:
            konstruct.QueryError: As for :meth:`timeline`, or no warehouse is found.

        Example::

            timeline = project.timeline_effect('v1.4')
            timeline.release_notes()
        """
        from konstruct.analysis.timeline import effects

        result = self.timeline(since, until=until, paths=paths, limit=limit)
        if not any({'formula', 'rows'} & set(c.fields) for _, c in result.changes('metric')):
            return result  # nothing to run, so no warehouse is opened
        target = self._target(warehouse)
        effects(result, self.graph, self.root, target, max_rows=max_rows, ontology=self.ontology())
        result.warehouse = self._shown(target, result.warehouse or '')
        return result

    def effect(
        self,
        since: str | None = None,
        *,
        until: str | None = None,
        warehouse: str | Path | None = None,
        models: Sequence[str] | None = None,
        limit: int = 200,
        max_rows: int = 1_000_000,
    ) -> ReleaseNotes:
        """The release notes, with what each formula and row change does on today's data.

        For each change, the changed model's SQL as it was before the commit and as it was after
        are run on the same data, the warehouse as it is now, so the difference is the definition's
        alone. Runs read-only in verify's engines: each version must be a single query that only
        reads, the tables it reads are copied, and nothing is written to the warehouse.

        Args:
            since: As for :meth:`release_notes`.
            until: As for :meth:`release_notes`.
            warehouse: As for :meth:`verify`.
            models: Only changes to these models or tables, by name or label.
            limit: As for :meth:`release_notes`.
            max_rows: The most rows copied from any table.

        Returns:
            The release notes, each formula and row change with its ``effect``: the rows each version
            returns and, for the changed column (or for a change to the rows, each column), its
            sum in each and, with a key, the rows whose value changed. A version whose templating
            cannot be rendered as it would be run is not run, and its effect says why.

        Raises:
            konstruct.QueryError: As for :meth:`release_notes`, or no warehouse is found.

        Example::

            notes = project.effect('2026-10-01')
            [(c.headline(), c.effect.summary()) for c in notes.changes if c.effect]
        """
        from konstruct.analysis.effect import effects, runnable

        notes = self.release_notes(since, until=until, limit=limit)
        if models:
            notes.changes = [
                c
                for c in notes.changes
                if c.kind == 'term'
                or any(m in (c.relation, (c.relation or '').rsplit('.', 1)[-1]) for m in models)
            ]
        if not runnable(notes):
            return notes  # nothing to run, so no warehouse is opened
        target = self._target(warehouse)
        effects(self.graph, self.root, notes, target, max_rows=max_rows, ontology=self.ontology())
        notes.warehouse = self._shown(target, notes.warehouse or '')
        return notes

    def laws(
        self,
        *,
        confirm: bool = False,
        warehouse: str | Path | None = None,
        tolerance: float | None = None,
        max_rows: int = 10000,
        write: bool = True,
    ) -> Laws:
        """The data laws the lineage implies: equalities between totals that the data must obey,
        proposed from each model's compiled SQL and, with ``confirm``, checked against the data.

        Where a model sums or maps an input through joins that can neither repeat nor drop a row
        (a uniqueness test, or a GROUP BY in the same SQL, covers the key joined to), the total
        of its output equals the total of its input under the same filters and factors, followed
        across models for as long as each keeps the total: a conservation law, a count law for
        row counts and COUNT columns, and an additivity law for each aggregate measure. Confirming
        compares the totals per day, read-only, in verify's engines, and probes each measure's
        additivity on a sample of its model's input.

        Args:
            confirm: Check the laws against the warehouse, read-only. Without it, nothing is run.
            warehouse: As for :meth:`verify`.
            tolerance: The relative tolerance of a floating-point total, against the day's sum of
                magnitudes (default :data:`konstruct.analysis.laws.TOLERANCE`). Integer and decimal
                totals are compared exactly.
            max_rows: The most rows of each input the additivity probes copy.
            write: With ``confirm``, write ``laws.json``, which :meth:`gate` reads: a law that held
                on every day and that a change no longer satisfies fails the gate. Laws that were
                only proposed are never written, so they cannot replace the ones checked.

        Returns:
            Every law with its status, and the measures that have none with the reason.

        Raises:
            konstruct.QueryError: ``confirm`` and no warehouse was found.

        Example::

            laws = project.laws(confirm=True)
            print(laws.summary())
            for law in laws.laws:
                if law.status == 'broken':
                    print(law.statement, law.broken_at, law.failures[:1])
        """
        from konstruct.analysis.laws import FILE_NAME, TOLERANCE, propose
        from konstruct.analysis.laws import confirm as check_laws

        graph = self.graph
        result = propose(graph, self.root)
        if confirm:
            target = self._target(warehouse)
            limit = TOLERANCE if tolerance is None else tolerance
            result = check_laws(graph, self.root, target, result, tolerance=limit, max_rows=max_rows)
            result.warehouse = self._shown(target, result.warehouse or '')
        if write and confirm:
            result.write(self.out_dir / FILE_NAME)
        return result

    def lock(
        self, reads: Sequence[str] | None = None, *, update: bool | Sequence[str] = False, write: bool = True
    ) -> LockResult:
        """Pin, in ``konstruct.lock``, what each upstream column this project reads means: a
        fingerprint of its formula composed down to source columns, the row conditions of every
        relation on the way, its sources, its type and the business terms bound to it.

        An upstream column is one the project reads and does not build itself: from another
        repository listed in ``repositories``, or a table in a shared warehouse. Commit the file,
        and :meth:`check_lock` (``konstruct lock --check``) fails when one of them comes to mean
        something else. Formatting, renamed CTEs, passthrough models and a filter moved upstream
        are not changes.

        Args:
            reads: What to pin: columns, relations, exposures or terms. By default, what the
                lockfile names already, or every upstream column the project's models and exposures
                read.
            update: Accept every change to a pinned column (``True``), or the changes to these
                columns. Otherwise a pinned column keeps its pin, as a package lockfile keeps its
                versions, and only what fails no check (an approval date, a verification) is
                brought up to date.
            write: Write ``konstruct.lock`` at the project's root.

        Returns:
            The pins, with the columns added, accepted, removed and kept.

        Raises:
            konstruct.QueryError: Nothing to pin, a name matches nothing, or the lockfile cannot
                be read.

        Example::

            project.lock()  # every upstream column the project reads
            project.lock(update=['main.ltv.total'])  # accept a reviewed change
        """
        from konstruct.analysis.lock import lock

        accept: bool | list[str] = update if isinstance(update, bool) else list(update)
        return lock(
            self.graph, self.root, list(reads) if reads is not None else None, update=accept, write=write
        )

    def check_lock(self, *, history: bool = True) -> LockCheck:
        """Whether every column ``konstruct.lock`` pins still means what was locked.

        Fails on a pinned column whose composed formula, row conditions, sources or type changed,
        that is no longer built, or whose approved business term was reworded. Each change says
        what changed (the locked and current formula side by side), who changed it (from git
        history), which of this project's columns read it, and how to accept it or keep the
        locked meaning.

        Args:
            history: Read git history to say who made each change.

        Returns:
            ``passed``, and each change with what it affects.

        Raises:
            konstruct.QueryError: There is no lockfile, or it cannot be read.

        Example::

            result = project.check_lock()
            if not result.passed:
                for change in result.changes:
                    print(change.column, change.reasons, change.accept)
        """
        from konstruct.analysis.lock import check

        return check(self.graph, self.root, history=history)

    def _laws_dir(self) -> Path:
        """The output directory whose laws.json the gate judges a change against."""
        return self.out_dir

    def twin(
        self,
        *,
        targets: Sequence[str] = (),
        out: str | Path | None = None,
        fmt: str = 'duckdb',
        rows: int = 1000,
        row_counts: Mapping[str, int] | None = None,
        seed: int = 1,
        run: bool = False,
        tolerance: float = 0.005,
        like_warehouse: bool | str | Path = False,
        epsilon: float | None = None,
        clips: Mapping[str, float] | None = None,
        start: str = '2024-01-01',
        days: int = 366,
        overwrite: bool = False,
        progress: Callable[[str], None] | None = None,
    ) -> Twin:
        """Make a synthetic twin of the raw data the project reads.

        Every source table the graph shows (dbt seeds and sources, tables a SQL file, a DAG or a
        job reads) is drawn with its keys, foreign keys, categories, numbers and dates, and written
        to a new DuckDB file or to Parquet files. With ``targets``, the numbers the project's own
        SQL makes of the twin are solved to come out at the values asked for. No row of any
        source is copied, and a column marked sensitive is never read, even for its categories.
        With ``like_warehouse`` only aggregates are read: exact ones, where an aggregate over a
        group of one is that row, unless ``epsilon`` adds noise.

        Args:
            targets: ``relation.column=value`` (summed, or counted when the column is not a
                number), ``relation=value`` (rows), or ``avg(...)``, ``count(...)``, ``distinct(...)``.
                With ``like_warehouse``, a target without a value is read from the warehouse.
            out: The DuckDB file, or the directory of Parquet files; by default under the output
                directory (``twin/twin.duckdb``).
            fmt: ``duckdb`` or ``parquet``.
            rows: Rows of a table that refers to no other; a table that does has twice the rows
                of the largest it refers to, unless ``row_counts`` names it.
            row_counts: Rows of the tables named, by table name.
            seed: The same seed gives the same twin.
            run: Also build the project's models over the twin, run its dbt tests and check its
                data laws on them.
            tolerance: How near a target counts as reached, as a share of it.
            like_warehouse: Read the aggregates (counts, sums, category shares; no row is selected) of the
                DuckDB or Postgres warehouse the build read, or the one given.
            epsilon: With ``like_warehouse``, the differential privacy budget this run spends on the
                aggregates, where a neighbouring table has one row more or fewer.
            clips: The largest value a row may hold in a column, by ``table.column``, for the sums
                read under ``epsilon``.
            start: The first day of the period dates fall in.
            days: Its length.
            overwrite: Replace an earlier twin at ``out``.
            progress: Called with a line on each step.

        Returns:
            The twin: each target against what the models made, each check, the row counts.

        Raises:
            konstruct.QueryError: A target names nothing, no source table is read, or ``out`` exists.

        Example::

            twin = project.twin(targets=['orders.amount=125000'], run=True)
            [(t.label, t.requested, t.achieved) for t in twin.targets]
        """
        from konstruct.analysis.sensitivity import sensitive_columns
        from konstruct.analysis.twin import PILOT_MEMORY, make_twin
        from konstruct.analysis.verify import engine_for

        engine = None
        if like_warehouse:
            target = self._target(None if like_warehouse is True else like_warehouse)
            engine = engine_for(target, memory_limit=PILOT_MEMORY)
        destination = (
            Path(out) if out else self.out_dir / 'twin' / ('twin.duckdb' if fmt == 'duckdb' else 'parquet')
        )
        try:
            return make_twin(
                self.graph,
                self.root,
                self.ontology(),
                destination,
                sensitive=sensitive_columns(self.graph, self._sensitivity_settings()),
                targets=targets,
                rows=rows,
                row_overrides=row_counts,
                seed=seed,
                start=start,
                days=days,
                fmt=fmt,
                tolerance=tolerance,
                run=run,
                overwrite=overwrite,
                progress=progress,
                warehouse=engine,
                epsilon=epsilon,
                clips=clips,
            )
        finally:
            if engine is not None:
                engine.close()

    def simulate(
        self,
        intervention: str,
        *,
        twin: str | Path | None = None,
        metrics: Sequence[str] = (),
        runs: int = 5,
        targets: Sequence[str] = (),
        out: str | Path | None = None,
        seed: int = 1,
        rows: int = 1000,
        row_counts: Mapping[str, int] | None = None,
        like_warehouse: bool | str | Path = False,
        epsilon: float | None = None,
        clips: Mapping[str, float] | None = None,
        tolerance: float = 0.005,
        start: str = '2024-01-01',
        days: int = 366,
        seconds: float | None = None,
        progress: Callable[[str], None] | None = None,
    ) -> Simulation:
        """Run a business decision through the project's own models, on a synthetic twin.

        The decision is a change to the raw data, written in a small grammar and applied to the
        twin exactly or refused: ``raw.orders.amount *= 1.05 where status = 'completed'`` (a price
        rise), ``drop 10% of raw.customers where segment = 'smb'`` (churn, which takes the rows that
        refer to them too), ``raw.payments.payment_method: 'coupon' -> 'credit_card' for 30%`` (a
        mix shift), ``shift raw.orders.order_date +7 days`` (a delay) and ``add 20% rows to
        raw.orders like status = 'completed'`` (growth); several may be joined with ``;``. The
        project's SQL, dbt, Airflow or plain, runs over each of ``runs`` independent twins before
        and after the change, in a locked DuckDB that can read nothing but the twin, and no user
        code runs. Each metric is reported with its value before and after, the change and an
        interval across the runs, the path through the code that carries the change, and, for those
        that did not move, why; effects that came through filters and rows rather than through the
        changed column's arithmetic are ranked, and a metric that moved with no lineage path, or a
        formula that reads the column through nothing that could hide the change and did not move,
        is a lineage finding.

        Args:
            intervention: The change, in the grammar above.
            twin: A twin made earlier by ``twin`` (or by an earlier simulation) to use, instead of
                making one.
            metrics: The metrics to report (``orders.amount``, ``avg(orders.amount)``,
                ``customers`` for rows); by default every number the project makes that is not a key.
            runs: Independent twins to run on, 1 to 50.
            targets: With no ``twin``, the targets the twin is calibrated to, as in :meth:`twin`.
            out: The simulation's own directory (default ``simulate`` in the output directory).
            seed: The seed of the first twin, 0 to 2**62; run ``n`` uses ``seed + n``.
            rows: Rows of a table that refers to no other, for a twin made here.
            row_counts: Rows of the tables named.
            like_warehouse: Shape the twin by aggregates of the warehouse, as in :meth:`twin`.
            epsilon: With ``like_warehouse``, the privacy budget the aggregates spend.
            clips: With ``epsilon``, the largest value a row holds in a column.
            tolerance: How near a target counts as reached.
            start: The first day dates fall in.
            days: The length of that period in days.
            seconds: The longest the whole simulation may take (default 1800).
            progress: Called with a line on each step.

        Returns:
            The simulation: each metric, the second-order effects, what did not move and why, and
            the lineage findings.

        Raises:
            konstruct.QueryError: The intervention is not the grammar or cannot be applied exactly,
                a name resolves to nothing, or ``out`` is not a simulation's own directory.

        Example::

            result = project.simulate("raw.orders.amount *= 1.05 where status = 'completed'")
            [(m.label, m.relative) for m in result.second_order]
        """
        from konstruct.analysis.sensitivity import sensitive_columns
        from konstruct.analysis.simulate import simulate
        from konstruct.analysis.verify import engine_for

        if twin is not None and (rows != 1000 or row_counts or targets or like_warehouse):
            raise query.QueryError(
                'a twin made earlier is used as it is: rows, row_counts, targets and like_warehouse shape '
                'a new one, and are not given with twin'
            )
        engine = None
        if like_warehouse and twin is None:
            engine = engine_for(self._target(None if like_warehouse is True else like_warehouse))
        destination = Path(out) if out else self.out_dir / 'simulate'
        try:
            return simulate(
                self.graph,
                self.root,
                self.ontology(),
                intervention,
                destination,
                twin=Path(twin) if twin else None,
                metrics=metrics,
                runs=runs,
                seed=seed,
                progress=progress,
                sensitive=sensitive_columns(self.graph, self._sensitivity_settings()),
                targets=targets,
                rows=rows,
                row_overrides=row_counts,
                tolerance=tolerance,
                start=start,
                days=days,
                warehouse=engine,
                epsilon=epsilon,
                clips=clips,
                overwrite=True,
                **({} if seconds is None else {'seconds': seconds}),
            )
        finally:
            if engine is not None:
                engine.close()

    def heal(
        self,
        change: str,
        *,
        runs: int = 3,
        seed: int = 1,
        rows: int = 300,
        out: str | Path | None = None,
        seconds: float | None = None,
        progress: Callable[[str], None] | None = None,
    ) -> Heal:
        """Rewrite the SQL that reads a source table whose shape changed, and prove nothing moved.

        The change is written in a small grammar: ``rename raw.orders.amount to total``,
        ``raw.orders.amount = amount_cents / 100`` (the column is replaced by others),
        ``move raw.orders.email to raw.customers.email via customer_id`` (the column moved to a
        table the rows join) and ``recode raw.orders.status 'completed' -> 'done'``; several may
        be joined with ``;``. The graph says which models, SQL files and Airflow SQL tasks read the
        columns, and their files are rewritten so that every relation keeps its columns and what
        they hold. The rewrite is then proved: the old project runs over synthetic twins of the old
        shape and the healed project over the same twins in the new shape, in a locked DuckDB that
        can read nothing but the twin, and every output column of every relation the project builds
        is compared, row for row, on each of ``runs`` independent twins, under the assumptions the
        receipt lists (what each twin is made to satisfy, such as a new value that no row held
        before). A patch (``heal.patch``)
        and the proof (``heal.json``) are written to ``out``, the patch holding only what the proof
        cleared; what could not be rewritten, or was not cleared, is reported with why, and never
        patched. Nothing outside ``out`` is written, and no user code runs.

        Args:
            change: The change, in the grammar above.
            runs: Independent twins to prove it on, 1 to 20.
            seed: The seed of the first twin; run ``n`` uses ``seed + n``.
            rows: Rows of a table that refers to no other, in each twin.
            out: The heal's own directory (default ``heal`` in the output directory).
            seconds: The longest the whole heal may take (default 1800).
            progress: Called with a line on each step.

        Returns:
            The heal: the relations healed and proved, those that could not be, the unified diff
            and the proof.

        Raises:
            konstruct.QueryError: The change is not the grammar, names something that is not a
                column of a source table, cannot be shown on a twin, ``out`` is not a heal's own
                directory, or inputs changed since the graph was built.

        Example::

            result = project.heal("rename raw.orders.amount to total")
            result.proved, [r.relation for r in result.unhealed]
        """
        from konstruct.analysis.heal import heal
        from konstruct.analysis.sensitivity import sensitive_columns

        changed = self.changed_inputs()
        if changed:
            # The graph says which relations read a column and what a table holds: a heal over one
            # built from other files would rewrite and prove something the project no longer is.
            more = f' and {len(changed) - 1} more' if len(changed) > 1 else ''
            raise query.QueryError(
                f'the graph is out of date: {changed[0]}{more} changed since it was built; '
                'run `konstruct build` first'
            )
        return heal(
            self.graph,
            self.root,
            self.ontology(),
            change,
            Path(out) if out else self.out_dir / 'heal',
            runs=runs,
            seed=seed,
            rows=rows,
            sensitive=sensitive_columns(self.graph, self._sensitivity_settings()),
            progress=progress,
            **({} if seconds is None else {'seconds': seconds}),
        )

    def _target(self, warehouse: str | Path | None) -> str | Engine:
        """The warehouse verify's modes run in: a named remote one sampled, a DuckDB file or
        Postgres URL as given, or else the one the build read."""
        from konstruct.analysis.verify import REMOTE

        if warehouse is not None and str(warehouse).lower() in REMOTE:
            return self._remote_engine(str(warehouse).lower())
        if warehouse:
            return str(warehouse)
        return self._verification_warehouse()

    def _definition_at(self, metric: str, ref: str) -> str:
        """The SQL of the model that computes ``metric`` as its file is at the commit ``ref``."""
        from konstruct.analysis.diff import DiffError
        from konstruct.analysis.effect import definition_at
        from konstruct.analysis.query import QueryError, resolve_one

        node = resolve_one(self.graph, metric)
        owner = self.graph.parent_of(node)
        if owner is None:
            raise QueryError(f'{self.graph.label(node)} is not a column of a relation')
        try:
            return definition_at(self.graph, self.root, owner, ref)
        except (LookupError, DiffError) as error:
            raise QueryError(f'cannot read {self.graph.label(owner)} at {ref}: {error}') from error

    def _seeded(self, warehouse: str | Path | None) -> str | Engine:
        """:meth:`_target`, with each dbt seed a DuckDB warehouse lacks read from its CSV file, and
        with the seeds alone when no warehouse was found: a project whose seeds are its sources can
        be checked before anything is built."""
        from konstruct.analysis.conflict_data import SEED_MEMORY, SeedEngine, remote
        from konstruct.analysis.seedfiles import seed_files

        seeds = seed_files(self.graph, self.root)
        try:
            target = self._target(warehouse)
        except query.QueryError:
            if warehouse is not None or not seeds:
                raise
            return SeedEngine(None, self.root, seeds, memory_limit=SEED_MEMORY)
        if not seeds or not isinstance(target, str) or remote(target):
            return target
        path = Path(target)
        found = path if warehouse is not None or path.exists() else None
        return SeedEngine(found, self.root, seeds, memory_limit=SEED_MEMORY)

    def _shown(self, target: str | Engine, label: str) -> str:
        """A DuckDB file inside the project, named relative to it."""
        if isinstance(target, str) and not label.startswith('postgres'):
            path = Path(target).resolve()
            # The project's own directory first: a graph copied with its project keeps the old root.
            for base in (self.path, self.root.resolve()):
                if path.is_relative_to(base):
                    return str(path.relative_to(base))
        return label

    def _remote_engine(self, kind: str) -> Engine:
        """A sampled engine for the configured Snowflake, BigQuery, Databricks or Trino warehouse."""
        from konstruct.analysis.verify import sampled_engine
        from konstruct.engine.config import UntrustedConfig, dbt_projects, discover_warehouses

        config = self.config()
        for warehouse in discover_warehouses(config, dbt_projects(config)):
            if warehouse.type == kind:
                try:
                    return sampled_engine(warehouse.connector(config.root), self.graph)
                except UntrustedConfig as error:
                    raise query.QueryError(f'cannot verify against {kind}: {error}') from error
                except Exception as error:  # a missing extra or a refused connection
                    raise query.QueryError(f'cannot connect to {kind}: {error}') from error
        raise query.QueryError(f'no {kind} warehouse is configured')

    def _verification_warehouse(self) -> str:
        """The DuckDB file the build read, or else the Postgres warehouse it read.

        graph.json only says which DuckDB file the build read; the file is opened only when the
        configuration, with trust as it is recorded now, still allows it, since a graph.json can
        be committed to the repository.
        """
        from konstruct.engine.config import UntrustedConfig, dbt_projects, discover_warehouses
        from konstruct.inputs.warehouse import DuckDBConnector, PostgresConnector

        config = self.config()
        warehouses = discover_warehouses(config, dbt_projects(config))
        refused: list[str] = []
        allowed: set[Path] = set()
        for warehouse in warehouses:
            if warehouse.type == 'duckdb':
                try:
                    connector = warehouse.connector(config.root)
                except UntrustedConfig as error:
                    refused.append(str(error))
                    continue
                if isinstance(connector, DuckDBConnector):
                    allowed.add(connector.path.resolve())
        for source in self.graph.meta.get('sources', []):
            # A source the build read has no status; 'skipped' and 'failed' were not read.
            if source.get('input') == 'duckdb' and 'status' not in source and 'repository' not in source:
                path = Path(str(source['name']).removeprefix('duckdb ').strip())
                path = (path if path.is_absolute() else config.root / path).resolve()
                if path in allowed:
                    return str(path)
        read = {
            source['name']
            for source in self.graph.meta.get('sources', [])
            if source.get('input') in ('postgres', 'postgresql')
            and 'status' not in source
            and 'repository' not in source
        }
        for warehouse in warehouses:
            # As for DuckDB, only a connection the last build read, still allowed now.
            if warehouse.type in ('postgres', 'postgresql'):
                try:
                    connector = warehouse.connector(config.root)
                except UntrustedConfig as error:
                    refused.append(str(error))
                    continue
                if isinstance(connector, PostgresConnector) and warehouse.describe(config.root) in read:
                    return connector.dsn
        reason = f' ({"; ".join(refused)})' if refused else ''
        raise query.QueryError(
            'verification needs the models built in a DuckDB file or a Postgres database; none was '
            f'found{reason} (pass --warehouse PATH or a postgresql:// URL, or --warehouse snowflake, '
            'bigquery, databricks or trino to check a sample of that warehouse)'
        )

    def diff(self, base: str | None = None, head: str | None = None) -> Diff:
        """What a change does to the data stack, column by column.

        Compares each changed dbt model, SQL file, DAG, dbt YAML file and definitions file
        between ``base`` and ``head``, and each dbt model whose rendered SQL a changed macro or
        project setting alters. Each side is rendered with its own commit's macros and read against
        the columns of its own models upstream. Columns are compared by their canonical
        expressions, so formatting and renamed CTEs do not count as changes. A removed column that
        something downstream still reads is a breaking change.

        Args:
            base: The commit to compare with. By default, the merge base with ``main``.
            head: The commit to compare. By default, the working tree.

        Returns:
            The changes, with ``breaking``, the downstream impact of each, and a column-aware
            ``dbt build --select`` in ``selection``.

        Raises:
            konstruct.analysis.diff.DiffError: The project is not in a git repository, or a commit is
                unknown.

        Example::

            change = project.diff(base='origin/main')
            for relation, column in change.breaking:
                print(relation, column.column, column.breaks)
            print(change.selection.command())
        """
        from konstruct.analysis.diff import diff

        return diff(self.graph, self.root, base=base, head=head)

    def review(self, base: str | None = None, head: str | None = None) -> Review:
        """What a change does to the meaning of the business's numbers, for a pull request.

        Builds the world (see :meth:`timeline`) at ``base`` and at ``head`` from each commit's own
        files and keeps each metric or business term whose meaning changed: its composed formula,
        the rows it is computed over, its required filters, definition, grain, columns, unit or
        currency. Each comes with the change in plain English and as SQL, its written definition
        and whether the change departs from an approved one, the dashboards and other exposures
        downstream of what the change alters that read it, and where its data effect would be
        measured. They are ranked by consequence. The column-level :meth:`diff` and its breaking
        changes come with it. Reads git, the files and the graph, and runs no SQL; see
        :meth:`review_effect` for the data effect.

        Args:
            base: The commit to compare with. By default, the merge base with ``main``.
            head: The commit to compare. By default, the working tree, whose meaning is read at
                HEAD.

        Returns:
            The review. ``markdown()`` gives the pull request comment: one line when no number
            changes meaning and nothing breaks.

        Raises:
            konstruct.analysis.diff.DiffError: The project is not in a git repository, a commit is
                unknown, or the project at either could not be built.

        Example::

            result = project.review(base='origin/main')
            [(c.name, c.what(), c.departs) for c in result.changes]
            print(result.markdown())
        """
        from konstruct.analysis.review import review

        return review(self.graph, self.root, base=base, head=head)

    def review_effect(
        self,
        base: str | None = None,
        *,
        head: str | None = None,
        warehouse: str | Path | None = None,
        seeds: bool = False,
        synthesise: bool = False,
        max_rows: int = 1_000_000,
    ) -> Review:
        """The review, with what each change of meaning does on the data.

        For each change, the relation it is measured at (the metric's own column where the change
        alters its relation, else the nearest altered relation upstream) is run as its file is at
        ``base`` and at ``head`` on the same data, as :meth:`effect` runs a commit: read-only in
        verify's engines, the tables it reads copied, nothing written to the warehouse. The effect
        gives the rows each side returns, the rows and keys that change, the total of the measured
        column before and after, and one example row; the changes are ranked again with it.

        Args:
            base: As for :meth:`review`.
            head: As for :meth:`review`.
            warehouse: As for :meth:`verify`.
            seeds: Run on a DuckDB file made in a temporary directory from the project's dbt seeds,
                with every dbt model built on them from its files as they are now, instead of a
                warehouse: no connection and no secret is needed.
            synthesise: Make the data instead (:mod:`konstruct.analysis.synthesis`): for each
                column of each dbt model the change alters, and of each model a number is measured
                at, prove that it cannot change, or find the smallest source rows on which the base
                and the head give different values, or say that the search found no difference;
                ``Review.examples`` holds the verdicts. No warehouse, seed or secret is read.
            max_rows: The most rows copied from any table, or with ``seeds``, compared of any
                model.

        Raises:
            konstruct.QueryError: Both ``warehouse`` and ``seeds`` are given, or no warehouse is
                found. With ``seeds`` and no dbt seed in the project, the review comes back without
                the data effect and its notes say why.
            konstruct.analysis.diff.DiffError: As for :meth:`review`.

        Example::

            result = project.review_effect('origin/main', seeds=True)
            [(c.name, c.effect.summary()) for c in result.changes if c.effect]
        """
        import tempfile

        from konstruct.analysis.review import effects, seed_effects

        if seeds and warehouse:
            raise query.QueryError('give a warehouse or the seeds, not both')
        if synthesise and (seeds or warehouse):
            raise query.QueryError('give a warehouse, the seeds or synthesise, one of them')
        result = self.review(base, head)
        if synthesise:
            from konstruct.analysis.review import synthesised

            return synthesised(result, self.graph, self.root, ontology=self.ontology())
        if not any(c.target is not None or c.column_id is not None for c in result.changes):
            return result  # nothing to run, so no warehouse is opened
        if not seeds:
            target = self._target(warehouse)
            effects(result, self.graph, self.root, target, max_rows=max_rows, ontology=self.ontology())
            result.warehouse = self._shown(target, result.warehouse or '')
            return result
        with tempfile.TemporaryDirectory(prefix='konstruct-seeds-') as directory:
            try:
                seed_effects(
                    result,
                    self.graph,
                    self.root,
                    Path(directory),
                    ontology=self.ontology(),
                    max_rows=max_rows,
                )
            except LookupError as error:
                # No seeds is no data, as with no warehouse: the review says what to run instead.
                result.command = f'konstruct verify --effect --base {result.base} --warehouse FILE'
                result.notes.append(f'{error}, so the data effect was not worked out')
        return result

    def gate(
        self,
        base: str | None = None,
        *,
        update: bool = True,
        run_dbt: bool | None = None,
        warehouses: bool = True,
        vars: Mapping[str, Any] | None = None,
        measure_conflicts_only: bool = False,
        only_new: bool = False,
        name_only_listed: bool = False,
    ) -> Gate:
        """The check a change must pass before it is proposed.

        Brings the graph up to date with the working tree, compares with ``base`` as
        :meth:`diff` does, and reports what stops the change: a removed column something still
        reads, an approved term whose meaning changes (in definitions.yml or through a column it
        names), a column the change alters that computes a business idea differently from
        another (as :meth:`conflicts` finds), a data law in ``laws.json`` that held on all the
        data and that the changed SQL no longer gives (see :meth:`laws`), a column the change alters
        that a repository in ``repositories`` pins in its ``konstruct.lock`` (see :meth:`lock`),
        sensitive data the change moves into a model or exposure not marked to hold it, a masked
        column it copies in clear and a sensitivity mark it takes away (as :meth:`sensitivity`
        finds, with the stricter of the base's and the working tree's ``[sensitivity]`` settings,
        and no mark the change itself adds counting as marking what it alters to hold the data),
        and the findings of the gate checks of the plugins the project enables. The plugins enabled at ``base`` run as well as those enabled now,
        in the update and in the checks, so a change cannot turn off a plugin that judges it.
        Each finding says what to do about it.

        Args:
            base: The commit to compare with. By default, the merge base with ``main``.
            update: Bring the graph up to date first. ``False`` uses it as it is, as when it was
                just built.
            run_dbt: For that build, as for :meth:`build`.
            warehouses: For that build, as for :meth:`build`.
            vars: For that build, as for :meth:`build`; the base is read with the same vars.
            measure_conflicts_only: Report as a conflicting definition only a measure conflict
                (see :meth:`conflicts`), not a pair of columns that share only a name or that are
                one measure at another grain, which the gate otherwise reports too.
            only_new: Stop the change only on what it brings: a conflicting definition the base,
                built from its files, has as well, between the same two columns, is kept in
                ``existing`` and does not fail the gate, as the GitHub Action does with
                ``gate-only-new``.
            name_only_listed: Do not stop the change on a conflicting definition between columns
                that share only a name, unless both sum or average an amount: it is kept in
                ``name_only``, as the GitHub Action does with ``gate-name-only-listed``.

        Example::

            result = project.gate()
            if not result.passed:
                for finding in result.findings:
                    print(finding.rule, finding.message, finding.fix)
        """
        from konstruct.analysis.gate import gate, recorded_conform
        from konstruct.analysis.laws import recorded
        from konstruct.engine.config import plugins_at
        from konstruct.plugins.registry import Plugins

        # The plugins the base enables run too, its inputs in the update and its checks in the
        # gate: a change that takes a plugin out of konstruct.toml is still judged by it.
        config = self.config()
        head = config.plugins
        config.plugins = list(dict.fromkeys([*head, *plugins_at(self.root, base)]))
        if update:
            # A build from files alone keeps the warehouse tags the last build read.
            self.build(update=True, run_dbt=run_dbt, warehouses=warehouses, config=config, vars=vars)
        checks = self.plugins() if config.plugins == head else Plugins.for_config(config)
        laws, laws_from = recorded(self.root, self._laws_dir(), base)
        return gate(
            self.graph,
            self.diff(base=base),
            plugins=checks,
            laws=laws,
            laws_from=laws_from,
            root=self.root,
            conform=recorded_conform(self.root, self.out_dir, base),
            measure_conflicts_only=measure_conflicts_only,
            only_new=only_new,
            name_only_listed=name_only_listed,
        )

    def query(self, question: str, depth: int = 1) -> query.QueryResult:
        """Answer a question in words with the nodes it is about and their connections.

        Ranks nodes by the question's words (there is no language model), returns the best
        matches with the edges around them, leads with the definitions of any business terms
        matched, and adds impact or lineage when the question asks what breaks or where
        something comes from.

        Args:
            question: The question, such as ``what breaks if stg_payments.amount changes``.
            depth: How many steps of connections around each match to include.

        Example::

            answer = project.query('what is lifetime value')
            answer.definitions[0].definition
        """
        return query.query(self.graph, question, depth=depth)

    def ask(
        self,
        question: str,
        *,
        client: Client | None = None,
        model: str | None = None,
        effort: str | None = None,
        limits: Limits | None = None,
        warehouse: str | Path | None = None,
        fallback: bool = True,
        out: str | Path | None = None,
    ) -> Answer:
        """Answer a question about the data with Claude, every number in the answer computed by
        Konstruct.

        The model investigates with Konstruct's tools and computes numbers only by queries
        Konstruct checks against the governed definitions (as :meth:`check_sql` does) and runs
        read-only; its answer cites them as references (``{{r1.revenue}}``), which Konstruct
        renders. The answer guard refuses every other number, and a refused answer goes back to
        the model for a bounded number of rounds. Needs the ``ai`` extra
        (``pip install 'konstruct[ai]'``) and credentials for the Claude API, unless ``client``
        is given.

        Args:
            question: The question, such as ``what was revenue in March?``.
            client: What sends each request (:class:`konstruct.interfaces.claude.Client`); by
                default the Anthropic SDK.
            model: The model, ``claude-opus-5-5`` by default.
            effort: ``low``, ``medium``, ``high`` (the default), ``xhigh`` or ``max``.
            limits: Requests, tool calls, tokens, time and repair rounds
                (:class:`konstruct.interfaces.claude.Limits`).
            warehouse: A DuckDB file or Postgres URL to read instead of the one the build read.
            fallback: Let the API answer a request the model declines with its fallback model.
            out: Where ask.json is written; the output directory by default.

        Example::

            answer = project.ask('What was revenue in March?')
            print(answer.text())
            answer.verified
        """
        from konstruct.interfaces.ask import ask
        from konstruct.interfaces.claude import DEFAULT_EFFORT, DEFAULT_MODEL

        return ask(
            self,
            question,
            client=client,
            model=model or DEFAULT_MODEL,
            effort=effort or DEFAULT_EFFORT,
            limits=limits,
            warehouse=warehouse,
            fallback=fallback,
            out=Path(out) if out is not None else None,
        )

    def agent(
        self,
        task: str,
        *,
        client: Client | None = None,
        model: str | None = None,
        effort: str | None = None,
        limits: Limits | None = None,
        fallback: bool = True,
        out: str | Path | None = None,
        intend: Sequence[str] = (),
    ) -> Change:
        """Make a change to the project with Claude, in a copy, and keep it only if Konstruct
        verifies it.

        The model edits the project's SQL, its YAML files of models and governed definitions, and
        LookML in a private copy; no other file. Konstruct then builds the copy, runs :meth:`gate`
        against the project as it was, checks the SQL of every relation the change alters, and
        proves every governed metric not named in ``intend`` unchanged, by the formula identity
        test or on the data. Only ``intend`` says which metrics the change may move; the model
        cannot add to it. A change that fails goes back to the model for a bounded number of
        rounds. The project's files are never written:
        :meth:`konstruct.interfaces.agent.Change.apply` writes a change that passed. Needs the
        ``ai`` extra and credentials, unless ``client`` is given.

        Example::

            change = project.agent(
                'Count only settled payments in order amount', intend=['Order amount']
            )
            if change.passed:
                print(change.patch)
        """
        from konstruct.interfaces.agent import agent
        from konstruct.interfaces.claude import DEFAULT_EFFORT, DEFAULT_MODEL

        return agent(
            self,
            task,
            client=client,
            model=model or DEFAULT_MODEL,
            effort=effort or DEFAULT_EFFORT,
            limits=limits,
            fallback=fallback,
            out=Path(out) if out is not None else None,
            intend=intend,
        )

    def crew_ask(
        self,
        question: str,
        *,
        client: Client | None = None,
        model: str | None = None,
        effort: str | None = None,
        budget: Budget | None = None,
        warehouse: str | Path | None = None,
        fallback: bool = True,
        out: str | Path | None = None,
        intend: Sequence[str] = (),
    ) -> CrewRun:
        """Run the crew, a team of Claude agents, on a question about the data, and write its
        briefing.

        The Lead plans and hands tasks to the Analyst (who investigates and follows lineage to the
        cause), the Engineer (who proposes a change in a private copy, which must pass the gate) and
        the Steward (who checks the governed definitions for drift). Every number is computed by
        Konstruct, as :meth:`ask` computes it, and every claim is checked by the Auditor: its
        numbers with the answer guard, the results it cites with check_sql, the names it gives with
        the graph, then on its merits by the model; a claim it cannot verify is struck. The crew's
        memory is compared with the graph first, and an item whose pinned facts changed is shown as
        stale, with the change, never as a fact. Writes ``briefing.md``, ``briefing.html`` and
        ``crew.json`` (and a proposed change as ``change.patch`` and ``pr.md``) to
        ``konstruct-out/crew/``. Needs the ``ai`` extra and credentials, unless ``client`` is given.

        Args:
            question: The question, such as ``why did revenue fall in March?``.
            client: What sends each request; by default the Anthropic SDK.
            model: The model, ``claude-opus-5-5`` by default.
            effort: ``low``, ``medium``, ``high`` (the default), ``xhigh`` or ``max``.
            budget: Requests, tool calls, tokens, dollars, time, files written, delegations and
                repair rounds for the whole run (:class:`konstruct.interfaces.crew_bus.Budget`).
            warehouse: A DuckDB file or Postgres URL to read instead of the one the build read.
            fallback: Let the API answer a request the model declines with its fallback model.
            out: Where the briefing and crew.json are written; ``konstruct-out/crew/`` by default.
            intend: The governed metrics a change the Engineer proposes may move, as for
                :meth:`agent`; the gate refuses a change that moves any other.

        Example::

            run = project.crew_ask('Why did revenue fall in March?')
            print(run.text())
            [c.text for c in run.struck]
        """
        from konstruct.interfaces.claude import DEFAULT_EFFORT, DEFAULT_MODEL
        from konstruct.interfaces.crew import crew_ask

        return crew_ask(
            self,
            question,
            client=client,
            model=model or DEFAULT_MODEL,
            effort=effort or DEFAULT_EFFORT,
            budget=budget,
            warehouse=warehouse,
            fallback=fallback,
            out=Path(out) if out is not None else None,
            intend=intend,
        )

    def crew_watch(
        self,
        *,
        client: Client | None = None,
        model: str | None = None,
        effort: str | None = None,
        budget: Budget | None = None,
        warehouse: str | Path | None = None,
        fallback: bool = True,
        once: bool = False,
        interval: float = 300.0,
        max_events: int = 10,
        progress: Callable[[str], None] | None = None,
    ) -> Watch:
        """Watch the project and wake the crew on what Konstruct detects: a new commit, a build that
        changes a column's composed formula or the rows a metric is computed over, a governed
        definition that changes, or a governed metric outside the band of its earlier values. The
        Lead judges each event, and when it matters dispatches the team and writes a briefing. The
        first look records what it sees; later looks compare with it. Bounded by ``max_events``
        runs, by one look with ``once``, and by ``budget`` for each run.

        Example::

            watch = project.crew_watch(once=True)
            [run.status for run in watch.runs]
        """
        from konstruct.interfaces.claude import DEFAULT_EFFORT, DEFAULT_MODEL
        from konstruct.interfaces.crew import crew_watch

        return crew_watch(
            self,
            client=client,
            model=model or DEFAULT_MODEL,
            effort=effort or DEFAULT_EFFORT,
            budget=budget,
            warehouse=warehouse,
            fallback=fallback,
            once=once,
            interval=interval,
            max_events=max_events,
            progress=progress,
        )

    def crew_memory(
        self, text: str = '', *, statuses: Sequence[str] | None = None, limit: int = 50
    ) -> dict[str, Any]:
        """The crew's memory in ``konstruct-out/memory/``, compared with the graph first: each item
        with its status (``fresh``, ``stale``, ``superseded`` or ``dropped``), and for a stale one
        the exact change to the facts it was pinned to. With ``text``, the items that best match it.
        A stale item is shown without its numbers. Needs no model.

        Example::

            memory = project.crew_memory('revenue')
            [(i['id'][:8], i['status'], i['why_stale']) for i in memory['items']]
        """
        from konstruct.interfaces.crew import crew_memory

        return crew_memory(self, text, statuses=statuses, limit=limit)

    def verify_answer(
        self,
        answer: str,
        queries: Sequence[str],
        *,
        question: str = '',
        warehouse: str | Path | None = None,
        accept_derived: bool = False,
    ) -> AnswerCheck:
        """Say which numbers of an answer the queries behind it back: each query rerun read-only,
        checked against the governed definitions, and each number of ``answer`` traced to a value
        of a result at the precision it is written to. A number the question states is quoted. A
        difference, sum, ratio or relative change of two values of one column is derived, which
        counts as backed only with ``accept_derived``, and a value the query states rather than
        reads (``select 777``) is a constant, which never does. Needs no model.

        Example::

            check = project.verify_answer('Revenue was 1.2m in March.', ['select ...'])
            [n['status'] for n in check.numbers]
        """
        from konstruct.analysis.answers import verify_answer

        return verify_answer(
            self, answer, queries, question=question, warehouse=warehouse, accept_derived=accept_derived
        )

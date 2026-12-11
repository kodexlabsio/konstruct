"""Konstruct's native core (the Rust crate in src/): graph traversal, name resolution, search,
search by meaning, formula identity, topic routing, ODCS data contracts, the readers of Airflow and Dagster files and
the server. ``konstruct.core.graph``, ``konstruct.analysis.query``,
``konstruct.analysis.semantic`` and ``konstruct.analysis.identity`` are the callers of the
indexes; nodes, edges and relations are passed in, and come back, as ordinals into the lists
given. Any string may hold lone surrogates (a file name decoded with ``surrogateescape``), and an
id comes back exactly as it was given. ``konstruct.interfaces.serve`` starts the server, which
reads the graph files itself and asks ``konstruct.interfaces.http_api`` for every answer.
``konstruct.inputs.airflow`` and ``konstruct.inputs.dagster`` re-export the readers of the
orchestrators' files, whose records here are the ones the build and the plugins read, and
``konstruct.inputs.jinja`` the renderer of dbt's Jinja."""

from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import Field
from os import PathLike
from pathlib import Path
from typing import Any, ClassVar, Protocol, Self, TypeVar, final

from konstruct.analysis.query import (
    Definitions,
    Description,
    Item,
    Listing,
    PathResult,
    QueryResult,
    SearchResult,
    TermDefinition,
    Walk,
)
from konstruct.core.graph import EdgeKind, IndexBasis, NodeKind

_Index = TypeVar('_Index')

StrPath = str | PathLike[str]

GRAPH_FORMAT_VERSION: int
"""The newest graph.json format this Konstruct reads and writes."""

@final
class GraphIndex:
    """The edges of a graph, indexed for walks and shortest paths."""

    def __init__(
        self,
        nodes: list[str],
        node_kinds: list[str],
        parents: list[str | None],
        sources: list[str],
        targets: list[str],
        kinds: list[str],
        references: list[bool],
        through: list[tuple[int, str]],
    ) -> None: ...
    def impact(
        self, starts: list[str], max_depth: int | None, column: bool
    ) -> list[tuple[int, int, int | None, int | None]]:
        """Each node reached as (node, depth, edge that reached it, node it was reached from)."""
    def trace(
        self, starts: list[str], max_depth: int | None, column: bool
    ) -> list[tuple[int, int, int | None, int | None]]:
        """Each node reached upstream, as ``impact`` reports them."""
    def id(self, ordinal: int) -> str:
        """The id of a node or edge endpoint."""
    def path(self, start: str, end: str) -> list[tuple[int, int, int | None, int | None]]:
        """The shortest path's nodes, as ``impact`` reports them, start first; empty when there is none."""
    def fed_by_columns_of(self, consumer: str, relation: str) -> bool:
        """Whether a column of ``relation`` feeds ``consumer``, which so records the columns it reads."""
    def neighbours(self, node: str, downstream: bool) -> list[int]:
        """The edges a walk follows from ``node``."""

@final
class RelationNames:
    """Relations by every name they answer to."""

    def __init__(
        self, names: list[str], ids: list[str], relations: list[str | None], outside_warehouse: list[bool]
    ) -> None: ...
    def find(self, needle: str) -> list[int]:
        """The relations ``needle`` (in lower case) names."""

@final
class SearchIndex:
    """Ranked word search over a graph's nodes. ``standings``: 0 other, 1 term, 2 relation, 3 test."""

    def __init__(
        self,
        ids: list[str],
        kinds: list[str],
        standings: list[int],
        names: list[str],
        labels: list[str],
        words: list[str],
        descriptions: list[str],
        synonyms: list[list[str]],
    ) -> None: ...
    def search(self, text: str, needle: str, limit: int | None, kinds: list[str]) -> list[tuple[int, float]]:
        """The nodes matching ``text`` (in lower case), best first, as (node, score)."""

# An input of a witness: name, then the definition and label of the expression it is (None for a
# column), then its value (None for NULL).
_Input = tuple[str, int | None, int | None, str | None]
# A function's name, and the definition and label of where it is applied.
_Mention = tuple[str, int, int | None]
# kind, inputs, rows (None when nothing aggregates), the two results, functions, and the
# expressions only in each formula.
_Witness = tuple[
    str,
    list[_Input],
    list[list[_Input]] | None,
    tuple[str | None, str | None] | None,
    list[str],
    list[_Mention],
    list[_Mention],
]

@final
class FormulaSet:
    """Formulas written as definitions of a straight-line program, to fingerprint and compare."""

    def __init__(self, key: bytes | None = None) -> None:
        """Formulas under ``key``, or under the fixed key fingerprints use when it is None."""
    def __len__(self) -> int: ...
    def add(self, text: str, context: str) -> int:
        """Adds a definition whose aggregates run under ``context``; raises ValueError if malformed."""
    def fingerprints(self, definitions: list[int]) -> list[int]:
        """The 128-bit fingerprint of each definition."""
    def compare(self, a: int, b: int) -> tuple[bool, float, bool, _Witness | None]:
        """Whether two definitions are shown to be the same, a bound on the error, whether they
        are without NULLs, and why they are not."""

def conform_statements(text: str) -> list[tuple[str, str, str]]:
    """The statements of SQL text that define a platform's semantic layer: the kind
    (``snowflake-view`` or ``databricks-metric-view``), the view's name, and its text (for a metric
    view, its YAML)."""

def conform_read_ddl(text: str) -> str:
    """A ``CREATE SEMANTIC VIEW`` statement as a document, in JSON; raises ValueError."""

def conform_read_yaml(kind: str, document: str, name: str) -> str:
    """A semantic model's YAML (``snowflake-yaml``) or metric view's (``databricks-yaml``), given as
    JSON, as a document in JSON; raises ValueError."""

def conform_norm(name: str) -> str:
    """A name as concepts are matched by it: lower case, without separators."""

def conform_judge(
    request: str, formulas: FormulaSet, held: Callable[[list[str]], list[tuple[str, str]]]
) -> str:
    """The findings, in JSON, for the claims and facts of ``request`` (JSON), comparing the
    definitions of ``formulas`` they name. ``held`` is given column ids and returns the
    ``(key, text)`` of each condition that holds on the rows of all of them; it is called only for
    a metric a term requires a filter of, or another layer has a metric of the same name for."""

@final
class VectorIndex:
    """Search by meaning over a graph's nodes (``konstruct.analysis.semantic``). Nodes are given
    as parallel lists; edges as node ordinals and kinds. ``previous`` is a saved index
    (``vectors.bin``), whose slots are reused where a node's vector is unchanged."""

    def __init__(
        self,
        ids: list[str],
        kinds: list[str],
        standings: list[int],
        names: list[str],
        qualifiers: list[str],
        descriptions: list[str],
        synonyms: list[list[str]],
        expressions: list[str | None],
        sources: list[int],
        targets: list[int],
        edge_kinds: list[str],
        previous: bytes | None,
    ) -> None: ...
    def search(self, text: str, limit: int, kinds: list[str]) -> list[tuple[int, float, str]]:
        """The nodes that best answer ``text``, best first, as (node, score, basis)."""
    def similar(self, ordinal: int, limit: int, kinds: list[str]) -> list[tuple[int, float, str]]:
        """The nodes most like node ``ordinal``, best first, as (node, score, basis)."""
    def hybrid(
        self, words: SearchIndex, text: str, lowered: str, needle: str, limit: int, kinds: list[str]
    ) -> list[tuple[int, float, str | None]]:
        """The word search and this search fused, best first, as (node, score, basis or None)."""
    def to_bytes(self) -> bytes:
        """The index as a saved index."""
    @property
    def update(self) -> tuple[int, int, int, bool]:
        """What reading the saved index did: (kept, added, removed, reused)."""
    @property
    def rows_read(self) -> bool:
        """True when every node's blocks were read from the saved index, made from the same
        graph, rather than computed."""
    def __len__(self) -> int: ...

def terms(text: str) -> list[str]:
    """The words of ``text`` as search by meaning reads them: split where a person reads a word
    boundary (``netSalesAmt``, ``net_sales_amt``), in lower case, abbreviations expanded
    (``amt`` is amount), singular, and stopwords left out."""

def concept(word: str) -> str | None:
    """The concept a word from :func:`terms` belongs to (``sale`` and ``turnover`` to
    ``revenue``), or None."""

def alteryx_read(name: str, text: str, macros: dict[str, str]) -> str:
    """An Alteryx workflow, macro or app as JSON: the SQL of each table or file it writes, its
    warnings and the tools it does not read. ``macros`` holds the text of each macro file by its
    lower-case file name. Raises ``ValueError`` for a file that is refused (not XML, a document
    type declaration, too large or too deep)."""

def informatica_read(name: str, text: str) -> str:
    """An Informatica PowerCenter export as JSON: for each folder, the SQL of each target a mapping
    loads (mapplets expanded), its warnings, and its sessions and workflows with their links.
    Raises ``ValueError`` for a file that is refused (not an export, a document type declaration,
    too large or too deep)."""

def assure_lines(request: str | None = None) -> str:
    """The statement lines a request (JSON with ``lines``) asks for, or the standard ones, and the
    evidence populations, as JSON with ``lines`` and ``evidence``; ValueError for a request that is
    not one."""

def assure_plan(population: float, materiality: float, expected: float, confidence: float) -> str:
    """The plan of a monetary unit sample, as JSON: the confidence and expansion factors, the
    size, the interval and the arithmetic that gives them; ValueError for an amount out of range."""

def assure_population(proof: str) -> float:
    """The population a proof commits to: the sum of its leaves' mass, in currency units."""

def assure_request(proof: str, size: int, extra: bytes) -> str:
    """The systematic sample request of ``size`` points over a proof's sum tree, its seed drawn
    from the commitment's root and ``extra``, as JSON."""

def assure_open_where(data: bytes, column: str, values: list[str]) -> tuple[str, list[str]]:
    """The openings (JSON) of the leaves of a proof's data file whose ``column`` is one of
    ``values``, after the tree is rebuilt and its root checked, and the values no leaf has."""

def assure_journal(
    data: bytes | None, period_end: str, config: str | None = None, support: list[str] | None = None
) -> str:
    """The journal entry tests over the first row of each leaf of a proof's data file (none when
    ``data`` is None), as JSON with the merged ``config`` and the ``result``; ValueError for a
    configuration or a data file that is not one."""

def assure_assemble(manifest: str, files: str, seed: bytes | None = None) -> str:
    """The audit file of a manifest and the files it names: its derived figures, findings and
    opinion, its id, and its signature when ``seed`` is given."""

def assure_verify(
    text: str,
    files: str,
    audits: str,
    expected_key: str | None = None,
    allow_unsigned: bool = False,
    seed: bytes | None = None,
) -> str:
    """The checks of an audit file against the files it names and each proof's audit, as JSON with
    ``ok``, ``complete``, ``headline``, ``checks`` and ``failed``; with ``seed``, the draw is checked
    to have used it."""

def assure_identity(text: str, expected_key: str | None = None, allow_unsigned: bool = False) -> str:
    """The checks of an audit file's structure, id and signature alone, as :func:`assure_verify`
    gives them, so a file that fails them is refused before anything it names is read."""

ASSURE_STANDARD_REQUEST: str
"""The request source of an audit of the standard statement lines; a file that states it must
ask for exactly those lines."""

def assure_canonical(text: str) -> str:
    """A JSON text in the canonical form `assure verify` compares values by; ValueError for text
    that is not JSON."""

def assure_digest(text: str) -> str:
    """The digest of a file an audit names, as ``blake2b-256:`` and hexadecimal digits."""

def atlas_key(name: str) -> str:
    """The key a metric's name is a concept of the definition atlas by: its words as search by
    meaning reads them, each folded to its concept, without the words that only qualify a measure
    (``total``, ``rate``), and a count last; empty for a name that is only generic (``amount``)."""

def answers_refusal(path: str, purpose: str) -> str | None:
    """Why a path of the project may not be read or written for ``purpose`` (``data``, a file a
    query loads; ``source``, a file ``read_file`` shows; ``edit``, a file the agent writes), or
    None: outside the project, hidden, in an output directory, named as a credential, or not a
    kind of file the purpose reads."""

def answers_yaml_refusal(path: str, keys: list[str]) -> str | None:
    """Why a YAML file with these top-level keys may not be written by the agent, or None: only
    files of models and their properties, and of governed definitions, are."""

def answers_origins(trees: str) -> list[str]:
    """The origin of each column of a result (``data``, ``chosen`` or ``constant``), from the JSON
    list of their expression trees. ``ValueError`` for a tree that is not one."""

def atlas_benchmark(atlas: bytes, request: str) -> str:
    """The benchmark, in JSON, of the metrics in ``request`` (JSON: each with its name, other
    names and the features of its definitions) against ``atlas`` (JSON, gzipped or not); raises
    ValueError when either cannot be read."""

@final
class Server:
    """``konstruct serve``: the viewer and a read-only JSON API over the graph in ``out_dir``."""

    def __init__(
        self,
        out_dir: str,
        host: str,
        port: int,
        page: str,
        token: str | None = None,
        api: Callable[[str, dict[str, Any], str, bytes], tuple[str, str, str, str]] | None = None,
    ) -> None:
        """Load ``out_dir/graph.json`` and bind ``host:port`` (0 for any free port). With
        ``token``, every request must carry it. ``api`` answers every operation of the API
        (``konstruct.interfaces.http_api.Api``), given the version and bytes of the graph the
        server serves. Raises ``OSError`` when there is no graph or the
        port is taken."""
    @property
    def host(self) -> str:
        """The address bound."""
    @property
    def port(self) -> int:
        """The port bound."""
    def run(self) -> None:
        """Serve until interrupted (``KeyboardInterrupt``), without holding the GIL."""

def graph_version(data: bytes) -> str:
    """The version ``konstruct serve`` gives a ``graph.json`` with these bytes (FNV-1a 64, in
    hexadecimal); ``konstruct.interfaces.http_api.Api`` reports the graph each answer came from by it."""

def openapi() -> str:
    """The OpenAPI 3.1 document of ``konstruct serve``'s API, as it is served."""

@final
class Router:
    """A Kafka Connect routing transformation (``RegexRouter``, ``ByLogicalTableRouter``), run on
    finite automata over bytes, so in time linear in the topic, with ASCII classes and case as in
    Java. Raises ValueError, with the reason, for an
    expression it cannot run (a backreference, lookaround, a possessive repeat, one too large) or
    a replacement that is not Java's syntax (``$1``, ``${name}``, ``\\$``)."""

    def __init__(self, pattern: str, replacement: str) -> None: ...
    def route(self, topic: str) -> str | None:
        """The topic after routing: replaced when the whole expression matches it, else unchanged;
        None when the replacement splits a character, as an expression on bytes can."""

DAG_CLASSES: frozenset[str]
GROUP_CLASSES: frozenset[str]
COSMOS_CLASSES: frozenset[str]
SQL_KWARGS: tuple[str, ...]
WRITE_KWARGS: tuple[str, ...]
READ_KWARGS: tuple[str, ...]
DBT_COMMANDS: frozenset[str]
UNRESOLVED: str
GROUP: str
"""The tables the Airflow reader is built from: the classes it takes for a DAG, a task group and
a Cosmos task, the keyword arguments that hold SQL or name tables, the dbt commands it reads, and
the marks it puts in ids."""

ASSET_DECORATORS: frozenset[str]
SQL_METHODS: frozenset[str]
SENSOR_DECORATORS: frozenset[str]
OP_WRAPPERS: frozenset[str]
"""The tables the Dagster reader is built from."""

class DbtInvocation:
    """One ``dbt <command>`` that an Airflow task runs, and what it selects."""

    command: str
    selectors: list[str]
    excludes: list[str]
    project_dir: str | None
    unsupported: list[str]
    def __init__(
        self,
        command: str,
        selectors: list[str] | None = None,
        excludes: list[str] | None = None,
        project_dir: str | None = None,
        unsupported: list[str] | None = None,
    ) -> None: ...
    def __eq__(self, other: object) -> bool: ...
    def __copy__(self) -> Self: ...
    def __deepcopy__(self, memo: dict[int, Any]) -> Self: ...
    def __reduce__(self) -> tuple[Any, ...]: ...

class TaskInfo:
    """One task of an Airflow DAG."""

    task_id: str
    operator: str
    line: int
    doc: str | None
    bash_command: str | None
    sql: str | None
    sql_path: str | None
    dbt: list[DbtInvocation]
    reads: list[str]
    writes: list[str]
    inlets: list[str]
    outlets: list[str]
    def __init__(
        self,
        task_id: str,
        operator: str,
        line: int,
        doc: str | None = None,
        bash_command: str | None = None,
        sql: str | None = None,
        sql_path: str | None = None,
        dbt: list[DbtInvocation] | None = None,
        reads: list[str] | None = None,
        writes: list[str] | None = None,
        inlets: list[str] | None = None,
        outlets: list[str] | None = None,
    ) -> None: ...
    def __eq__(self, other: object) -> bool: ...
    def __copy__(self) -> Self: ...
    def __deepcopy__(self, memo: dict[int, Any]) -> Self: ...
    def __reduce__(self) -> tuple[Any, ...]: ...

class DagInfo:
    """One DAG of an Airflow file: its tasks by id and the dependencies between them."""

    dag_id: str
    path: str
    line: int
    schedule: str | None
    description: str | None
    tags: list[str]
    tasks: dict[str, TaskInfo]
    dependencies: list[tuple[str, str]]
    warnings: list[str]
    def __init__(
        self,
        dag_id: str,
        path: str,
        line: int,
        schedule: str | None = None,
        description: str | None = None,
        tags: list[str] | None = None,
        tasks: dict[str, TaskInfo] | None = None,
        dependencies: list[tuple[str, str]] | None = None,
        warnings: list[str] | None = None,
    ) -> None: ...
    def to_dict(self) -> dict[str, Any]:
        """The record as plain dicts, lists and tuples."""
    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DagInfo:
        """The record ``to_dict`` describes."""
    def __eq__(self, other: object) -> bool: ...
    def __copy__(self) -> Self: ...
    def __deepcopy__(self, memo: dict[int, Any]) -> Self: ...
    def __reduce__(self) -> tuple[Any, ...]: ...

def adf_read(files: list[tuple[str, str]]) -> str:
    """The pipelines of Azure Data Factory, Synapse and Fabric files, given as ``(path, text)``, as the
    JSON of a plan: tasks, the tables they write and the lineage and formula of each column. Nothing
    runs."""

def adf_is_factory_file(path: str) -> bool:
    """Whether a file is one the Data Factory reader takes: a resource folder's JSON, an ARM
    template or a Fabric pipeline."""

def ssis_read(files: list[tuple[str, str]]) -> str:
    """The packages of SSIS ``.dtsx`` files, with the project's ``.conmgr`` files, given as
    ``(path, text)``, as the JSON of a plan. A DTD is refused."""

def ssis_is_ssis_file(path: str) -> bool:
    """Whether a file is an SSIS package, connection manager or project."""

def looks_like_dag_file(text: str) -> bool:
    """Whether ``text`` looks like the file of an Airflow DAG: it mentions Airflow and a DAG."""

def parse_dag_file(path: str | PathLike[str]) -> list[DagInfo]:
    """The DAGs of an Airflow file, read without importing or running it. Raises ``SyntaxError``
    for text that is not Python, or is nested too deeply to read."""

def parse_dag_source(path: str | PathLike[str], source: str) -> list[DagInfo]:
    """The DAGs of Python ``source``, read as if it were the file at ``path``."""

def parse_dbt_commands(command: str) -> list[DbtInvocation]:
    """The ``dbt <command>`` invocations in a shell command, with their selection flags."""

class AssetInfo:
    """A Dagster asset, or a dbt selection that builds many (``dbt_select`` is set for it)."""

    key: str
    function: str
    line: int
    group: str | None
    description: str | None
    deps: list[str]
    sql: str | None
    kinds: list[str]
    dbt_select: list[str] | None
    dbt_exclude: list[str]
    def __init__(
        self,
        key: str,
        function: str,
        line: int,
        group: str | None = None,
        description: str | None = None,
        deps: list[str] | None = None,
        sql: str | None = None,
        kinds: list[str] | None = None,
        dbt_select: list[str] | None = None,
        dbt_exclude: list[str] | None = None,
    ) -> None: ...
    def __eq__(self, other: object) -> bool: ...
    def __copy__(self) -> Self: ...
    def __deepcopy__(self, memo: dict[int, Any]) -> Self: ...
    def __reduce__(self) -> tuple[Any, ...]: ...

class OpInfo:
    """An ``@op`` definition. It runs once per invocation in a job; see ``OpCall``."""

    name: str
    function: str
    line: int
    description: str | None
    sql: str | None
    kinds: list[str]
    dbt_commands: list[str]
    def __init__(
        self,
        name: str,
        function: str,
        line: int,
        description: str | None = None,
        sql: str | None = None,
        kinds: list[str] | None = None,
        dbt_commands: list[str] | None = None,
    ) -> None: ...
    def __eq__(self, other: object) -> bool: ...
    def __copy__(self) -> Self: ...
    def __deepcopy__(self, memo: dict[int, Any]) -> Self: ...
    def __reduce__(self) -> tuple[Any, ...]: ...

class OpCall:
    """One invocation of an op in a job, by its handle, and the handles it takes inputs from."""

    handle: str
    op: str
    upstream: list[str]
    def __init__(self, handle: str, op: str, upstream: list[str] | None = None) -> None: ...
    def __eq__(self, other: object) -> bool: ...
    def __copy__(self) -> Self: ...
    def __deepcopy__(self, memo: dict[int, Any]) -> Self: ...
    def __reduce__(self) -> tuple[Any, ...]: ...

class JobInfo:
    """A Dagster job: the assets it selects, or (``ops``) the op invocations it runs."""

    name: str
    line: int
    selection: list[str]
    schedule: str | None
    description: str | None
    ops: list[OpCall]
    def __init__(
        self,
        name: str,
        line: int,
        selection: list[str] | None = None,
        schedule: str | None = None,
        description: str | None = None,
        ops: list[OpCall] | None = None,
    ) -> None: ...
    def __eq__(self, other: object) -> bool: ...
    def __copy__(self) -> Self: ...
    def __deepcopy__(self, memo: dict[int, Any]) -> Self: ...
    def __reduce__(self) -> tuple[Any, ...]: ...

class SensorInfo:
    """A Dagster sensor: the jobs it starts, the assets it watches and, for run status sensors,
    the jobs whose runs it watches."""

    name: str
    kind: str
    line: int
    jobs: list[str]
    assets: list[str]
    monitored_jobs: list[str]
    status: str | None
    description: str | None
    def __init__(
        self,
        name: str,
        kind: str,
        line: int,
        jobs: list[str] | None = None,
        assets: list[str] | None = None,
        monitored_jobs: list[str] | None = None,
        status: str | None = None,
        description: str | None = None,
    ) -> None: ...
    def __eq__(self, other: object) -> bool: ...
    def __copy__(self) -> Self: ...
    def __deepcopy__(self, memo: dict[int, Any]) -> Self: ...
    def __reduce__(self) -> tuple[Any, ...]: ...

class DagsterFile:
    """What one Dagster file declares."""

    path: str
    assets: list[AssetInfo]
    jobs: list[JobInfo]
    warnings: list[str]
    ops: list[OpInfo]
    sensors: list[SensorInfo]
    def __init__(
        self,
        path: str,
        assets: list[AssetInfo] | None = None,
        jobs: list[JobInfo] | None = None,
        warnings: list[str] | None = None,
        ops: list[OpInfo] | None = None,
        sensors: list[SensorInfo] | None = None,
    ) -> None: ...
    def to_dict(self) -> dict[str, Any]:
        """The record as plain dicts and lists."""
    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DagsterFile:
        """The record ``to_dict`` describes."""
    def __eq__(self, other: object) -> bool: ...
    def __copy__(self) -> Self: ...
    def __deepcopy__(self, memo: dict[int, Any]) -> Self: ...
    def __reduce__(self) -> tuple[Any, ...]: ...

def looks_like_dagster_file(text: str) -> bool:
    """Whether ``text`` looks like the file of Dagster definitions: it mentions Dagster and one of
    the decorators or calls that declare them."""

def parse_dagster_file(path: str | PathLike[str]) -> DagsterFile:
    """The assets, jobs, ops and sensors of a Dagster file, read without importing or running it.
    Raises ``SyntaxError`` for text that is not Python, or is nested too deeply to read."""

def parse_dagster_source(path: str | PathLike[str], source: str) -> DagsterFile:
    """The definitions of Python ``source``, read as if it were the file at ``path``."""

def redefine_sites(kind: str, text: str) -> str:
    """The sites in ``text``, read as ``kind`` (``sql``, ``python`` for the SQL in its string
    literals, or ``lookml`` for the ``sql:`` of its fields), as JSON: each condition of a ``WHERE``
    or ``CASE WHEN`` and each ``SELECT`` item with an ``AS`` name, with byte offsets."""

def redefine_apply(files: str, edits: str) -> str:
    """Applies edits (JSON: ``path``, ``start``, ``end``, ``old``, ``new``) to files (JSON: path to
    text), as JSON with the new text of each changed file and a unified diff. Raises ``ValueError``
    for an edit that is not exactly the bytes it says, overlaps another, or touches anything else."""

def redefine_classify(reference: str, candidates: str) -> str:
    """What each candidate (JSON) is to the reference (JSON): an implementation of the term, found by
    binding, by meaning or both, a column bound to it whose formula is not its own, similar, or
    unrelated."""

def redefine_certificate(facts: str) -> str:
    """The certificate (JSON) for the facts of a redefinition (JSON): its verdict, counts and problems."""

def redefine_render(certificate: str) -> str:
    """A certificate (as ``redefine_certificate`` gives it) as text."""

def spark_read(
    path: str, text: str
) -> tuple[
    list[tuple[int, str, bool]],
    list[str],
    list[tuple[int, str, str, str, str]],
    list[tuple[int, str, str, list[str], str | None, int]],
]:
    """The statements (line, SQL, whether only its tables are known), problems, expectations (line, table, name, constraint, action) and
    change feeds (line, target, source, keys, sequence, kind of history) of a Spark job: a PySpark
    file, a notebook (source or ``.ipynb``) or a pipeline's SQL."""

def bundle_read(
    data: bytes,
) -> tuple[
    list[tuple[str, list[tuple[str, str, str | None, str | None, list[str]]]]],
    list[tuple[str, list[str]]],
]:
    """The jobs (name, tasks of key, kind, path, pipeline and dependencies) and pipelines (name,
    paths) of a Databricks bundle file. Raises ``ValueError`` for text that is not YAML."""

@final
class BundleFiles:
    """The files a bundle's references can name, indexed once."""

    def __init__(self, files: list[str]) -> None: ...
    def matches(self, reference: str, declared_in: str) -> list[str]:
        """The files that ``reference``, declared in ``declared_in``, names. Raises ``ValueError``
        where there are more distinct patterns than one index matches."""

def bundle_match(reference: str, declared_in: str, candidates: list[str]) -> list[str]:
    """The candidate files a bundle task or library names; a path leaving the project names none."""

def bundle_looks_like(text: str, name: str) -> bool:
    """Whether a YAML file declares bundle resources."""

def spark_looks_like(path: str, text: str) -> bool:
    """Whether the file at ``path`` with this text is worth reading as a Spark job."""

def scan_python_files(paths: Sequence[str | PathLike[str]]) -> list[tuple[bool, bool]]:
    """For each path, whether the file looks like an Airflow DAG file and whether it looks like a
    Dagster file (``looks_like_dag_file`` and ``looks_like_dagster_file`` of its bytes), with the
    files read in parallel. A file that cannot be read is neither."""

@final
class Artefact:
    """A dbt manifest or catalog, read as JSON and not made into Python objects."""

    def adapter_type(self) -> str | None:
        """The adapter the manifest was made for."""
    def project_name(self) -> str | None:
        """The project's name in the manifest's metadata."""
    def macro_packages(self) -> list[str]:
        """The packages the manifest's macros come from, one per macro."""
    def overview(self, project: str) -> str | None:
        """The project's overview text, stripped, when it has one."""
    def section(self, name: str) -> Any:
        """The top-level value ``name`` as Python objects, or None when there is none."""
    def load(
        self,
        graph: Graph,
        catalog: Artefact | None,
        project_name: str,
        root: StrPath,
        graph_root: StrPath,
        dialect: str | None,
        macro_paths: Sequence[StrPath] | None,
        keep: Callable[[list[Path]], Iterable[Path]] | None,
        variables: dict[str, Any] | None = None,
        target_name: str | None = None,
        packages: Sequence[tuple[str, StrPath, Sequence[StrPath]]] | None = None,
        dispatch: Sequence[tuple[str, Sequence[str]]] | None = None,
    ) -> dict[str, Any]:
        """Adds the manifest's models, seeds, snapshots, sources, exposures and tests to ``graph``
        and returns what the build needs of them (``packages`` and ``dispatch`` are as
        :class:`Renderer` takes them): ``models`` (node id, relation, SQL or None for a
        template that did not render, whether dbt compiled it, upstream ids), ``unrendered`` (the
        raw text of those, by position) and ``tables`` for a plain reading of them,
        ``columns_asked`` (by position, the relations a rendered model asked the warehouse for the
        columns of, which the render did not have), ``catalogued``,
        ``counts``, ``default_catalog``, ``default_schema``, ``manifest_checksum``,
        ``package_clashes`` (the packages not used, as :attr:`Renderer.clashes`),
        ``unparsed_macros`` (each macro file with macros that did not parse, as
        :attr:`Renderer.unparsed` names it, with the names of the first ten of them, how many
        there are, and how many rendered models call one of them) and
        ``unfollowed_overrides`` (as :attr:`Renderer.unfollowed`)."""

def read_artefact(path: StrPath) -> Artefact | None:
    """The manifest or catalog at ``path``; None when it cannot be read, is not JSON or is not an
    object."""

def relation_name(name: str, dialect: str | None = None) -> str | None:
    """The key of a relation name as a manifest writes it (``"db"."main"."orders"``), in the SQL
    dialect of its adapter: its catalog, schema and name unquoted and in lower case."""

@final
class Renderer:
    """Renders models of one dbt project, with its macros and its packages' macros, in a sandbox
    that reads no file but the macros', runs no query and reaches no environment. The packages are
    those installed in ``dbt_packages/``, or ``packages``: each a name, the directory its files
    are confined to and the folders of its macros. ``dispatch`` is the search order of each macro
    namespace dbt_project.yml gives one, which ``adapter.dispatch`` follows."""

    adapter_type: str
    @property
    def clashes(self) -> list[str]:
        """The packages not used because each is named like a name of dbt's context (``ref``,
        ``source``) or like the project, which it would replace for every model."""
    @property
    def unparsed(self) -> list[tuple[str, list[str]]]:
        """The macro files with macros that did not parse, each with those macros' names; the
        file's other macros are defined, as dbt reads each top-level block of a file on its own."""
    @property
    def unfollowed(self) -> list[tuple[str, str, int]]:
        """The project's overrides of ``ref`` and ``source`` with calls that could not be followed
        and resolved as dbt's own instead, each with why (``unknown``, ``depth`` or
        ``arguments``) and how many, over every render so far."""
    def __init__(
        self,
        project_root: StrPath,
        manifest: dict[str, Any],
        *,
        adapter_type: str | None = None,
        macro_paths: Sequence[StrPath] | None = None,
        keep: Callable[[list[Path]], Iterable[Path]] | None = None,
        variables: dict[str, Any] | None = None,
        target_name: str | None = None,
        packages: Sequence[tuple[str, StrPath, Sequence[StrPath]]] | None = None,
        dispatch: Sequence[tuple[str, Sequence[str]]] | None = None,
        target_schema: str | None = None,
        target_database: str | None = None,
    ) -> None: ...
    @staticmethod
    def bare() -> Renderer:
        """A renderer of a template that may use only Jinja2's own globals and what it defines
        itself: no dbt context, no macro of a project or a package, and a name it does not define,
        or an undefined value it writes or calls, is an error."""
    def render(self, sql: str) -> str:
        """The SQL of a model with its Jinja rendered. Raises ``ValueError`` for a template that does
        not parse or fails as it runs."""
    def render_known(self, sql: str) -> tuple[str, bool]:
        """The SQL rendered, and whether the render knew every value it used: False when it stood in
        for a name, attribute or macro nothing defines, a ``var`` with no value and no default, an
        ``env_var`` with no default, or the type of an adapter no one named. Raises ``ValueError``
        as :meth:`render` does."""

@final
class Tree:
    """The files under a root, walked once on every CPU: directories in the order ``os.walk``
    yields them, each with its files in name order. A directory that is a link, hidden (a leading
    ``.``) or named in ``skip`` is not entered."""

    def __init__(
        self, root: StrPath, skip: list[str], fold_paths: bool = False, enter_hidden: bool = False
    ) -> None:
        """With ``fold_paths``, ``exclude`` patterns ignore case, as ``fnmatch`` does where file
        names do; with ``enter_hidden``, a directory with a leading ``.`` is entered."""
    def directories(self) -> list[str]:
        """The directories, as paths."""
    def files(
        self,
        *,
        suffixes: list[str] | None = None,
        patterns: list[str] | None = None,
        fold: bool = False,
        exclude: list[str] = ...,
        skip: StrPath | None = None,
    ) -> list[tuple[str, bool]]:
        """The files whose names end with one of ``suffixes`` (whatever the case with ``fold``)
        or match one of ``patterns`` as ``fnmatch.fnmatchcase`` reads them, each with whether it
        is a link, except those directly in the directory ``skip`` (from the root, ``''`` for the
        root) and those whose path from the root matches one of the ``exclude`` patterns."""

def name_accepts(
    name: StrPath, *, suffixes: list[str] | None = None, patterns: list[str] | None = None, fold: bool = False
) -> bool:
    """Whether a file name ends with one of ``suffixes`` (whatever the case with ``fold``) or
    matches one of ``patterns``: the rule :meth:`Tree.files` applies, for a file met on its own."""

def file_identity(path: StrPath) -> list[int] | None:
    """What says a file changed: size, modification and change times in nanoseconds, device and
    inode; None when it is not a regular file."""

def file_digest(found: list[int]) -> str:
    """An identity in 16 hexadecimal digits: BLAKE2b with an 8-byte digest of the fields in
    decimal separated by spaces."""

def folder_files(folder: StrPath, extension: str) -> tuple[str, list[tuple[str, list[int], str]]]:
    """The regular files in ``folder`` whose names end with ``extension``, in the order the folder
    lists them, each with its identity and the digest of it; and a digest of all of them (BLAKE2b
    with an 8-byte digest of the names joined by NUL, then each identity as 64-bit integers in the
    machine's byte order). Raises ``OSError`` when the folder cannot be listed."""

def folder_digest(folder: StrPath, extension: str) -> str:
    """The first of what :func:`folder_files` gives, alone."""

class TrackedFiles:
    """The files a repository tracks, made once for a build, from their paths from its root with
    ``/`` between the parts. A name that is not a plain relative path (an empty, ``.``, ``..`` or
    drive part), or that a file system reads as ``.git``, is not kept."""

    def __init__(self, names: list[str]) -> None: ...
    def __len__(self) -> int: ...
    def matching(self, pattern: str) -> list[str]:
        """The tracked files ``pattern`` matches, in name order: none for a pattern DuckDB
        refuses (more than one ``**``) or of over 64 parts or 1,024 bytes; a trailing ``**`` is
        every file below; ``?`` is one byte."""

    def first(self, pattern: str, format: str) -> str | None:
        """The first tracked file ``pattern`` matches that has an extension of ``format``
        (``parquet``, or ``csv`` for ``.csv`` and ``.tsv``); None when there is none."""

def data_file_columns(
    root: StrPath,
    pattern: str,
    format: str,
    tracked: TrackedFiles,
    *,
    delimiter: str | None = None,
    header: bool = True,
) -> tuple[str, list[tuple[str, str]]] | None:
    """The first file ``pattern`` (a path from ``root``, with shell patterns and ``**`` in its
    parts) matches among the ``tracked`` files that has an extension of ``format`` (``parquet``:
    ``.parquet``; ``csv``: ``.csv`` and ``.tsv``), as a path from ``root``, and its columns, each a
    name and its DuckDB type (empty where the file does not say); None when there is none, it is
    not a regular file under real directories, or it cannot be read as ``format``. The pattern is
    matched against the tracked names, not the file system: names in the pattern's literal first
    folders are found by search. A CSV file is read with ``delimiter``, by default the one its
    first record suggests, and its first record names the columns unless ``header`` is false.
    Footers over 16 MiB, schemas of over 100,000 elements and CSV headers of over 20,000 fields
    are not read."""

def files_under(folder: StrPath) -> list[tuple[str, list[int]]]:
    """Every regular file under ``folder`` at any depth, with its path from ``folder`` and its
    identity."""

def write_text(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` through a new file in the same directory that is then renamed
    over it, so a reader sees the old file or the new one, never half of one. A symbolic link at
    ``path`` is replaced, not followed, and a regular file keeps its mode."""

def real_directory(base: Path, *parts: str) -> Path:
    """``base`` joined with ``parts``, made as real directories: a symbolic link in the way is
    removed first, so one committed inside the output directory cannot send outputs elsewhere."""

def json_loads(data: str | bytes | bytearray | memoryview) -> Any:
    """Parse JSON text, as a str or as UTF-8 bytes; raises ``json.JSONDecodeError`` saying where
    and why when it is not JSON."""

def json_read_lines(path: Path) -> list[Any]:
    """The values of a JSON Lines file, one for each line that is not blank."""

def json_dumps(
    value: Any,
    *,
    indent: bool = False,
    sort_keys: bool = False,
    default: Callable[[Any], Any] | None = None,
) -> str:
    """``value`` as JSON text, compact or indented two spaces, as ``konstruct.core.jsonio.dumps``
    describes."""

RELATION_KINDS: frozenset[str]
"""The node kinds that are relations: ``source``, ``table``, ``model``, ``seed`` and ``snapshot``."""
RELATION_PRIORITY: dict[str, int]
"""When several nodes describe one physical relation (a seed and the dbt source that reads it),
SQL that names the relation resolves to the kind with the lowest number."""

def column_id(parent_id: str, column: str) -> str: ...
def reading_key(key: str, reading: str = '') -> str:
    """How canonical text (a relation's conditions, a column's formula) names one reading of a
    relation that a query reads more than once: the relation key with each ``#`` in it doubled,
    then ``#`` and the reading (``db.main.orders#2``). A relation read once is its key, escaped
    the same way, so a relation named ``events#2`` is never taken for a reading of ``events``."""

def split_reading(name: str) -> tuple[str, str]:
    """The relation key and the reading a name in canonical text stands for (see
    :func:`reading_key`): ``db.main.orders#2`` is reading ``2`` of ``db.main.orders``, and
    ``main.events##2`` is the relation ``main.events#2``."""

def brief_plan(
    question: str,
    names: list[list[str]],
    deps: list[list[int]],
    found: list[int],
    hidden: list[int],
    asked: int,
    shown: int,
) -> tuple[list[int], list[int], list[int], list[bool]]:
    """The terms to show for a question (in lower case), by term number: ``(asked, named, shown,
    built_from_hidden)``. ``names`` is each term's name and synonyms, ``deps`` what each is built
    from, ``found`` the terms search found by meaning, best first, and ``hidden`` the terms to hide;
    at most ``asked`` terms are asked for and ``shown`` shown, and ``built_from_hidden`` says for
    each term whether it is built from a hidden one."""

def brief_find(name: str, names: list[list[str]]) -> int | None:
    """The term ``name`` (in lower case) is the name of, by term number: its name or synonym (the
    first of each ``names`` entry onwards), what a parenthesised group of one gives, or its
    initials, the best match first; None when no term has that name."""

def shortest_key_path(
    links: list[tuple[int, int]], starts: list[int], ends: list[int]
) -> list[tuple[int, bool]] | None:
    """The fewest links, each joining two relations by number, from any of ``starts`` to any of
    ``ends``, as ``(link index, walked from the link's first relation)``, links tried in order;
    None when no chain of links joins them. A relation number out of range raises ``ValueError``."""

@final
class TwinPlan:
    """The plan of a twin (``konstruct.analysis.twin_plan``), read from its JSON: what each table
    holds, how each column is drawn, and the parameters a calibration may move."""

    def __init__(self, plan: str) -> None:
        """Raises ValueError, with a message, for a plan that is not valid."""
    def tables(self) -> list[tuple[str, int]]:
        """Each table's name and its rows at parameter 1."""
    def params(self) -> list[tuple[str, str, int, float, float]]:
        """Each parameter: its name, its kind (``rows``, ``shift`` or ``weight``), the position of
        the table it acts on, and its lowest and highest value. Every parameter starts at 1."""
    def row_counts(self, theta: list[float], scale: float = 1.0) -> list[int]:
        """The rows of each table at ``theta``, with a pilot's ``scale``."""
    def generate(self, theta: list[float], scale: float = 1.0) -> TwinData:
        """Draw the twin at ``theta``: the same plan, parameters and seed always give the same."""

@final
class TwinData:
    """A drawn twin, in memory until it is written."""

    def rows(self) -> list[tuple[str, int]]:
        """Each table's name and row count."""
    def columns(self, table: int) -> list[tuple[str, str]]:
        """The name and DuckDB type of each column of table number ``table``."""
    def check(self) -> list[tuple[str, str, str | None, str, int]]:
        """Every check of the plan on the drawn columns: kind, table, column, what it asks and the
        number of rows that break it."""
    def write_csv(self, directory: str) -> list[str]:
        """Write each table into ``directory`` as ``<n>.csv`` and return the paths, in the plan's order."""

def twin_solve(
    oracle: Callable[[list[float]], list[float]],
    theta: list[float],
    bounds: tuple[list[float], list[float]],
    targets: list[float],
    tolerance: float = 0.002,
    max_iterations: int = 12,
    stiffness: list[float] | None = None,
) -> tuple[list[float], list[float], list[float], int, int, bool]:
    """Find the parameters within ``bounds`` (lowest and highest of each), from ``theta``, for which
    ``oracle`` (the value of each target at given parameters) hits ``targets``: the parameters, the
    values, each value's relative error, the iterations and evaluations used, and whether every
    target is within ``tolerance``. The step is the one of least cost, where moving a parameter
    costs its ``stiffness`` (1 for each when not given) times its squared change in logarithm."""

def twin_noise(values: list[float], scales: list[float], seed: int) -> list[float]:
    """``values`` with Laplace noise of each ``scales`` added, reproducibly from ``seed``."""

def why_moved(
    metric: str,
    formula: list[tuple[str, float]],
    dimensions: list[tuple[str, list[str | None]]],
    a: list[list[float | None]],
    b: list[list[float | None]],
    counts: list[list[float | None]],
    last: list[list[str | None]],
    paths: list[tuple[str, str, str, str | None, list[str], list[str]]],
    facts: list[tuple[str, str]],
    options: tuple[int, int, float, int, int, bool],
) -> dict[str, Any]:
    """The split of a metric's change between two periods over cells, the segments that explain it
    and the path through the pipeline of each (``konstruct whymoved``).

    ``formula`` is reverse Polish over the factors: ``('var', i)``, ``('const', x)`` and
    ``('+' | '-' | '*' | '/', 0)``. ``dimensions`` are ``(name, value of each cell)``; ``a`` and ``b``
    hold, for each factor, its sum in each cell in the first and second period; ``counts`` are the
    rows and the rows whose measured source column is itself null in each period (``rows_a``,
    ``rows_b``, ``nulls_a``, ``nulls_b``), then the distinct times in each cell in the first period
    (``days_a``); ``last`` the latest time in each cell in each period and the earliest in the first.
    ``paths`` are, per
    dimension, ``(name, source, column, loader, steps, filters)``, and ``facts`` are ``(source,
    text)``. ``options`` are ``(segments, depth, target share of the gross movement, budget in milliseconds,
    threads, whether the rows' own history is stated)``. A limit out of range, a formula with no
    sum or that is undefined in a period, or columns of different lengths, raise ``ValueError``."""

def simulate_parse(text: str) -> str:
    """The statements of an intervention (``konstruct simulate``) as a JSON list: ``kind`` (``scale``,
    ``drop``, ``recode``, ``shift`` or ``grow``), ``subject``, ``share``, ``conditions`` and ``detail``.
    Raises ``ValueError``, saying what is not the grammar and where, for text that is not it or
    that is too long, too deep or too wide."""

def simulate_apply(
    data: TwinData, text: str, targets: str, seed: int, max_rows: int, max_cells: int
) -> tuple[TwinData, str]:
    """Apply the intervention ``text`` to a copy of ``data``. ``targets`` is a JSON list with the
    ``table`` and ``column`` each statement names, resolved against the twin's plan; ``seed`` orders
    the rows a share is taken from. No statement may leave the twin with more than ``max_rows`` rows or
    ``max_cells`` values in all. Returns the changed twin and a JSON report (the rows each statement
    selected, changed and took out of each table). Raises ``ValueError`` for a change that cannot be
    made exactly."""

def simulate_compare(baseline: list[list[float | None]], simulated: list[list[float | None]]) -> str:
    """For each metric, its value on each run's baseline twin and on the same twin after the
    intervention, compared as JSON: the means with 95% intervals, the within-run change and its
    share of the baseline, whether it moved and whether the interval leaves out zero; null where
    no run has both values."""

def heal_parse(text: str) -> str:
    """The statements of a change to a source table (``konstruct heal``) as a JSON list: ``kind``
    (``rename``, ``replace``, ``move`` or ``recode``), ``table``, ``column``, ``subject`` and what the
    kind adds (``to``, ``expr`` and ``reads``, ``target`` and ``via``, or ``from`` and ``to``). Raises
    ``ValueError``, saying what is not the grammar and where, for text that is not it or is too long."""

def heal_rewrite(sql: str, changes: str, catalog: str) -> str:
    """The edits that make the SQL ``sql`` read changed tables in their new shape and give what it
    gave before. ``changes`` are the statements as :func:`heal_parse` gives them, each with its table's
    ``key`` (as lower-case parts) and ``column``; ``catalog`` lists ``{parts, columns}`` of the tables
    whose columns are known. JSON: the ``statements`` of the text, each with its byte span, the
    ``hits`` found and a ``refusal`` when it cannot be rewritten, and the ``edits`` (``start``,
    ``end``, ``old``, ``new``, ``statement``) of the statements that can."""

def heal_transform(changes: str, tables: str) -> str:
    """The SQL that turns a twin of the old shape into one of the new: ``before`` (run on both
    shapes, so both read the same rows), ``after`` (the new shape), the ``checks`` the old twin must
    pass (each a query that gives 0) and the ``coverage`` queries that count the rows the change
    touches. ``tables`` are the twin's ``{name, columns: [[name, type], ...]}``. Raises ``ValueError``
    for a twin that cannot hold the change."""

def relation_key(*parts: str | None) -> str:
    """Canonical, case-insensitive key for a warehouse relation, e.g. ``jaffle.main.orders``."""

def file_key(format: str, paths: list[str]) -> str:
    """The relation key of the files a table function reads (``read_parquet('data/*.parquet')``):
    ``file.<format>.<paths>``, each path a :func:`key_part` with ``,`` written ``%2c``, joined by
    ``,``, so that two reads of the same files have one key and no other files share it."""

def key_part(text: str) -> str:
    """``text`` as one part of a relation key, in lower case: ``.``, ``#``, ``%`` and the quotes
    and brackets a key's parts are stripped of are written ``%`` and two hexadecimal digits."""

class Node:
    __dataclass_fields__: ClassVar[dict[str, Field[Any]]]
    __match_args__: ClassVar[tuple[str, ...]] = (
        'id',
        'kind',
        'name',
        'parent',
        'relation',
        'description',
        'data_type',
        'path',
        'origins',
        'attrs',
    )
    """A node of the graph."""

    id: str
    """A unique id, such as ``model.<package>.<name>``, ``table.<relation>``, ``<relation id>#<column>``, ``task.<dag>.<task>``, ``looker.view.<view>``, ``powerbi.table.<model>.<table>`` or ``term.<slug>``."""
    kind: NodeKind
    """What the node is."""
    name: str
    """Its own name."""
    parent: str | None
    """For a column, its relation's id."""
    relation: str | None
    """For a relation, its lower-case warehouse name, such as ``shop.main.orders``."""
    description: str | None
    """Description from dbt, the warehouse or definitions.yml."""
    data_type: str | None
    """Column type."""
    path: str | None
    """The file that defines it, relative to the project."""
    origins: list[str]
    """Inputs it came from."""
    attrs: dict[str, Any]
    """Everything else, such as expressions, conditions, schedules, usage and term fields."""

    def __replace__(self, **changes: Any) -> Self: ...
    def __init__(
        self,
        id: str,
        kind: NodeKind,
        name: str,
        parent: str | None = None,
        relation: str | None = None,
        description: str | None = None,
        data_type: str | None = None,
        path: str | None = None,
        origins: list[str] | None = None,
        attrs: dict[str, Any] | None = None,
    ) -> None: ...
    def to_dict(self) -> dict[str, Any]: ...
    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Node: ...

class Edge:
    __dataclass_fields__: ClassVar[dict[str, Field[Any]]]
    __match_args__: ClassVar[tuple[str, ...]] = ('source', 'target', 'kind', 'attrs')
    """An edge of the graph; ``konstruct.core.graph`` gives each kind's direction."""

    source: str
    """Source node id."""
    target: str
    """Target node id."""
    kind: EdgeKind
    """Edge kind."""
    attrs: dict[str, Any]
    """Details such as ``transform``, ``role``, ``verified`` and ``via``."""

    def __replace__(self, **changes: Any) -> Self: ...
    def __init__(
        self, source: str, target: str, kind: EdgeKind, attrs: dict[str, Any] | None = None
    ) -> None: ...
    @property
    def key(self) -> tuple[str, str, str]: ...
    def to_dict(self) -> dict[str, Any]: ...
    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Edge: ...

class Step:
    __dataclass_fields__: ClassVar[dict[str, Field[Any]]]
    __match_args__: ClassVar[tuple[str, ...]] = ('node', 'depth', 'via', 'previous')
    """One node reached by a traversal, with the edge that reached it."""

    node: Node
    """The node reached."""
    depth: int
    """Steps from the start."""
    via: Edge | None
    """The edge that reached it."""
    previous: str | None
    """The id of the node it was reached from."""

    def __replace__(self, **changes: Any) -> Self: ...
    def __init__(self, node: Node, depth: int, via: Edge | None, previous: str | None) -> None: ...

class Graph:
    """The nodes and edges of a project and the questions asked of them."""

    nodes: dict[str, Node]
    warnings: list[str]
    meta: dict[str, Any]

    @property
    def _versions(self) -> dict[IndexBasis, int]:
        """For each basis an index can have, a version bumped whenever that part of the graph
        changes; each cached index records the version it was made from."""
    @property
    def _indexes(self) -> dict[str, tuple[int, Any]]:
        """The indexes made so far, each with the version it was made from."""
    @property
    def _in_file(self) -> bool:
        """Whether the edges are still in the file the graph was read from, not yet Python objects."""

    def __init__(self) -> None: ...
    def add_node(self, node: Node) -> Node:
        """Add a node, or merge it into an existing node with the same id."""
    def add_column(
        self,
        parent: Node,
        name: str,
        *,
        data_type: str | None = None,
        description: str | None = None,
        origin: str | None = None,
        attrs: dict[str, Any] | None = None,
    ) -> Node: ...
    def add_edge(self, source: str, target: str, kind: EdgeKind, **attrs: Any) -> Edge | None:
        """Add an edge, or merge ``attrs`` into an existing one of the same kind between the same nodes. Self-loops are ignored and return None."""
    def remove_edge(self, edge: Edge) -> None: ...
    def changed(self) -> None:
        """Note that nodes or edges were edited in place (a name, a relation key, an edge's
        ``role``), so the indexes queries use are made again."""
    def indexed(self, name: str, build: Callable[[Graph], _Index], *, basis: IndexBasis = 'graph') -> _Index:
        """The index ``name`` that ``build`` makes from the graph, kept until what it is made from
        changes: anything in the graph (``'graph'``), a node (``'nodes'``, for an index that reads
        no edges) or a relation (``'relations'``)."""
    def warn(self, message: str) -> None: ...
    @property
    def edges(self) -> list[Edge]: ...
    def out_edges(self, node_id: str, kind: str | None = None) -> list[Edge]:
        """Edges leaving ``node_id``, optionally only of one kind."""
    def in_edges(self, node_id: str, kind: str | None = None) -> list[Edge]:
        """Edges arriving at ``node_id``, optionally only of one kind."""
    def node_for_relation(self, key: str) -> Node | None:
        """The node SQL naming this relation refers to (see RELATION_PRIORITY)."""
    def nodes_for_relation(self, key: str) -> list[Node]:
        """Every node that describes this relation, the preferred one first."""
    def node_for_reading(self, name: str) -> Node | None:
        """The relation a name in canonical text stands for, whether the relation itself or one
        reading of it (see :func:`split_reading`)."""
    def shared_relations(self) -> Iterator[tuple[str, list[Node]]]: ...
    def relations(self) -> Iterator[Node]: ...
    def guessed_relations(self) -> list[str]:
        """The relations whose columns in the graph may not be all they have: the build marks a
        relation ``columns_guessed`` unless the warehouse or a dbt catalog lists its columns, or SQL
        that writes it selects them without a star it cannot expand."""
    def built(self, relation: Node) -> bool:
        """Whether something in the graph builds ``relation``: a model, seed or snapshot, a file of
        its own, a task, or SQL that gives its columns expressions. A source, or a table the graph
        only reads, is not built."""
    def columns_of(self, node_id: str) -> list[Node]:
        """The columns of a relation, in their order."""
    def column(self, parent_id: str, name: str) -> Node | None:
        """The column ``name`` of the relation ``parent_id``, or None."""
    def parent_of(self, node: Node) -> Node | None:
        """A column's relation, or None for anything else."""
    def label(self, node: Node) -> str:
        """Short human label: ``orders.amount`` for a column, ``orders`` for a relation."""
    def resolve(self, ref: str) -> list[Node]:
        """Find the nodes a user reference such as ``orders.amount`` or ``stg_orders`` names."""
    def downstream_edges(self, node_id: str) -> Iterator[tuple[Edge, str]]:
        """Edges along which a change to ``node_id`` propagates, with the node they reach:
        ``feeds`` forwards, and ``derived_from``, ``tests`` and ``runs`` backwards."""
    def upstream_edges(self, node_id: str) -> Iterator[tuple[Edge, str]]:
        """Edges along which ``node_id`` depends on something, with the node they reach:
        ``feeds`` and ``runs`` backwards, and ``derived_from`` forwards."""
    def expand(self, node: Node) -> list[str]:
        """A relation stands for itself and all its columns; anything else for itself."""
    def impact(self, node: Node, max_depth: int | None = None) -> list[Step]:
        """Everything downstream of ``node``.

        A column reached through a join, filter or group-by (``role = "reference"``) is reported,
        but the walk does not continue from the whole relation it reached, so one join key does
        not mark every downstream column as affected. For a column, the exposures that use and
        the tasks that read or run each affected relation are reported too, and so are the tasks
        whose SQL an edge on the way came from (an Airflow SQL task, a Dagster asset). Tests and
        the tasks that run a node are reported, not walked through.
        """
    def trace(self, node: Node, max_depth: int | None = None) -> list[Step]:
        """Everything upstream of ``node``. For a column, the tasks that build each relation on the
        way (including the column's own) are reported too."""
    def fed_by_columns_of(self, consumer: str, relation: str) -> bool:
        """Whether ``consumer`` (a Looker view, say) records which of ``relation``'s columns it
        reads, so a column reaches it only through its own edge, and walks do not pass it every
        column of ``relation``."""
    def path(self, start: Node, end: Node) -> list[Step]:
        """Shortest path from ``start`` to ``end``, following data flow in either direction: downstream
        if there is a path that way, else upstream, else either way through ``contains`` and
        ``precedes`` too. Of several paths of the same length, each step takes the neighbour whose
        id sorts first, so the same path is found whatever order the build added the edges in."""
    def to_dict(self) -> dict[str, Any]:
        """The graph as plain data: ``format_version``, ``meta``, ``nodes``, ``edges`` and ``warnings``."""
    @classmethod
    def from_dict(cls, data: dict[str, Any], source: str = 'the graph') -> Graph:
        """The graph in ``data``, as ``to_dict`` writes it in this or any earlier format.

        Raises:
            konstruct.FormatError: A newer Konstruct wrote ``data`` (``source`` names it).
        """
    def write(self, path: Path) -> None:
        """Write the graph to ``path`` as JSON (``graph.json``)."""
    @classmethod
    def read(cls, path: Path) -> Graph:
        """Load a graph from a ``graph.json`` file, written by this or any earlier Konstruct.

        Raises:
            json.JSONDecodeError: The file is not JSON; the message says where and why.
            konstruct.FormatError: A newer Konstruct wrote it, it is not a graph, or it is larger
                than 2 GiB.
        """
    @classmethod
    def from_json(cls, data: bytes, source: str = 'the graph') -> Graph:
        """The graph in ``data``, the bytes of a ``graph.json``, as ``read`` reads a file.

        Raises:
            json.JSONDecodeError: ``data`` is not JSON; the message says where and why.
            konstruct.FormatError: A newer Konstruct wrote it, it is not a graph, or it is larger
                than 2 GiB (``source`` names it).
        """
    def stats(self) -> dict[str, int]: ...

class HclFailure(Exception):
    """A text that is not HCL the reader understands. ``args`` is ``(problem, line)``;
    ``konstruct.inputs.hcl`` raises ``HclError`` from it."""

    args: tuple[str, int]

@final
class Ref:
    """An HCL expression Terraform evaluates, kept as its text."""

    __dataclass_fields__: ClassVar[dict[str, Field[Any]]]
    __match_args__: ClassVar[tuple[str, ...]]
    @property
    def text(self) -> str: ...
    def __init__(self, text: str) -> None: ...
    def __eq__(self, other: object) -> bool: ...
    def __hash__(self) -> int: ...
    def __reduce__(self) -> tuple[Any, ...]: ...

class Block:
    """An HCL block such as ``resource "fivetran_connector" "pg" { ... }``."""

    __dataclass_fields__: ClassVar[dict[str, Field[Any]]]
    __match_args__: ClassVar[tuple[str, ...]]
    type: str
    labels: list[str]
    line: int
    arguments: dict[str, Any]
    """Its arguments written as attributes (``service = "postgres"``)."""
    blocks: list[Block]
    def __init__(
        self,
        type: str,
        labels: Iterable[str],
        line: int,
        arguments: dict[str, Any] | None = None,
        blocks: list[Block] | None = None,
    ) -> None: ...
    def block(self, type: str) -> Block | None:
        """The first nested block of a type."""
    def __eq__(self, other: object) -> bool: ...
    def __copy__(self) -> Self: ...
    def __deepcopy__(self, memo: dict[int, Any]) -> Self: ...
    def __reduce__(self) -> tuple[Any, ...]: ...

def guard_check(
    template: str, question: str, values: list[tuple[str, float]], constants: list[str] = ...
) -> dict[str, Any]:
    """An answer written with references to computed values: rendered, with each number written by
    hand that the question does not hold refused, and each reference to one of ``constants`` (keys
    of values a query states) refused unless the question states its value (``rendered``,
    ``references``, ``refused``, ``excluded``, ``quoted``). ``ValueError`` past the guard's limits."""

def guard_trace(
    text: str, question: str, values: list[tuple[str, float]], constants: list[str] = ...
) -> list[dict[str, Any]]:
    """Each number of a text with what backs it: a computed value, two values of one column
    combined, a constant of a query, the question, or nothing. ``ValueError`` past the guard's
    limits."""

def guard_scan(text: str) -> list[dict[str, Any]]:
    """Every token of a text that looks like a number: what it states, or why it states none."""

def hcl_parse(text: str, max_digits: int = 4300) -> list[Block]:
    """The top-level blocks of an HCL file, as Terraform resource arguments use it: values for
    what is written out, a ``Ref`` for an expression Terraform evaluates. Raises
    :class:`HclFailure` for text it does not understand, ``RecursionError`` for blocks or
    expressions nested more than 1000 levels, ``MemoryError`` for a text over 16 MiB and
    ``ValueError`` for an integer of more than ``max_digits`` digits (0 for no limit)."""

class YamlFailure(Exception):
    """A YAML text that cannot be read. ``args`` is ``(stage, context, context_mark, problem,
    problem_mark)``: the stage that refused it (``reader``, ``scanner``, ``parser``,
    ``composer``, ``constructor``, ``unreadable`` or ``limit``), what it was doing and where that began, the
    problem and where it is; a mark is ``(index, line, column)``. ``konstruct.core.yamlio`` raises
    the PyYAML exception of the same stage from it."""

    args: tuple[str, str | None, tuple[int, int, int] | None, str, tuple[int, int, int] | None]

def yaml_load(
    source: str | bytes,
    lines: bool = False,
    max_values: int = 1_000_000,
    max_depth: int = 250,
    digits: int = 4300,
) -> Any:
    """The value of the YAML document ``source``, read as PyYAML's ``safe_load`` reads it (YAML
    1.1), None for an empty one. Raises :class:`YamlFailure` for text that cannot be read: not
    YAML, not UTF-8 or UTF-16, a value its tag cannot make, an unpaired surrogate, an integer of
    more than ``digits`` digits, nesting past ``max_depth`` (aliases expanded), or aliases that add
    more than ``max_values`` values. With ``lines`` every mapping is a dict of string keys with
    the line it starts on, from one, as ``__line__``."""

def yaml_load_all(
    source: str | bytes,
    lines: bool = False,
    max_values: int = 1_000_000,
    max_depth: int = 250,
    digits: int = 4300,
) -> list[Any]:
    """The value of each document of the stream ``source``, an empty document left out, each read
    as :func:`yaml_load` reads one. The values aliases add are one budget of ``max_values`` for
    the whole stream."""

def odcs_export(facts: str) -> str:
    """ODCS 3.2 data contracts, as a stream of YAML documents, from the facts (a JSON document) that
    ``konstruct.outputs.odcs.facts`` gathers. Raises ``ValueError`` when the facts are malformed (a lone
    surrogate in a name is refused) or hold no model with an entity or a measure."""

def odcs_check(facts: str, contracts: str) -> str:
    """The result, as JSON, of testing the claims of the ODCS contracts (a JSON array of the parsed
    documents) against the facts. Raises ``ValueError`` when either is not JSON (a lone surrogate
    is refused) or a document is not a data contract."""

WORLD_MAX_CONDITION: int
"""The longest condition on a metric's rows a world holds in full, in characters."""

@final
class Formulas:
    """The composed formulas of one graph's columns, by digest.

    A column's digest covers everything its composed formula depends on: the dialect, its
    expression and each edge to the columns it is derived from, with their own digests, and for a
    source column, its relation's full name and its name. Two graphs give a column the same digest
    exactly when its formula's whole way to source is the same, and a column renamed, or one that
    only passes another on, keeps its input's. The text, with full relation names, is composed only
    when asked for (:meth:`word`)."""

    def __init__(self, graph: Graph, explainer: Any = None) -> None: ...
    @property
    def graph(self) -> Graph: ...
    @property
    def explainer(self) -> Any:
        """What composes a column's text (``konstruct.analysis.explain.Explainer``)."""

    @property
    def digests(self) -> dict[str, str]:
        """The digest of each column made so far, by the column's id."""

    @property
    def labels(self) -> dict[str, Node]:
        """The column each property label of the world stood for: a label can name more than one
        column of the graph (a model and the source it reads)."""

    @property
    def dialect(self) -> str | None:
        """The dialect the expressions are read in, which is part of what they mean."""

    def digest(self, column: Node) -> str:
        """The digest of ``column``'s formula."""

    def word(self, column: Node, texts: dict[str, str]) -> None:
        """Add ``column``'s composed formula to ``texts`` under its digest."""

    def text(self, label: str, texts: dict[str, str]) -> None:
        """:meth:`word` for the property column a world called ``label``, when it had one."""

def condition_id(text: str) -> str:
    """The id a world holds a condition under: the same text has the same id in every world."""

def bounded_condition(text: str) -> str:
    """``text`` (``WHERE: ...``), or, past ``WORLD_MAX_CONDITION`` characters, its clause and the
    digest of what follows it."""

def world_evidence(items: Iterable[str]) -> list[str]:
    """Evidence by its kind, without the file and line it was found in, and without the count of
    lineage edges ``konstruct verify`` confirmed, each kind once, in the order found."""

def unique_keys(name: str, metrics: Iterable[Mapping[str, Any]]) -> list[str]:
    """Keys for the metrics that share ``name``, made from what each is, so the same metrics get
    the same keys whatever order they are found in: the name alone for one, then with its source,
    then with its entity and columns too, then with all its facts."""

def world_resolved(facts: dict[str, Any], conditions: Mapping[str, str]) -> dict[str, Any]:
    """A metric's ``facts`` with its ``rows``, and each column's, as the conditions' texts, not
    their ids."""

def world_diff(
    a: Any, b: Any
) -> list[tuple[str, str, str, Any, Any, dict[str, tuple[Any, Any]], str | None]]:
    """What changed from world ``a`` to world ``b`` (``konstruct.semantics.world_facts.World``), by
    kind and then by name, as rows of ``(kind, name, status, before, after, fields,
    renamed_from)``."""

def world_of(
    graph: Graph,
    ontology: Any = None,
    root: Path | None = None,
    previous: Any = None,
    formulas: Formulas | None = None,
    every: bool = True,
) -> dict[str, Any]:
    """The facts of the world of ``graph``, as the arguments of
    ``konstruct.semantics.world_facts.World``: its ontology's entities and relationships, each
    entity's properties with the digest of their composed formulas, and every metric, proposals
    included, with the conditions on its rows, its trust and its approvals. A property's text is
    composed only where its digest differs from ``previous``'s, or with no ``previous``, for every
    column unless ``every`` is false."""

class ColumnSketch:
    """What the join search knows of a column: its smallest hashes, row and distinct counts."""

    @property
    def rows(self) -> int:
        """The non-null values read, repeats included."""

    @property
    def nulls(self) -> int: ...
    @property
    def distinct(self) -> float:
        """The distinct values: exact when ``exact``, else an estimate."""

    @property
    def distinct_error(self) -> float:
        """The relative standard error of ``distinct``; 0 when exact."""

    @property
    def exact(self) -> bool: ...
    @property
    def truncated(self) -> bool:
        """Whether the source stopped at its row limit."""

    @property
    def integer(self) -> bool: ...
    @property
    def unique(self) -> bool:
        """Whether the column is a key: its rows are distinct values, or nearly so when estimated."""

    @property
    def strictly_unique(self) -> bool:
        """Whether the column was read whole and no value repeats."""

    @property
    def joinable(self) -> bool:
        """Whether most of its values are of a kind a join is made on (not floats, booleans or dates)."""

    @property
    def uniqueness(self) -> float: ...

class SketchBuilder:
    """Reads a column's values into a :class:`ColumnSketch`."""

    def __init__(self, k: int = 2048) -> None: ...
    def add_rows(self, rows: Iterable[Any], column: int = 0) -> None:
        """Adds the value at ``column`` of every row (a tuple), or the row itself when it is not
        one. An integer and the text of the same integer are one value; None is null."""

    def finish(self, truncated: bool = False) -> ColumnSketch:
        """The sketch; ``truncated`` says the rows stopped at a limit."""

def sketch_csv(
    root: StrPath,
    relative: str,
    *,
    k: int = 2048,
    rows: int = 1_000_000,
    bytes: int = 536_870_912,
    delimiter: str | None = None,
    header: bool = True,
) -> list[tuple[str, ColumnSketch]] | None:
    """The columns of the CSV file at ``relative`` under ``root``, each a name and its sketch;
    None when it is no regular file under real directories, or no CSV."""

class FoundJoin:
    """A join the data supports; ``referring`` and ``key`` index the columns searched."""

    referring: int
    key: int
    containment: float
    low: float
    high: float
    sample: int
    exact: bool
    coverage: float
    cardinality: str
    affinity: float
    score: float
    confidence: str
    alternatives: int
    key_truncated: bool

class JoinStats:
    """What each stage of the search kept."""

    columns: int
    referring: int
    keys: int
    pairs: int
    after_cardinality: int
    after_probe: int
    compared: int

def find_joins(
    columns: list[tuple[str, str, ColumnSketch]],
    *,
    min_containment: float = 0.95,
    key_uniqueness: float = 0.98,
    min_distinct: float = 2.0,
    use_names: bool = True,
) -> tuple[list[FoundJoin], JoinStats]:
    """The joins the data supports among ``columns`` (each a relation key, a name and a sketch),
    best first."""

def sketch_containment(
    inner: ColumnSketch, outer: ColumnSketch
) -> tuple[float, float, float, int, bool] | None:
    """The share of ``inner``'s distinct values found in ``outer``: the estimate, the ends of its
    95% interval, the distinct values it rests on and whether it is exact; None when none can be
    judged."""

@final
class NodeSearch:
    """Every node of a graph, indexed for ranked word search: what ``Graph.indexed`` keeps for the
    questions of :mod:`konstruct.analysis.query`."""

    def __init__(self, graph: Graph) -> None: ...
    @property
    def nodes(self) -> list[Node]:
        """The graph's nodes, in the order of the index's ordinals."""

    @property
    def core(self) -> SearchIndex:
        """The native index."""

def item(graph: Graph, node: Node, step: Step | None = None, **extra: Any) -> Item:
    """``node`` as a result of a question, with how a walk reached it and the fields in ``extra``."""

def resolve_one(graph: Graph, reference: str) -> Node:
    """The one node ``reference`` names; raises ``QueryError`` when it names none or several."""

def suggest(graph: Graph, reference: str, limit: int = 3) -> list[str]:
    """Names ``reference`` may have meant, closest first."""

def walk(graph: Graph, reference: str, downstream: bool, max_depth: int | None = None) -> Walk:
    """Everything downstream (impact) or upstream (trace) of the node ``reference`` names."""

def path(graph: Graph, start: str, end: str) -> PathResult:
    """The shortest connection between the nodes two references name."""

def search_nodes(graph: Graph, text: str, limit: int = 20, kinds: list[str] | None = None) -> list[Node]:
    """The nodes that match the words of ``text``, best first."""

def search(graph: Graph, text: str, limit: int = 20, kinds: list[str] | None = None) -> SearchResult:
    """The nodes that match the words of ``text``, best first, each with its score."""

def list_nodes(graph: Graph, kinds: list[str] | None = None) -> Listing:
    """Every node of the given kinds (relations by default), sorted by kind then label."""

def define(graph: Graph, reference: str) -> Definitions:
    """The business terms ``reference`` names, or the terms that define the node it names."""

def term_definition(graph: Graph, node: Node) -> TermDefinition:
    """One business term: what it means, who owns it and the columns that hold it."""

def describe(graph: Graph, reference: str) -> Description:
    """One node in detail: columns, tests, neighbours and, for tasks, what they run."""

def query(graph: Graph, question: str, limit: int = 8, depth: int = 1) -> QueryResult:
    """The most relevant nodes for a free-text question and their neighbourhood."""

class GlossaryTerm:
    """A term of a glossary, ready to become a definition."""

    name: str
    text: str
    """Its description, definition and formula, as one text."""
    path: str
    line: int
    synonyms: list[str]
    uses: list[str]
    """The terms it is built from, by name: glossary terms and terms of definitions.yml."""

class GlossaryRead:
    """What reading glossary files gave."""

    terms: list[GlossaryTerm]
    problems: list[str]
    counts: list[tuple[int, int]]
    """For each file, the entries it held and the terms kept."""

GLOSSARY_EXTENSIONS: list[str]
"""The extensions of the glossary files the core reads: ``jsonl``, ``ndjson``, ``yml``, ``yaml``, ``csv``, ``tsv``."""
GLOSSARY_MAX_BYTES: int
"""The largest glossary file the core reads."""

def glossary_slug(name: str) -> str:
    """The node id suffix of a term name: runs of anything but a lower-case ASCII letter or digit are one
    ``_``, none at the ends, and ``term`` for a name with none. A name may not hold a lone surrogate."""

def glossary_read(files: list[tuple[str, bytes]], existing: list[tuple[str, list[str], str]]) -> GlossaryRead:
    """Reads glossary files, given as (path, bytes), against the terms of definitions.yml, given as
    (name, synonyms, where). The format of each is its extension: ``.jsonl``, ``.ndjson``, ``.yml``,
    ``.yaml``, ``.csv`` or ``.tsv``. A term whose name definitions.yml has is left out and reported, and a
    ``uses`` that names no term, a term that uses itself and a cycle of ``uses`` are problems."""

USAGE_DATABRICKS_REDACTED: str
"""What Databricks shows in place of the text of a statement it withholds."""

def usage_snowflake_sql(days: int, exclude_users: list[str], base: bool) -> str:
    """The query that counts the columns read over ``days`` days from Snowflake's access history,
    of the objects as queried or, with ``base``, of the underlying tables."""

def usage_databricks_sql(days: int, exclude_users: list[str]) -> str:
    """The query that counts the columns read from Databricks' column lineage."""

def usage_bigquery_sql(
    project: str, region: str, days: int, exclude_users: list[str], max_queries: int
) -> str:
    """The query that lists the distinct query texts of a BigQuery project's jobs."""

def usage_snowflake_history_sql(days: int, exclude_users: list[str], max_queries: int) -> str:
    """The query that lists the distinct query texts of Snowflake's query history."""

def usage_databricks_history_sql(days: int, exclude_users: list[str], max_queries: int) -> str:
    """The query that lists the distinct statement texts of Databricks' query history."""

def usage_aggregate(
    rows: Iterable[tuple[str, str | None, int]], parse: Callable[[str], list[tuple[str, str]]]
) -> list[tuple[str, str, int, int]]:
    """Runs and distinct users per column, as ``(relation, column, queries, users)`` in order. ``parse``
    gives the columns a query text reads and is called once per distinct text; a text it raises an
    ``Exception`` for is skipped, as is a row with no text."""

def usage_history(
    rows: Iterable[tuple[Any, Any, Any]], redacted: str | None = None
) -> tuple[list[tuple[str, str | None, int]], int, list[str]]:
    """The queries shown, the runs withheld (texts equal to ``redacted`` once stripped) and the notes
    on them, from ``(text, user, runs)`` rows; rows with no text are dropped."""

SEEDFILES_DATABASE: str

def seedfiles_find(graph: Graph, root: str | PathLike[str]) -> list[tuple[str, str, str, dict[str, str]]]:
    """The dbt seeds of the graph that are regular CSV files inside ``root``, as ``(relation,
    path, delimiter, column types)``."""

def seedfiles_read(root: str | PathLike[str], relative: str, max_bytes: int) -> bytes:
    """The bytes of a file inside ``root`` opened without following a link; ``OSError`` for one
    that is not a regular file there or is larger than ``max_bytes``."""

def seedfiles_load(
    con: Any,
    root: str | PathLike[str],
    seeds: Mapping[str, Any],
    schema: str,
    memory_limit: str | None,
    directory: str | PathLike[str] | None,
    max_bytes: int,
    max_total: int,
) -> tuple[dict[str, str], dict[str, str]]:
    """The seeds read into tables of ``schema`` in a DuckDB connection, and the reason each seed
    left out was."""

LAYOUT_PALETTE: dict[str, str]
LAYOUT_UNICODE_VERSION: str

_Run = tuple[str, str]

@final
class Text:
    """A line, or part of one, as runs of text that each have a role (``''`` for none). Its
    display width is kept as runs are added, so measuring it costs nothing."""

    whole: bool
    def __init__(self, *parts: str | _Run | Text, whole: bool = False) -> None: ...
    @classmethod
    def joined(cls, parts: Sequence[_Run], width: int, whole: bool = False) -> Text: ...
    @classmethod
    def of(cls, value: str) -> Text: ...
    def append(self, part: str | _Run | Text, role: str = '') -> Text: ...
    def __add__(self, other: str | _Run | Text) -> Text: ...
    def __len__(self) -> int: ...
    def __bool__(self) -> bool: ...
    @property
    def plain(self) -> str: ...
    @property
    def width(self) -> int: ...
    @property
    def parts(self) -> list[_Run]: ...
    def truncate(self, width: int, ellipsis: str) -> Text: ...
    def words(self) -> list[list[_Run]]: ...

@final
class Style:
    """How lines become a string: whether to colour, whether to draw with Unicode, and the width
    to fit (None for no limit)."""

    __dataclass_fields__: ClassVar[dict[str, Any]]
    colour: bool
    unicode: bool
    width: int | None
    def __init__(self, colour: bool = False, unicode: bool = False, width: int | None = None) -> None: ...
    @classmethod
    def plain(cls) -> Style: ...
    def glyph(self, name: str) -> str: ...
    def paint(self, value: str, role: str) -> str: ...
    def line(self, line: Text) -> str: ...
    def render(self, lines: Iterable[Text]) -> str: ...
    def fit(self, line: Text) -> Text: ...

_Cell = str | _Run | Text | None

class _Branch(Protocol):
    @property
    def label(self) -> _Cell: ...
    @property
    def facts(self) -> Sequence[_Cell]: ...
    @property
    def children(self) -> Sequence[_Branch]: ...

def layout_printable(value: object) -> str: ...
def layout_char_width(char: str) -> int: ...
def layout_width_of(value: str) -> int: ...
def layout_cut(value: str, width: int) -> str: ...
def layout_pad(value: str, width: int) -> str: ...
def layout_text(value: _Cell) -> Text: ...
def layout_plain_of(value: _Cell) -> str: ...
def layout_header(title: str, subject: str | Text, *meta: str | None) -> Text: ...
def layout_section(title: str, count: int | None = None) -> Text: ...
def layout_paragraph(
    style: Style, value: str | Text, *, indent: int = 2, hanging: int | None = None, role: str = ''
) -> list[Text]: ...
def layout_wrap(
    style: Style, body: Text, *, indent: int = 0, hanging: int = 0, first: Text | None = None
) -> list[Text]: ...
def layout_table(
    style: Style,
    rows: Iterable[Iterable[_Cell]],
    *,
    indent: int = 2,
    gap: int = 2,
    right: Iterable[int] = (),
    flex: int | None = None,
    cap: int | None = 48,
    headers: Iterable[str] | None = None,
    drop: Iterable[int] = (),
) -> list[Text]: ...
def layout_pairs(
    style: Style, rows: Iterable[tuple[str, _Cell]], *, indent: int = 2, width: int | None = None
) -> list[Text]: ...
def layout_tree(
    style: Style, root: _Branch, *, indent: int = 2, flex: int | None = None, drop: Iterable[int] = ()
) -> list[Text]: ...
def layout_bar(style: Style, share: float, width: int = 20) -> Text: ...
def layout_command(style: Style, value: str, *, indent: int = 2) -> list[Text]: ...
def layout_sql(value: str) -> Text: ...
def layout_formula(style: Style, value: str, *, indent: int = 2, lead: str = '= ') -> list[Text]: ...

SNAPSHOT_LFS_POINTER: bytes

class SnapshotListing:
    """A commit's listing from ``git ls-tree -r -z -l``, and what is decided from it as the
    tree is written (``konstruct.engine.snapshot.write_tree`` calls each method in turn)."""

    def __init__(self, stdout: bytes, scope: str) -> None: ...
    def keep(self, only: Callable[[str], bool] | None = None) -> list[str]: ...
    def pointers(self, changed: set[str]) -> list[bytes]: ...
    def settle(self, changed: set[str], pointed: dict[bytes, bytes]) -> tuple[list[str], list[str]]: ...
    def links(self, only: Callable[[str], bool] | None = None) -> list[bytes]: ...
    def follow(self, read: dict[bytes, bytes]) -> None: ...
    def plan(self, present: dict[str, bytes]) -> tuple[list[str], list[tuple[bytes, list[str]]]]: ...

def snapshot_attributes(stdout: bytes) -> set[str]: ...
def proof_commit(body: str, leaves: bytes, blind: bytes, seed: bytes | None = None) -> tuple[str, bytes]:
    """The proof of ``body`` (a JSON object: the metric, result, formula, lineage and code) over
    ``leaves`` (a JSON list of ``{rows, shares}``), as the proof's text and the holder's data file;
    signed with the 32-byte ``seed`` when given. ``blind`` is at least 16 random bytes that stay
    with the holder: each leaf's salt comes from it. Raises ``ValueError`` when a leaf does not bear
    out the formula, when the rows do not aggregate to the stated result or the input is
    malformed."""

def diligence_requested(request: str | None = None) -> str:
    """The KPIs a request (JSON with ``kpis``) asks for, or every standard KPI, as JSON: each with
    its key, title, names, question, unit, kind, standard definition, roles and scenarios."""

def diligence_bind(kpi: str, columns: str, values: str) -> str:
    """The binding, as JSON, of a KPI's roles to ``columns`` (a JSON list of ``{column, name}``)
    and of the kinds of a charge to ``values`` (JSON, the distinct values by column)."""

def diligence_deviations(kpi: str, binding: str, proof: str) -> str:
    """Each scenario of a KPI run through a proof's formula with a binding, as JSON."""

def diligence_assemble(manifest: str, proofs: str, seed: bytes | None = None) -> str:
    """The text of pack.json from a manifest and the proofs it names (``{path: text}``), signed
    with the 32-byte ``seed`` when given. Raises ValueError when a proof is missing or unreadable."""

def diligence_verify(
    pack: str,
    proofs: str,
    audits: str,
    expected_key: str | None = None,
    allow_unsigned: bool = False,
) -> str:
    """The counterparty's report on a pack, as JSON: its checks, a verdict per KPI and the
    headline."""

def proof_audit(
    proof: str,
    expected_key: str | None = None,
    accept: list[str] = ...,
    derived: str | None = None,
) -> str:
    """The checks of a proof, without data, as JSON: structure, id, signature (against the public
    key ``expected_key``, in hexadecimal, when given, which is never printed), that the shares,
    filters and result formula equal ``derived`` (a JSON object the composed formula gives), that
    the sum tree aggregates to the result, and that every share and filter can be evaluated, unless
    its category (or ``*``) is in ``accept``. The result formula is always derived. A missing
    ``derived`` fails the derivation."""

def proof_request(proof: str, leaves: int, points: int, seed: bytes) -> str:
    """A request, as JSON, for ``leaves`` leaves chosen uniformly and ``points`` points of the
    total mass, drawn from the auditor's ``seed`` (16 to 64 bytes). Raises ``ValueError`` when
    ``proof`` is not a proof."""

def proof_open(request: str, data: bytes) -> tuple[str, list[int]]:
    """The holder's openings of a request, as JSON, from the data file the proof was made with,
    and the indices of the leaves opened. Raises ``ValueError`` when the data is not the committed
    rows."""

def proof_check_openings(
    proof: str, request: str, openings: str, accept: list[str] = ..., derived: str | None = None
) -> str:
    """The checks, as JSON, of the openings of a request against a proof: each leaf against the
    commitment, each point of the total against the leaf that covers it, and each share and filter
    recomputed."""

def proof_miss_probability(leaves: int, bad: int, sample: int) -> float:
    """The chance that a sample of ``sample`` of ``leaves`` leaves, drawn without replacement,
    holds none of the ``bad`` bad ones."""

def proof_sample_size(leaves: int, bad: int, confidence: float) -> int | None:
    """The smallest sample that finds one of ``bad`` bad leaves with at least ``confidence``, or
    None when there are none to find."""

def proof_seed(text: str) -> bytes:
    """A signing key's 32 bytes from its 64 hexadecimal digits."""

HANDSHAKE_MAX_SET: int
"""The most identifiers, padding included, a handshake file may hold."""
HANDSHAKE_MAX_VALIDITY: int
"""The most seconds an offer may be valid for."""
HANDSHAKE_MAX_FILE_BYTES: int
"""The largest handshake file read, in bytes."""
HANDSHAKE_MAX_SUM: int
"""The largest total a handshake sum can carry, in the values' unit."""
HANDSHAKE_FORMAT_VERSION: int
"""The version of the handshake files this reads and writes."""

class HandshakeFailure(Exception):
    """A handshake step that was refused. ``args`` is ``(kind, message)``; ``konstruct.analysis.handshake``
    raises ``HandshakeError`` from it."""

    args: tuple[str, str]

def handshake_definitions(facts: list[tuple[str, list[str]]]) -> dict[str, str]:
    """The definitions a side states, each as a SHA-256 of its normalised wording, by name."""

def handshake_normalise(spec: str, value: str) -> str | None:
    """``value`` as the normaliser ``spec`` writes it, or None when it is not an identifier of that kind."""

def handshake_start(
    keys: list[str],
    *,
    entity: str,
    key: str,
    normaliser: str,
    state_path: str,
    sum_metric: str | None = None,
    definitions: dict[str, str] | None = None,
    pad: int = 1000,
    min_overlap: int = 10,
    valid_for: int = 604_800,
    deadline: int = 3600,
) -> dict[str, Any]:
    """The offer's text and the facts of it; the state file is created new with mode 0600."""

def handshake_answer(
    offer_path: str,
    keys: list[str],
    *,
    state_path: str,
    values: list[int] | None = None,
    normaliser: str | None = None,
    sum_metric: str | None = None,
    scale: int = 0,
    definitions: dict[str, str] | None = None,
    pad: int = 1000,
    min_overlap: int = 10,
    deadline: int = 3600,
) -> dict[str, Any]:
    """The answer's text and the facts of it; the state file is created new with mode 0600."""

def handshake_peek(path: str) -> dict[str, Any]:
    """What an offer file says, read before it is answered."""

def handshake_kind(path: str) -> str:
    """``offer``, ``answer`` or ``receipt``."""

def handshake_finish(
    path: str, state_path: str, *, share: bool = False, deadline: int = 3600
) -> dict[str, Any]:
    """Finishes with an answer or a receipt; the state file stays until it is discarded."""

def handshake_discard(state_path: str) -> None:
    """Overwrites a state file with zeros and removes it."""

# The collateral pledge check (src/pledge/).

PLEDGE_KEY_FIELDS: dict[str, list[str]]
"""Each kind of key a schedule's asset can be known by, and the fields it is made of, in order."""
PLEDGE_FORMAT_VERSION: int
"""The version of the pledge files this reads and writes."""
PLEDGE_MAX_LISTED: int
"""The most findings of each kind a schedule's check lists."""
PLEDGE_MAX_RECEIPT_BYTES: int
"""The largest receipt read."""

def pledge_read(path: str, *, deadline: int = 3600) -> tuple[bytes, str]:
    """A schedule file's bytes and their SHA-256 (hexadecimal), read once from a regular file that
    is not a link, a device or a pipe."""

def pledge_normalise(kind: str, fields: list[str]) -> tuple[str | None, str | None, str | None]:
    """The key one asset's fields make for ``kind``, as ``(key, problem, warning)``."""

def pledge_check(
    specs: list[str],
    fields: list[list[list[str]]],
    rows: int,
    *,
    kind: str | None = None,
    kinds: list[str] | None = None,
    advanced: list[int] | None = None,
) -> dict[str, Any]:
    """What a schedule holds and what is wrong with it, read locally."""

def pledge_offer(
    digest: str,
    binding: str,
    specs: list[str],
    fields: list[list[list[str]]],
    rows: int,
    *,
    state_path: str,
    seed: bytes,
    kind: str | None = None,
    kinds: list[str] | None = None,
    advanced: list[int] | None = None,
    borrower: str | None = None,
    facility: str | None = None,
    sum: bool = True,
    reveal: bool = False,
    scale: int = 2,
    pad: int = 100,
    min_overlap: int = 1,
    valid_for: int = 604_800,
    deadline: int = 3600,
) -> dict[str, Any]:
    """The offer's text and the facts of it; the state file is created new with mode 0600."""

def pledge_peek(path: str, *, deadline: int = 3600) -> dict[str, Any]:
    """What a pledge offer says, read before it is answered."""

def pledge_kind(path: str, *, deadline: int = 3600) -> str:
    """``offer``, ``answer`` or ``receipt``."""

def pledge_answer(
    offer_path: str,
    digest: str,
    binding: str,
    specs: list[str],
    fields: list[list[list[str]]],
    rows: int,
    *,
    state_path: str,
    kind: str | None = None,
    kinds: list[str] | None = None,
    advanced: list[int] | None = None,
    facility: str | None = None,
    reveal: bool = False,
    scale: int | None = None,
    pad: int = 100,
    min_overlap: int = 1,
    deadline: int = 3600,
) -> dict[str, Any]:
    """The answer's text and the facts of it; the state file is created new with mode 0600."""

def pledge_finish(
    path: str, state_path: str, *, seed: bytes | None = None, deadline: int = 3600
) -> dict[str, Any]:
    """Finishes with an answer or a receipt; the state file stays until it is discarded."""

def pledge_verify(
    path: str, *, starter_key: str | None = None, answerer_key: str | None = None
) -> dict[str, Any]:
    """A receipt's checks, and what it says."""

def pledge_opens(commitment: str, opening: str, role: str, offer: str, digest: str, binding: str) -> bool:
    """Whether ``opening`` makes ``commitment``, made by ``role`` in the check of ``offer``, of the
    schedule whose bytes have ``digest``, read as ``binding`` says."""

# The attest ledger of agent runs (src/attest/).

ATTEST_FORMAT_VERSION: int
"""The version of the ledger and sample files this reads and writes."""
ATTEST_MAX_RECORD_BYTES: int
"""The largest run record read."""
ATTEST_MAX_SAMPLE: int
"""The most points or runs a sample may ask for."""
ATTEST_MIN_SEED: int
"""The fewest bytes a sampler's seed may have."""

def attest_seal(kind: str, issued: str, body: str) -> str:
    """A run record of a run of ``kind`` issued at ``issued`` (UTC, six digits of the second),
    around ``body``, the receipt's JSON, with every secret in its text taken out, its measured part
    and its digest."""

def attest_record(out_dir: str, kind: str, body: str) -> str:
    """Seal ``body``, the receipt of a run of ``kind`` issued now, into a new record in
    ``out_dir/runs/`` (neither a link), readable by its owner alone, and return its path."""

def attest_build(
    paths: list[str],
    start: str,
    end: str,
    *,
    seed: bytes | None = None,
    facts: dict[str, str] | None = None,
    deadline: int = 3600,
) -> dict[str, Any]:
    """The ledger of ``start`` to ``end`` over the run records in ``paths``, made now: its head and
    runs and, with ``seed``, its signed text, id and public key."""

def attest_verify(
    path: str,
    *,
    public_key: str | None = None,
    receipts: list[str] | None = None,
    facts: dict[str, str] | None = None,
    seed: bytes | None = None,
    ledger: str | None = None,
    deadline: int = 3600,
) -> dict[str, Any]:
    """The checks of a ledger or a sample, what it holds, and with ``facts`` the drift now; for a
    sample, with ``seed`` and ``ledger`` (a ledger file), that it was drawn with that seed from
    that ledger."""

def attest_sample(
    path: str,
    receipts: list[str],
    *,
    selection: str,
    size: int,
    seed: bytes,
    full: bool = False,
    deadline: int = 3600,
) -> dict[str, Any]:
    """A sample of the ledger at ``path``: its text and the runs drawn, each with its record's
    measured part and, with ``full``, the whole record."""

# The crew's memory (src/memory/).

class MemoryStore:
    """A content-addressed store of items pinned to facts by digest, in one directory."""

    def __init__(self, directory: str | PathLike[str]) -> None: ...
    @property
    def directory(self) -> Path: ...
    def add(self, kind: str, body: str, pins: list[tuple[str, str]], summary: str = '') -> tuple[str, bool]:
        """Stores an item; its id and whether it is new."""
    def body(self, id: str) -> str:
        """The body of an item as JSON text, checked against its id."""
    def entry(self, id: str) -> dict[str, Any] | None: ...
    def entries(self, statuses: list[str] | None = None) -> list[dict[str, Any]]: ...
    def live_keys(self) -> list[str]: ...
    def invalidate(self, current: dict[str, str | None]) -> dict[str, Any]:
        """Marks stale each fresh item a pin of which no longer holds its digest."""
    def apply(self, changes: list[tuple[str, str, str | None]]) -> dict[str, Any]: ...
    @staticmethod
    def diff(before: dict[str, str], after: dict[str, str]) -> list[tuple[str, str, str | None]]: ...
    def drop(self, id: str, reason: str) -> None: ...
    def supersede(self, old: str, new: str) -> None: ...
    def search(
        self, text: str, statuses: list[str] | None = None, limit: int = 20
    ) -> list[dict[str, Any]]: ...
    def observe(self, metric: str, value: float) -> None: ...
    def observed(self, metric: str) -> list[float]: ...
    def band(self, metric: str, width: float = 3.0) -> dict[str, Any] | None: ...
    def save(self) -> None: ...
    def __len__(self) -> int: ...

def memory_digest(data: str | bytes) -> str:
    """The hex SHA-256 of text or bytes."""

# The crew's redaction (src/crew/).

def crew_redact(text: str) -> tuple[str, int]:
    """The text with each secret replaced, and how many were."""

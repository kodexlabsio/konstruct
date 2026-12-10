"""Configuration: ``konstruct.toml`` (or ``[tool.konstruct]`` in ``pyproject.toml``) plus discovery.

Everything is optional. Without configuration Konstruct discovers dbt projects, Airflow DAG
files, SQL files, DuckDB files and the warehouse each dbt profile points at.

Example ``konstruct.toml``::

    dialect = "postgres"                  # default: dbt manifest, warehouse, profile, repository's files
    default_catalog = "analytics"         # for unqualified tables in Airflow and SQL files
    default_schema = "public"
    exclude = ["scratch/**"]
    repositories = ["../marketing"]       # other repositories built into the same graph

    [dbt]
    projects = ["transform"]              # default: every dbt_project.yml found
    run = true                            # run `dbt docs generate` when stale, once trusted
    target = "prod"                       # target.name for models Konstruct renders; default:
                                          # DBT_TARGET, else the profile's target, else prod
    vars = { claims_enabled = true }      # what var() gives, over dbt_project.yml, as
                                          # `dbt build --vars` does; --vars goes over these

    [airflow]
    dags = ["orchestration/dags"]         # files or directories; default: discovered

    [sql]
    paths = ["sql/**/*.sql"]              # default: discovered *.sql outside dbt projects

    [definitions]
    paths = ["definitions.yml"]           # business terms; default: every definitions.yml

    [glossary]
    paths = ["glossary.csv"]              # a glossary of business terms (.jsonl, .yml, .csv); default:
                                          # every glossary.* and *.glossary.* file

    [ossie]
    paths = ["semantic/"]                 # Apache Ossie models; default: every *.ossie.yaml

    [plugins]
    enabled = ["konstruct-yaml-pipelines"] # installed plugins this project runs; default: none

    [ingestion]
    paths = ["pipelines/", "meltano.yml"] # loader configuration; default: discovered

    [usage]                               # column usage from query history (off by default)
    enabled = true                        # Snowflake, BigQuery and Databricks warehouses
    days = 90
    exclude_users = ["DBT_SERVICE"]       # leave out pipeline accounts

    [categories]                          # the values of low-cardinality text columns, from DuckDB and Postgres
    columns = ["orders.status"]           # read only these columns (patterns); needs `konstruct trust`
    max_values = 20                       # the most distinct values a category column may have
    max_rows = 100000                     # rows read of each table
    seconds = 30                          # time for the whole build's reads

    [[warehouse]]
    type = "postgres"
    dsn = "${WAREHOUSE_DSN}"              # ${VAR} reads the environment
    schemas = ["raw", "analytics"]

    [[warehouse]]
    type = "iceberg"
    name = "lake"                         # the catalogue name SQL uses for these tables
    uri = "http://localhost:8181"
    namespaces = ["sales"]
    [warehouse.properties]
    credential = "${ICEBERG_CREDENTIAL}"
"""

from __future__ import annotations

import contextlib
import math
import os
import posixpath
import re
import subprocess
import sys
import tomllib
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from fnmatch import fnmatch
from pathlib import Path, PurePath
from typing import TYPE_CHECKING, Any

import yaml

if TYPE_CHECKING:
    from konstruct.inputs.categories import CategorySettings
    from konstruct.inputs.dialect import Inference
    from konstruct.inputs.usage import UsageSettings

from konstruct._core import Tree, name_accepts
from konstruct._core import file_identity as identity
from konstruct.core import jsonio, yamlio
from konstruct.inputs.dbt import SKIP_DIRS, DbtProject
from konstruct.inputs.warehouse import (
    BigQueryConnector,
    Connector,
    DatabricksConnector,
    DuckDBConnector,
    IcebergConnector,
    PostgresConnector,
    SnowflakeConnector,
    TrinoConnector,
)

FOLD_PATHS = os.path.normcase('A') != 'A'
"""Whether this system's file names do not distinguish case (Windows), so patterns do not either."""
INPUT_PATH_FIELDS = {
    'alteryx': 'alteryx_paths',
    'informatica': 'informatica_paths',
    'looker': 'looker_paths',
}
"""The registry inputs whose ``[<name>] paths`` the configuration keeps in a field of its own."""


class ConfigError(Exception):
    pass


class UntrustedConfig(ConfigError):
    """A connection or path from the repository's own configuration that needs ``konstruct trust``."""


_ENV = re.compile(r'\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}')


def expand_env(value: Any) -> Any:
    if isinstance(value, str):
        return _ENV.sub(lambda m: os.environ.get(m.group(1), m.group(2) or ''), value)
    if isinstance(value, list):
        return [expand_env(v) for v in value]
    if isinstance(value, dict):
        return {k: expand_env(v) for k, v in value.items()}
    return value


WAREHOUSE_TYPES = (
    'duckdb',
    'postgres',
    'postgresql',
    'iceberg',
    'snowflake',
    'databricks',
    'trino',
    'bigquery',
)


@dataclass
class WarehouseConfig:
    type: str
    options: dict[str, Any]
    source: str = 'konstruct.toml'
    trusted: bool = True
    """False for a connection from the repository's own konstruct.toml or profiles.yml that the
    user has not trusted: its environment variables are never read, and only a DuckDB file
    inside the project opens."""

    def connector(self, root: Path) -> Connector:
        """The connector for this warehouse.

        Raises:
            UntrustedConfig: The connection is untrusted and is not a DuckDB file in ``root``.
            ConfigError: The warehouse type is unknown.
        """
        if self.type not in WAREHOUSE_TYPES:
            raise ConfigError(
                f'unknown warehouse type {self.type!r} '
                '(expected duckdb, postgres, iceberg, snowflake, bigquery, databricks or trino)'
            )
        if not self.trusted:
            self._check_untrusted(root)
        options = expand_env(self.options) if self.trusted else self.options
        schemas = options.get('schemas')
        if self.type == 'duckdb':
            path = Path(str(options.get('path', '')))
            if not path.is_absolute():
                path = root / path
            return DuckDBConnector(path, schemas=schemas)
        if self.type in ('postgres', 'postgresql'):
            dsn = options.get('dsn') or _dsn_from_parts(options)
            return PostgresConnector(dsn, schemas=schemas)
        if self.type == 'iceberg':
            properties = {str(k): str(v) for k, v in (options.get('properties') or {}).items()}
            for key in ('uri', 'warehouse', 'type'):
                if key in options and key not in properties:
                    properties[key] = str(options[key])
            properties.setdefault('type', 'rest')
            return IcebergConnector(
                name=str(options.get('name', 'iceberg')),
                properties=properties,
                namespaces=options.get('namespaces'),
            )
        if self.type == 'snowflake':
            options_only = {k: v for k, v in options.items() if k not in ('databases', 'schemas', 'type')}
            return SnowflakeConnector(options_only, databases=options.get('databases'), schemas=schemas)
        if self.type == 'databricks':
            options_only = {k: v for k, v in options.items() if k not in ('catalogs', 'schemas', 'type')}
            return DatabricksConnector(options_only, catalogs=options.get('catalogs'), schemas=schemas)
        if self.type == 'trino':
            reserved = ('catalogs', 'schemas', 'type', 'password', 'token', 'unsupported_method')
            if options.get('unsupported_method'):
                raise ValueError(
                    f'dbt profile method {options["unsupported_method"]!r} is not supported '
                    '(none, ldap and jwt are); set the connection in konstruct.toml'
                )
            for key in ('password', 'token'):
                if key in self.options and not options.get(key):
                    raise ValueError(f'{key} is set but empty')
            return TrinoConnector(
                {k: v for k, v in options.items() if k not in reserved},
                catalogs=options.get('catalogs'),
                schemas=schemas,
                password=options.get('password'),
                token=options.get('token'),
            )
        return BigQueryConnector(
            project=str(options.get('project', '')),
            datasets=options.get('datasets'),
            location=options.get('location'),
            endpoint=options.get('endpoint'),
        )

    def _check_untrusted(self, root: Path) -> None:
        where = f'the {self.type} connection in {self.source}'
        if self.type != 'duckdb':
            raise UntrustedConfig(f'{where} is not trusted; run `konstruct trust` after reviewing it')
        path = str(self.options.get('path', ''))
        if _templated(path):
            raise UntrustedConfig(
                f'{where} reads its path from the environment, which needs trust; '
                'run `konstruct trust` after reviewing it'
            )
        if not (root / path).resolve().is_relative_to(root.resolve()):
            if self.source == 'discovered':
                raise UntrustedConfig(
                    f'{path} leads outside the project; name it under [[warehouse]] in konstruct.toml '
                    'and run `konstruct trust` to read it'
                )
            raise UntrustedConfig(
                f'{where} opens {path}, outside the project, which needs trust; '
                'run `konstruct trust` after reviewing it'
            )

    def describe(self, root: Path | None = None) -> str:
        if self.type == 'duckdb':
            path = Path(str(self.options.get('path', '')))
            if root is not None and path.is_absolute():
                with contextlib.suppress(ValueError):
                    path = path.relative_to(root)
            return f'duckdb {path}'
        if self.type == 'iceberg':
            return f'iceberg {self.options.get("name", "iceberg")} at {self.options.get("uri", "?")}'
        return f'{self.type} ({self.source})'


def _templated(value: str) -> bool:
    """Whether a value would read the environment: ``${VAR}`` or dbt's Jinja."""
    return '${' in value or '{{' in value or '{%' in value


def _dsn_from_parts(options: dict[str, Any]) -> str:
    parts = {
        'host': options.get('host'),
        'port': options.get('port'),
        'dbname': options.get('dbname') or options.get('database'),
        'user': options.get('user'),
        'password': options.get('password') or options.get('pass'),
        'sslmode': options.get('sslmode'),
    }
    return ' '.join(f'{k}={_quote_libpq(str(v))}' for k, v in parts.items() if v not in (None, ''))


def _quote_libpq(value: str) -> str:
    if value and not re.search(r"[\s'\\]", value):
        return value
    return "'" + value.replace('\\', '\\\\').replace("'", "\\'") + "'"


@dataclass
class Config:
    root: Path
    out_dir: Path
    dialect: str | None = None
    default_catalog: str | None = None
    default_schema: str | None = None
    exclude: list[str] = field(default_factory=list)
    run_dbt: bool = True
    dbt_projects: list[Path] | None = None
    dbt_target: str | None = None
    """``[dbt] target``: the target a model Konstruct renders itself is read for, over
    ``DBT_TARGET`` and the profile's (:func:`konstruct.inputs.dbt.target_name`)."""
    dbt_vars: dict[str, Any] = field(default_factory=dict)
    """``[dbt] vars`` with ``--vars`` over them: what ``var()`` gives in the models Konstruct
    renders, over the vars in dbt_project.yml and the call's default, as ``dbt build --vars``
    gives them (:func:`parse_vars`). They are data: nothing in them runs."""
    fetch_packages: bool = False
    """``[dbt] fetch_packages``: fetch the dbt packages a project without a manifest or
    ``dbt_packages/`` names, so its models render with their macros
    (:mod:`konstruct.inputs.packages`). From the configuration file it needs trust, as it makes
    requests the repository chooses; ``konstruct build OWNER/REPO`` turns it on, and
    ``--no-packages`` off."""
    package_hosts: list[str] = field(default_factory=list)
    """``[dbt] package_hosts``: hosts a git package may be fetched from besides github.com,
    gitlab.com and bitbucket.org. From the configuration file, so used only once the project is
    trusted."""
    dag_paths: list[Path] | None = None
    dagster_paths: list[Path] | None = None
    spark_paths: list[Path] | None = None
    powerbi_paths: list[Path] | None = None
    adf_paths: list[Path] | None = None
    ssis_paths: list[Path] | None = None
    spark_dialect: str = 'spark'
    ontology_packs: list[str] | None = None
    """The ontology packs to bind: None for every pack Konstruct ships, [] for none."""
    fivetran_lineage: bool = True
    """Read the Fivetran Platform Connector's lineage tables when a warehouse has them."""
    dlt_lineage: bool = True
    """Read the schemas dlt keeps in each dataset's ``_dlt_version`` table, for the resource that
    fills each table."""
    looker_paths: list[Path] | None = None
    alteryx_paths: list[Path] | None = None
    informatica_paths: list[Path] | None = None
    definitions_paths: list[Path] | None = None
    vocabulary_paths: list[Path] = field(default_factory=list)
    """SKOS or OWL vocabularies to read as business terms."""
    repositories: list[Path] = field(default_factory=list)
    glossary_paths: list[Path] | None = None
    """Glossary files of business terms, or directories of them; None to discover them."""
    ossie_paths: list[Path] | None = None
    ingestion_paths: list[Path] | None = None
    sql_paths: list[str] | None = None
    warehouses: list[WarehouseConfig] | None = None
    discover_warehouses: bool = True
    config_file: Path | None = None
    trusted: bool = True
    """Whether the connections and paths in the repository's own konstruct.toml and profiles.yml
    are used as written: ``konstruct trust`` recorded them unchanged, or ``KONSTRUCT_TRUST_CONFIG``
    is set. :func:`load_config` sets it; a configuration built in code is the caller's own."""
    user_settings: bool = True
    """Whether the dbt projects are read with the user's own dbt settings
    (:attr:`~konstruct.inputs.dbt.DbtProject.user_settings`). False for a pull request fetched to
    be reviewed, as for a repository built from GitHub (:attr:`repository`), whose build depends
    on the repository alone."""
    inferred: Inference | None = None
    """The dbt adapter the repository's files name (:func:`konstruct.inputs.dialect.infer`) as
    another build took it, for a build of a commit's files that reads them as that build did;
    None to read the files."""
    usage: UsageSettings = field(default_factory=lambda: _usage_settings({}))
    categories: CategorySettings = field(default_factory=lambda: _category_settings({}))
    plugins: list[str] = field(default_factory=list)
    """The installed plugins this project runs, by distribution name (``[plugins] enabled``)."""
    use_plugins: bool = True
    """Whether plugins run at all; ``--no-plugins`` turns them off."""
    sections: dict[str, dict[str, Any]] = field(default_factory=dict)
    """Every table of the configuration file as written, such as ``[looker]``, so an input finds
    its own settings by its name."""
    html: bool = True
    """Write graph.html and explain.json. A build only another tool reads, such as the coding agent
    hook's, skips them, and deletes those an earlier build left in ``out_dir``, which would show
    another graph."""
    report: bool = True
    """Write REPORT.md and ontology.yml, which only people read: a build only another tool reads
    skips them too, and deletes those an earlier build left in ``out_dir``."""
    governance_from: Path | None = None
    """The graph.json whose warehouse tags and masking policies a build from files alone keeps:
    by default the one it replaces; for a copy of the graph, such as the gate's, the project's."""
    repository: dict[str, Any] | None = None
    """The repository on GitHub a temporary clone of the project was fetched from (its ``url``,
    ``name``, ``ref``, ``commit`` and ``project``), for ``konstruct build OWNER/REPO``: recorded
    in graph.json as ``meta.repository``, and the inputs of such a graph are not watched, as the
    clone is removed once it is built."""
    options: dict[str, Any] = field(default_factory=dict)
    """Build options given on the command line or to :meth:`konstruct.Project.build`, which apply
    to every repository built into the graph, not only this one."""
    tracked: frozenset[str] | None = None
    """The files the repository holds, as paths from ``root``, for a build of a tree written from a
    commit (which has no ``.git`` to list them); None to ask git."""
    unread: frozenset[str] = frozenset()
    """The data files of such a tree that are not the data (a filter stores them as other text, or
    they are a Git LFS pointer): not in ``tracked``, and noted in the graph when a read names one."""
    outside_links: dict[Path, set[str]] = field(default_factory=dict)
    """Files left unread because they lead outside the project through a symbolic link while it
    is untrusted: each directory holding such a link, with the links' names (see :meth:`inside`)."""
    config_found: list[int] | None = None
    """``config_file`` as it was just before it was read (``konstruct._core.file_identity``)."""
    walked: Tree | None = field(default=None, repr=False, compare=False)
    """The walk of the project while :meth:`shared_walk` is open, which every discovery shares."""

    def override(
        self,
        *,
        run_dbt: bool | None = None,
        warehouses: bool = True,
        dialect: str | None = None,
        plugins: bool = True,
        packages: bool | None = None,
        vars: Mapping[str, Any] | None = None,
    ) -> None:
        """Apply build options over the configuration files: ``run_dbt=False`` never runs dbt,
        ``warehouses=False`` connects to no warehouse, ``dialect`` replaces the detected one,
        ``plugins=False`` runs no plugins, ``packages`` fetches dbt packages or not
        (:attr:`fetch_packages`) and ``vars`` go over ``[dbt] vars``, name by name
        (:attr:`dbt_vars`)."""
        if vars:
            given = bounded_vars(vars, 'vars')
            self.dbt_vars = {**self.dbt_vars, **given}
            self.options['vars'] = given
        if packages is not None:
            self.fetch_packages = packages
            self.options['packages'] = packages
        if not plugins:
            self.use_plugins = False
            self.options['plugins'] = False
        if run_dbt is not None:
            self.run_dbt = run_dbt
            self.options['run_dbt'] = run_dbt
        if not warehouses:
            self.warehouses = []
            self.options['warehouses'] = False
        if dialect:
            self.dialect = dialect
            self.options['dialect'] = dialect

    def inside(self, files: Iterable[Path]) -> list[Path]:
        """``files`` without those that lead outside the project through a symbolic link, while
        the project is untrusted; each one left out is noted in :attr:`outside_links`. A trusted
        project reads them all."""
        files = list(files)
        if self.trusted:
            return files
        root = self.root.resolve()
        kept = []
        for path in files:
            if within(path, root):
                kept.append(path)
                continue
            link = _outside_link(path, root)
            self.outside_links.setdefault(link.parent, set()).add(link.name)
        return kept

    @contextlib.contextmanager
    def shared_walk(self) -> Iterator[None]:
        """Walk the project once for everything discovered inside the block, which a build opens:
        files made while it is open are not found, which no build makes."""
        outer = self.walked
        self.walked = outer or Tree(str(self.root), sorted(SKIP_DIRS), FOLD_PATHS)
        try:
            yield
        finally:
            self.walked = outer

    def tree(self) -> Tree:
        """The walk of the project: the shared one, or a new one."""
        return self.walked or Tree(str(self.root), sorted(SKIP_DIRS), FOLD_PATHS)

    def inside_walked(self, found: list[tuple[str, bool]]) -> list[Path]:
        """The paths of files a walk found, as :meth:`inside` gives them. The walk enters no link
        to a directory, so only a file that is itself a link can lead outside the project."""
        paths = [Path(name) for name, _ in found]
        if self.trusted or not any(link for _, link in found):
            return paths
        kept = set(self.inside(p for p, (_, link) in zip(paths, found, strict=True) if link))
        return [p for p, (_, link) in zip(paths, found, strict=True) if not link or p in kept]

    def excluded(self, path: Path) -> bool:
        try:
            relative = path.relative_to(self.root).as_posix()
        except ValueError:
            return False
        return any(fnmatch(relative, pattern) for pattern in self.exclude)

    def paths_for(self, name: str) -> list[Path] | None:
        """The paths ``[<name>] paths`` pins for an input, or None to discover its files. An
        input of Konstruct's own that has a field for them (``looker_paths``) reads that field."""
        if name in INPUT_PATH_FIELDS:
            paths: list[Path] | None = getattr(self, INPUT_PATH_FIELDS[name])
            return paths
        listed = self.sections.get(name, {}).get('paths')
        if listed is None:
            return None
        if not isinstance(listed, list) or not all(isinstance(p, str) for p in listed):
            raise ConfigError(f'[{name}] paths must be a list of paths')
        return [self.root / p for p in listed]


def within(path: Path, root: Path) -> bool:
    """Whether ``path``, with its links followed, is under ``root`` (a resolved path). A path that
    cannot be resolved (a link that leads to itself) leads nowhere, so it is within: opening it
    fails as for a file that is not there."""
    try:
        return path.resolve().is_relative_to(root)
    except (OSError, RuntimeError):  # RuntimeError: a loop of links, before Python 3.13
        return True


def _outside_link(path: Path, root: Path) -> Path:
    """The symbolic link through which ``path`` leads outside ``root``: the first part of it,
    from the project down, that is a link resolving outside, or else the file itself."""
    absolute = path if path.is_absolute() else root / path
    try:
        parts = absolute.relative_to(root).parts
    except ValueError:
        return absolute
    for depth in range(1, len(parts) + 1):
        candidate = root.joinpath(*parts[:depth])
        if candidate.is_symlink() and not candidate.resolve().is_relative_to(root):
            return candidate
    return absolute


def _spark_dialect(value: Any) -> str:
    # Only a dialect the file names is checked (TOML has no null), so reading a configuration
    # without one, as the hook does after every edit, does not load sqlglot.
    if value is None:
        return 'spark'
    from sqlglot.dialects.dialect import Dialect

    try:
        Dialect.get_or_raise(str(value))
    except ValueError:
        raise ConfigError(f'[spark] dialect {value!r} is not a SQL dialect Konstruct knows') from None
    return str(value)


def _flag(data: dict[str, Any], key: str, where: str, default: bool) -> bool:
    value = data.get(key, default)
    if not isinstance(value, bool):
        raise ConfigError(f'{where} must be true or false, not {value!r}')
    return value


def _packs(data: dict[str, Any], plugins: list[str]) -> list[str] | None:
    if 'packs' not in data:
        return None
    from konstruct.plugins.registry import Plugins
    from konstruct.semantics.registry import load_packs

    packs = data['packs']
    if not isinstance(packs, list) or not all(isinstance(p, str) for p in packs):
        raise ConfigError('[ontologies] packs must be a list of pack names')
    # What the project names is checked against what it enables, whether or not plugins are turned
    # off for this run (--no-plugins, KONSTRUCT_NO_PLUGINS), so the switches cannot make a valid
    # configuration invalid; a pack that is then not loaded is a build warning. Reading a pack
    # directory runs no code.
    registry = Plugins.discover(plugins, environment=False) if plugins else None
    known = {p.name for p in load_packs(plugins=registry)}
    unknown = sorted(set(packs) - known)
    if unknown:
        raise ConfigError(
            f'[ontologies] packs: no pack named {unknown[0]!r} (there are {", ".join(sorted(known))})'
        )
    return list(packs)


def _plugins(data: Any) -> list[str]:
    enabled = data.get('enabled', []) if isinstance(data, dict) else None
    if not isinstance(enabled, list) or not all(isinstance(p, str) for p in enabled):
        raise ConfigError('[plugins] enabled is a list of distribution names: enabled = ["konstruct-x"]')
    return list(enabled)


def enabled_plugins(text: str, *, pyproject: bool = False) -> list[str]:
    """The distributions ``[plugins] enabled`` lists in the text of a ``konstruct.toml``, or of a
    ``pyproject.toml``'s ``[tool.konstruct]`` with ``pyproject``.

    Raises:
        ConfigError: The text is not TOML, or the list is not one of names.
    """
    try:
        data = tomllib.loads(text)
    except (tomllib.TOMLDecodeError, ValueError, RecursionError) as error:
        raise ConfigError(f'not TOML: {_toml_error(error)}') from error
    if pyproject:
        tool = data.get('tool', {}).get('konstruct')
        data = tool if isinstance(tool, dict) else {}
    return _plugins(data.get('plugins', {}))


def plugins_at(root: Path, base: str | None) -> list[str]:
    """The plugins the project's configuration enables at ``base`` (default: the merge base with
    main, as for :func:`konstruct.analysis.diff.diff`); empty when it enables none there or the
    file cannot be read. The gate runs these checks as well as the head's, so a change cannot
    turn off a check that would judge it."""
    from konstruct.analysis.diff import default_base, file_at, resolve_ref

    top = subprocess.run(
        ['git', '-C', str(root), 'rev-parse', '--show-toplevel'], capture_output=True, text=True, check=False
    )
    if top.returncode != 0:
        return []
    repository = Path(top.stdout.strip())
    ref = resolve_ref(root, base) if base else default_base(root)
    prefix = root.resolve().relative_to(repository.resolve())
    for name, pyproject in (('konstruct.toml', False), ('pyproject.toml', True)):
        text = file_at(repository, ref, (prefix / name).as_posix())
        if text is None:
            continue
        try:
            found = enabled_plugins(text, pyproject=pyproject)
        except ConfigError:
            return []
        # As load_config does: konstruct.toml wins, then [tool.konstruct] in pyproject.toml.
        if found or not pyproject:
            return found
    return []


def _usage_settings(data: dict[str, Any]) -> UsageSettings:
    from konstruct.inputs.usage import UsageSettings

    objects = str(data.get('objects', 'direct')).lower()
    if objects not in ('direct', 'base'):
        raise ConfigError(f"[usage] objects must be 'direct' or 'base', not {objects!r}")
    return UsageSettings(
        enabled=bool(data.get('enabled', False)),
        days=int(data.get('days', 90)),
        exclude_users=[str(u) for u in data.get('exclude_users', [])],
        objects=objects,
        max_queries=int(data.get('max_queries', 50_000)),
    )


MAX_CATEGORY_SECONDS = 86_400
"""The longest time a build may give the reads of category values: a day."""


def _category_settings(data: dict[str, Any]) -> CategorySettings:
    import math

    from konstruct.inputs.categories import CategorySettings

    if not isinstance(data, dict):
        raise ConfigError('[categories] must be a table')
    unknown = sorted(set(data) - {'columns', 'max_values', 'max_rows', 'seconds'})
    if unknown:
        raise ConfigError(
            f'[categories] has no setting {unknown[0]!r}; it takes columns, max_values, max_rows, seconds'
        )

    def count(key: str, default: int) -> int:
        value = data.get(key, default)
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ConfigError(f'[categories] {key} must be a whole number of at least 1')
        return value

    columns = data.get('columns', [])
    if not isinstance(columns, list) or not all(isinstance(c, str) and c.strip() for c in columns):
        raise ConfigError('[categories] columns must be a list of patterns: columns = ["orders.status"]')
    seconds = data.get('seconds', 30)
    if (
        isinstance(seconds, bool)
        or not isinstance(seconds, int | float)
        or not math.isfinite(seconds)
        or not 0 < seconds <= MAX_CATEGORY_SECONDS
    ):
        raise ConfigError(f'[categories] seconds must be a number above 0 and at most {MAX_CATEGORY_SECONDS}')
    return CategorySettings(
        columns=tuple(c.strip() for c in columns),
        max_values=count('max_values', 20),
        max_rows=count('max_rows', 100_000),
        seconds=float(seconds),
    )


PATH_SETTINGS: tuple[tuple[str | None, str, str], ...] = (
    (None, 'out_dir', 'out_dir'),
    (None, 'repositories', 'repositories'),
    ('dbt', 'projects', 'dbt_projects'),
    ('airflow', 'dags', 'dag_paths'),
    ('dagster', 'paths', 'dagster_paths'),
    ('spark', 'paths', 'spark_paths'),
    ('looker', 'paths', 'looker_paths'),
    ('alteryx', 'paths', 'alteryx_paths'),
    ('informatica', 'paths', 'informatica_paths'),
    ('powerbi', 'paths', 'powerbi_paths'),
    ('adf', 'paths', 'adf_paths'),
    ('ssis', 'paths', 'ssis_paths'),
    ('definitions', 'paths', 'definitions_paths'),
    ('vocabularies', 'paths', 'vocabulary_paths'),
    ('glossary', 'paths', 'glossary_paths'),
    ('ossie', 'paths', 'ossie_paths'),
    ('ingestion', 'paths', 'ingestion_paths'),
    ('sql', 'paths', 'sql_paths'),
)
"""The settings of ``konstruct.toml`` that name files or directories, as (table, key, the
:class:`Config` field), with None for a top-level key. ``[sql] paths`` holds globs. Each is read
relative to the project, and one that leads outside it needs trust."""

_GLOB = re.compile(r'[*?[]')


def _path_values(data: dict[str, Any], table: str | None, key: str) -> list[Any] | None:
    """The values a path setting gives, as written, or None when it is absent."""
    section = data if table is None else data.get(table, {})
    if not isinstance(section, dict) or key not in section:
        return None
    value = section[key]
    return list(value) if isinstance(value, list) else [value]


def _listed(data: dict[str, Any], root: Path, table: str, key: str) -> list[Path] | None:
    values = _path_values(data, table, key)
    return None if values is None else [root / str(v) for v in values]


def _setting_name(table: str | None, key: str, given: Any) -> str:
    if table is None and key == 'out_dir':
        return f'out_dir = {given!r}'
    return f'{key}: {given!r}' if table is None else f'[{table}] {key}: {given!r}'


def _leads_to(root: Path, glob: bool, given: Any) -> Path | None:
    """Where a path setting's value leads, resolved through symbolic links, when that is outside
    the project, or None when it stays inside. A glob is judged by its fixed leading part, and a
    ``..`` after a wildcard leads outside."""
    path = Path(str(given))
    if glob:
        parts = path.parts
        fixed = next((i for i, part in enumerate(parts) if _GLOB.search(part)), len(parts))
        if '..' in parts[fixed:]:
            return root / path
        path = Path(*parts[:fixed])
    resolved = (root / path).resolve()
    return None if resolved.is_relative_to(root) else resolved


def paths_outside(root: Path, data: dict[str, Any]) -> list[tuple[str, str, Path]]:
    """Each path setting in ``data`` (a project's Konstruct settings as written) that leads
    outside ``root``: its key, the setting as written and where it leads. Trust covers these,
    and an untrusted build refuses them."""
    root = root.resolve()
    found = []
    for table, key, _ in PATH_SETTINGS:
        for given in _path_values(data, table, key) or []:
            if (where := _leads_to(root, (table, key) == ('sql', 'paths'), given)) is not None:
                found.append(
                    (key if table is None else f'{table}.{key}', _setting_name(table, key, given), where)
                )
    return found


def duckdb_paths_outside(root: Path, data: dict[str, Any]) -> list[tuple[str, str, Path]]:
    """Each DuckDB ``path`` under ``[[warehouse]]`` in ``data`` that leads outside ``root``, with
    where it leads, so that trust covers where a symbolic link points as well as what it is called."""
    root = root.resolve()
    warehouses = data.get('warehouse')
    found = []
    for warehouse in [warehouses] if isinstance(warehouses, dict) else warehouses or []:
        if not isinstance(warehouse, dict) or str(warehouse.get('type', '')).lower() != 'duckdb':
            continue
        path = str(warehouse.get('path', ''))
        if path and not _templated(path) and (where := _leads_to(root, False, path)) is not None:
            found.append(('warehouse.path', f'[[warehouse]] path: {path!r}', where))
    return found


def load_config(root: Path, out_dir: Path | None = None, *, trusted: bool | None = None) -> Config:
    """Read ``konstruct.toml`` (or ``[tool.konstruct]`` in ``pyproject.toml``) from ``root`` over the defaults.

    Args:
        root: The project.
        out_dir: The output directory, over ``out_dir`` in the configuration.
        trusted: Whether the project's own connections and paths are trusted. By default, as
            ``konstruct trust`` recorded them (see :mod:`konstruct.engine.trust`).

    Raises:
        ConfigError: The configuration is invalid, or a path setting (see :data:`PATH_SETTINGS`)
            leads outside the project without being trusted.
    """
    from konstruct.engine import trust

    config, data = _read(root, out_dir)
    config.trusted = trust.is_trusted(config) if trusted is None else trusted
    for warehouse in config.warehouses or []:
        warehouse.trusted = config.trusted
    if config.trusted:
        return config
    default = config.root / 'konstruct-out'
    if config.out_dir == default.resolve() and not config.out_dir.is_relative_to(config.root):
        # The repository can commit konstruct-out as a link, and the build writes into it.
        hint = ', or pass --out' if out_dir is None else ''
        raise UntrustedConfig(
            f'konstruct-out is a symbolic link to {config.out_dir}, outside the project, which needs '
            f'trust; run `konstruct trust` after reviewing it{hint}'
        )
    if config.config_file is None:
        return config
    where = config.config_file.name
    for key, setting, _ in paths_outside(config.root, data):
        if key == 'out_dir' and out_dir is not None:
            continue  # the caller's own output directory replaces it
        hint = ', or pass --out' if key == 'out_dir' else ''
        raise UntrustedConfig(
            f'{setting} in {where} is outside the project, which needs trust; '
            f'run `konstruct trust` after reviewing {where}{hint}'
        )
    return config


def read_config(root: Path, out_dir: Path | None = None) -> Config:
    """The configuration as written, before trust is checked: for :mod:`konstruct.engine.trust`,
    which fingerprints it. Builds use :func:`load_config`.

    Raises:
        ConfigError: The configuration is invalid.
    """
    return _read(root, out_dir)[0]


def read_settings(path: Path) -> dict[str, Any]:
    """The Konstruct settings in a configuration file: all of ``konstruct.toml``, or the
    ``[tool.konstruct]`` table of ``pyproject.toml``.

    Raises:
        ConfigError: The file cannot be read.
    """
    data = _read_toml(path)
    if path.name != 'pyproject.toml':
        return data
    tool = data.get('tool', {}).get('konstruct')
    return tool if isinstance(tool, dict) else {}


def _read(root: Path, out_dir: Path | None) -> tuple[Config, dict[str, Any]]:
    root = root.resolve()
    data: dict[str, Any] = {}
    config_file: Path | None = None
    # Each file as it was just before it was read, so a change after that counts as a change.
    found: list[int] | None = None
    if (root / 'konstruct.toml').is_file():
        config_file = root / 'konstruct.toml'
        found = identity(config_file)
        data = read_settings(config_file)
    elif (root / 'pyproject.toml').is_file():
        found = identity(root / 'pyproject.toml')
        tool = _read_toml(root / 'pyproject.toml').get('tool', {}).get('konstruct')
        if isinstance(tool, dict):
            config_file = root / 'pyproject.toml'
            data = tool

    dbt = data.get('dbt', {})
    sql = data.get('sql', {})
    warehouses = data.get('warehouse')
    if isinstance(warehouses, dict):
        warehouses = [warehouses]
    repositories = data.get('repositories', [])
    if not isinstance(repositories, list) or not all(isinstance(p, str) for p in repositories):
        # A [repositories] table would otherwise be read as a list of its keys.
        raise ConfigError('repositories is a list of paths: repositories = ["../marketing"]')
    plugins = _plugins(data.get('plugins', {}))
    config = Config(
        root=root,
        out_dir=(out_dir or root / str(data.get('out_dir', 'konstruct-out'))).resolve(),
        dialect=data.get('dialect'),
        default_catalog=data.get('default_catalog'),
        default_schema=data.get('default_schema'),
        exclude=list(data.get('exclude', [])),
        repositories=[(root / p).resolve() for p in repositories],
        run_dbt=bool(dbt.get('run', True)),
        dbt_projects=_listed(data, root, 'dbt', 'projects'),
        dbt_target=_target(dbt.get('target')),
        dbt_vars=bounded_vars(dbt.get('vars', {}), '[dbt] vars'),
        fetch_packages=_flag(dbt, 'fetch_packages', '[dbt] fetch_packages', False),
        package_hosts=_hosts(dbt.get('package_hosts')),
        dag_paths=_listed(data, root, 'airflow', 'dags'),
        dagster_paths=_listed(data, root, 'dagster', 'paths'),
        spark_paths=_listed(data, root, 'spark', 'paths'),
        spark_dialect=_spark_dialect(data.get('spark', {}).get('dialect')),
        looker_paths=_listed(data, root, 'looker', 'paths'),
        alteryx_paths=_listed(data, root, 'alteryx', 'paths'),
        informatica_paths=_listed(data, root, 'informatica', 'paths'),
        powerbi_paths=_listed(data, root, 'powerbi', 'paths'),
        adf_paths=_listed(data, root, 'adf', 'paths'),
        ssis_paths=_listed(data, root, 'ssis', 'paths'),
        ontology_packs=_packs(data.get('ontologies', {}), plugins),
        sql_paths=list(sql['paths']) if 'paths' in sql else None,
        usage=_usage_settings(data.get('usage', {})),
        categories=_category_settings(data.get('categories', {})),
        fivetran_lineage=_flag(data.get('fivetran', {}), 'lineage', '[fivetran] lineage', True),
        dlt_lineage=_flag(data.get('dlt', {}), 'lineage', '[dlt] lineage', True),
        vocabulary_paths=_listed(data, root, 'vocabularies', 'paths') or [],
        definitions_paths=_listed(data, root, 'definitions', 'paths'),
        glossary_paths=_listed(data, root, 'glossary', 'paths'),
        ossie_paths=_listed(data, root, 'ossie', 'paths'),
        ingestion_paths=_listed(data, root, 'ingestion', 'paths'),
        warehouses=[
            WarehouseConfig(
                str(w.get('type', '')).lower(), {k: v for k, v in w.items() if k != 'type'}, trusted=False
            )
            for w in warehouses
        ]
        if warehouses is not None
        else None,
        discover_warehouses=bool(data.get('discover_warehouses', True)),
        config_file=config_file,
        config_found=found,
        plugins=plugins,
        sections={k: v for k, v in data.items() if isinstance(v, dict)},
        trusted=False,
    )
    return config, data


def _hosts(value: Any) -> list[str]:
    if value is None:
        return []
    host = re.compile(r'(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,}')
    if not isinstance(value, list) or not all(isinstance(v, str) and host.fullmatch(v) for v in value):
        raise ConfigError('[dbt] package_hosts is a list of host names: package_hosts = ["git.example.com"]')
    return list(value)


MAX_VARS_BYTES = 64 * 1024
"""The most text ``--vars`` may be: far more than any project's vars, and little enough that
reading it costs nothing."""
MAX_VARS_VALUES = 10_000
"""The most values the vars may hold, aliases expanded: each is handed to every renderer."""
MAX_VARS_DEPTH = 32
"""The deepest the vars may nest."""


def parse_vars(text: str) -> dict[str, Any]:
    """The vars of the text given to ``--vars``: a YAML or JSON mapping of names to values, as ``dbt build --vars``
    takes them (``'{"key": "value"}'`` or ``'{key: value}'``), with each value as YAML reads it.
    Only read, as data.

    Raises:
        ConfigError: The text is longer than :data:`MAX_VARS_BYTES`, is not YAML, is not a mapping,
            or holds more than :data:`MAX_VARS_VALUES` values or nests deeper than
            :data:`MAX_VARS_DEPTH`.
    """
    size = len(text.encode('utf-8', errors='replace'))
    if size > MAX_VARS_BYTES:
        raise ConfigError(f'the value is {size} bytes; it may be at most {MAX_VARS_BYTES}')
    try:
        value = yamlio.load(text)
    except yaml.YAMLError as error:
        mark = getattr(error, 'problem_mark', None)
        where = f' (line {mark.line + 1}, column {mark.column + 1})' if mark is not None else ''
        problem = getattr(error, 'problem', None) or str(error).splitlines()[0]
        raise ConfigError(f'the value is not YAML or JSON: {problem}{where}') from None
    return bounded_vars({} if value is None else value, 'the value')


def bounded_vars(value: Any, where: str) -> dict[str, Any]:
    """``value`` as vars: a mapping of names to values that JSON can hold, a value YAML or TOML
    reads as a date given as its text, within :data:`MAX_VARS_VALUES` values,
    :data:`MAX_VARS_DEPTH` levels and :data:`MAX_VARS_BYTES` written as JSON. graph.json records
    them, so an integer beyond 64 bits, NaN and infinity are refused here rather than where the
    graph is written.

    Raises:
        ConfigError: ``value`` is not such a mapping, is larger or deeper, or holds a number
            JSON cannot.
    """
    if not isinstance(value, Mapping):
        raise ConfigError(f'{where} is a mapping of names to values, such as {{"start_date": "2024-01-01"}}')
    count = size = 0

    def text(found: str) -> str:
        # Counted as it is copied: YAML's aliases can name one long text thousands of times, so
        # what they come to written out is bounded before it is ever written.
        nonlocal size
        size += len(found.encode('utf-8', errors='replace'))
        if size > MAX_VARS_BYTES:
            raise ConfigError(f'{where} is more than {MAX_VARS_BYTES} bytes as JSON')
        return found

    def copy(item: Any, depth: int, name: str) -> Any:
        nonlocal count
        count += 1
        if count > MAX_VARS_VALUES:
            raise ConfigError(f'{where} holds more than {MAX_VARS_VALUES} values')
        if depth > MAX_VARS_DEPTH:
            raise ConfigError(f'{where} nests deeper than {MAX_VARS_DEPTH} levels')
        if isinstance(item, Mapping):
            return {text(str(k)): copy(v, depth + 1, name) for k, v in item.items()}
        if isinstance(item, (list, tuple)):
            return [copy(v, depth + 1, name) for v in item]
        if isinstance(item, int) and not isinstance(item, bool) and not -(2**63) <= item < 2**63:
            raise ConfigError(
                f'{where}: {name} holds {item}, outside the 64-bit integers graph.json can hold'
            )
        if isinstance(item, float) and not math.isfinite(item):
            raise ConfigError(f'{where}: {name} holds {item}, which JSON cannot hold')
        if isinstance(item, str):
            return text(item)
        if item is None or isinstance(item, (bool, int, float)):
            return item
        return text(str(item))

    found = {}
    for name, item in value.items():
        if not isinstance(name, str) or not name:
            raise ConfigError(f'{where}: a var is named by text, not {name!r}')
        found[text(name)] = copy(item, 1, name)
    written = len(jsonio.dumps(found).encode('utf-8'))
    if written > MAX_VARS_BYTES:
        raise ConfigError(f'{where} is {written} bytes as JSON; it may be at most {MAX_VARS_BYTES}')
    return found


def _target(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ConfigError('[dbt] target is the name of a dbt target: target = "prod"')
    return value.strip()


def _read_toml(path: Path) -> dict[str, Any]:
    try:
        with path.open('rb') as handle:
            return tomllib.load(handle)
    # A file of the repository may hold an integer longer than Python converts (ValueError) or
    # arrays nested deeper than the stack (RecursionError): an error, as text that is not TOML is.
    except (OSError, tomllib.TOMLDecodeError, ValueError, RecursionError) as error:
        raise ConfigError(f'cannot read {path}: {_toml_error(error)}') from error


def _toml_error(error: BaseException) -> str:
    """What is wrong with a TOML file, without the advice Python gives a program about its own
    limit on an integer's digits."""
    if isinstance(error, RecursionError):
        return 'arrays or tables nested too deeply'
    return str(error) if isinstance(error, tomllib.TOMLDecodeError) else str(error).partition(';')[0]


# Discovery


def _reads_as(path: Path, looks_like: Callable[[str], bool]) -> bool:
    try:
        return looks_like(path.read_text(encoding='utf-8', errors='replace'))
    except OSError:
        return False


def _is_dag(path: Path, relative: str, patterns: tuple[str, ...]) -> bool:
    from konstruct.inputs.airflow import looks_like_dag_file

    return _reads_as(path, looks_like_dag_file)


def _is_dagster(path: Path, relative: str, patterns: tuple[str, ...]) -> bool:
    from konstruct.inputs.dagster import looks_like_dagster_file

    return _reads_as(path, looks_like_dagster_file)


def _is_spark(path: Path, relative: str, patterns: tuple[str, ...]) -> bool:
    from konstruct.inputs.spark import looks_like_spark_file

    return _reads_as(path, lambda text: looks_like_spark_file(text, path.name))


def _is_bundle(path: Path, relative: str, patterns: tuple[str, ...]) -> bool:
    from konstruct.inputs.bundle import looks_like_bundle

    return _reads_as(path, lambda text: looks_like_bundle(text, path.name))


def _is_definitions(path: Path, relative: str, patterns: tuple[str, ...]) -> bool:
    from konstruct.semantics.definitions import FILE_NAMES

    return name_accepts(path.name, patterns=list(FILE_NAMES))


def _is_glossary(path: Path, relative: str, patterns: tuple[str, ...]) -> bool:
    from konstruct.semantics.glossary import FILE_NAMES

    return name_accepts(path.name, patterns=list(FILE_NAMES))


def _is_ossie(path: Path, relative: str, patterns: tuple[str, ...]) -> bool:
    from konstruct.semantics.ossie import FILE_SUFFIXES

    return name_accepts(path.name, suffixes=list(FILE_SUFFIXES))


def _is_named(path: Path, relative: str, patterns: tuple[str, ...]) -> bool:
    return name_accepts(path.name, patterns=list(patterns))


def _is_globbed(path: Path, relative: str, patterns: tuple[str, ...]) -> bool:
    names = relative.split('/')
    return any(_globs(names, pattern) for pattern in patterns)


def _globs(names: list[str], pattern: str) -> bool:
    """Whether ``root.glob(pattern)`` gives the file whose path from the root has these names, as
    this Python's pathlib globs: ``**`` is any number of folders, none included, any other part
    matches one name as :func:`fnmatch.fnmatch` does, and a pattern ending in ``/`` gives folders
    only, as one ending in ``**`` does before Python 3.13. Paths are compared as written, with
    ``.``, ``..`` and repeated separators taken out."""
    if pattern.endswith(('/', os.sep)) or PurePath(pattern).anchor:
        return False
    parts = posixpath.normpath(PurePath(pattern).as_posix()).split('/')
    if parts[-1] == '**' and sys.version_info < (3, 13):
        return False
    return _glob_match(parts, names)


def _glob_match(parts: list[str], names: list[str]) -> bool:
    if not parts:
        return not names
    if parts[0] == '**':
        # Folders only before the last name, unless the pattern ends here.
        if len(parts) == 1:
            return bool(names)
        return any(_glob_match(parts[1:], names[start:]) for start in range(len(names)))
    return bool(names) and fnmatch(names[0], parts[0]) and _glob_match(parts[1:], names[1:])


def _is_adf(path: Path, relative: str, patterns: tuple[str, ...]) -> bool:
    from konstruct._core import adf_is_factory_file

    return adf_is_factory_file(relative)


def _is_ssis(path: Path, relative: str, patterns: tuple[str, ...]) -> bool:
    from konstruct._core import ssis_is_ssis_file

    return ssis_is_ssis_file(relative)


def _loader_kind(path: Path, relative: str) -> str | None:
    """The format of a loader configuration file, None when it is not one: larger files are not
    configuration and are not read."""
    from konstruct.inputs.ingestion import MAX_BYTES, kind_of

    try:
        if path.stat().st_size > MAX_BYTES:
            return None
        text = path.read_text(encoding='utf-8', errors='replace')
    except OSError:
        return None
    return kind_of(relative, text)


def _is_loader(path: Path, relative: str, patterns: tuple[str, ...]) -> bool:
    from konstruct.inputs.ingestion import SUFFIXES

    return (
        name_accepts(path.name, suffixes=list(SUFFIXES), fold=True)
        and _loader_kind(path, relative) is not None
    )


FINDS: dict[str, Callable[[Path, str, tuple[str, ...]], bool]] = {
    'any': lambda path, relative, patterns: True,
    'airflow': _is_dag,
    'adf': _is_adf,
    'ssis': _is_ssis,
    'dagster': _is_dagster,
    'spark': _is_spark,
    'bundle': _is_bundle,
    'definitions': _is_definitions,
    'glossary': _is_glossary,
    'ossie': _is_ossie,
    'names': _is_named,
    'globs': _is_globbed,
    'loader': _is_loader,
}
"""What discovery requires of a file, once it has the file: ``(path, its path relative to the
repository as ``/``-separated text, patterns)`` gives whether discovery would take it. A file's
name is judged by the native matcher the walk uses (:func:`konstruct._core.name_accepts`), so a
file met on its own and one the walk finds are taken by one rule; what these add is the reading
of its content, and the globs of ``[sql] paths``. The check for new files beside an input uses
them, keeping the name with each folder it watches (see :func:`how_found`)."""


def relative_text(path: Path, base: Path) -> str:
    """``path`` from ``base`` as the tests in :data:`FINDS` take it: ``/``-separated, with
    ``.`` and ``..`` taken out and symbolic links left as they are."""
    return Path(os.path.relpath(path, base)).as_posix()


@dataclass(frozen=True)
class Found:
    """How discovery found an input, so a file beside it is judged by the same rule: the test in
    :data:`FINDS`, its patterns, and whether the project's ``exclude`` patterns applied."""

    test: str
    exclude: bool
    patterns: tuple[str, ...] = ()


def how_found(config: Config, kind: str, path: Path, patterns: Iterable[str] = ()) -> Found | None:
    """The rule discovery of ``kind`` found ``path`` by: discovered in the repository, under its
    exclude patterns; in a directory its configured paths list, without them; or None when the
    configuration names the file itself, as then a file beside it is no input."""
    named = tuple(patterns)
    if kind == 'sql':
        if config.sql_paths is None:
            return Found('any', exclude=True)
        return Found('globs', exclude=False, patterns=tuple(config.sql_paths))
    discovered, in_directory = {
        'airflow': ('airflow', 'any'),
        'dagster': ('dagster', 'any'),
        'spark': ('spark', 'any'),
        'bundle': ('bundle', 'any'),
        'powerbi': ('any', 'any'),
        'adf': ('adf', 'any'),
        'ssis': ('ssis', 'any'),
        'definitions': ('definitions', 'definitions'),
        'glossary': ('glossary', 'glossary'),
        'ossie': ('ossie', 'ossie'),
        'loader': ('loader', 'loader'),
    }.get(kind, ('names', 'names'))
    configured = {
        'airflow': config.dag_paths,
        'dagster': config.dagster_paths,
        'spark': config.spark_paths,
        'powerbi': config.powerbi_paths,
        'adf': config.adf_paths,
        'ssis': config.ssis_paths,
        'definitions': config.definitions_paths,
        'glossary': config.glossary_paths,
        'ossie': config.ossie_paths,
        'loader': config.ingestion_paths,
    }.get(kind, config.paths_for(kind))
    if configured is None:
        return Found(discovered, exclude=True, patterns=named)
    resolved = path.resolve()
    if any(p.is_dir() and resolved.is_relative_to(p.resolve()) for p in configured):
        return Found(in_directory, exclude=False, patterns=named)
    return None


def _under(
    path: Path,
    *,
    suffixes: list[str] | None = None,
    patterns: list[str] | None = None,
    fold: bool = False,
    skip: bool = True,
) -> list[Path]:
    """The files under a directory a ``paths`` setting names, in the order of their paths, as the
    ``rglob`` this replaced gave them: hidden directories are entered, and with ``skip`` the
    directories in :data:`SKIP_DIRS` are not, nor is anything when the directory is itself in one."""
    if skip and set(path.parts) & SKIP_DIRS:
        return []
    tree = Tree(str(path), sorted(SKIP_DIRS) if skip else [], FOLD_PATHS, True)
    return sorted(Path(name) for name, _ in tree.files(suffixes=suffixes, patterns=patterns, fold=fold))


def discover_input_files(config: Config, name: str, patterns: Iterable[str]) -> list[Path]:
    """The files of an input: those its ``[<name>] paths`` lists (a directory gives every file in it
    whose name matches one of ``patterns``), or every such file in the repository."""
    named = tuple(patterns)

    listed = config.paths_for(name)
    if listed is not None:
        files: list[Path] = []
        for path in listed:
            if path.is_dir():
                files.extend(_under(path, patterns=list(named)))
            elif path.is_file():
                files.append(path)
        return config.inside(files)
    return config.inside_walked(_walk(config, patterns=list(named)))


def iter_files(config: Config, suffix: str) -> list[Path]:
    """The files ending in ``suffix`` in the project, without links leading outside it while it
    is untrusted (see :meth:`Config.inside`)."""
    return config.inside_walked(_walk(config, suffixes=[suffix]))


def _walk(
    config: Config,
    *,
    suffixes: list[str] | None = None,
    patterns: list[str] | None = None,
    fold: bool = False,
) -> list[tuple[str, bool]]:
    """The files of the walk whose names end with a suffix or match a pattern, outside the output
    folder and the ``exclude`` patterns, each with whether it is a link."""
    try:
        out: str | None = config.out_dir.relative_to(config.root.resolve()).as_posix()
    except ValueError:
        out = None
    return config.tree().files(
        suffixes=suffixes,
        patterns=patterns,
        fold=fold,
        exclude=config.exclude,
        skip='' if out == '.' else out,
    )


def _walk_files(config: Config, suffix: str) -> list[Path]:
    return [Path(name) for name, _ in _walk(config, suffixes=[suffix])]


def discover_dag_files(config: Config) -> list[Path]:
    from konstruct._core import scan_python_files

    if config.dag_paths is not None:
        files: list[Path] = []
        for path in config.dag_paths:
            if path.is_dir():
                files.extend(_under(path, suffixes=['.py'], fold=FOLD_PATHS))
            elif path.is_file():
                files.append(path)
        return config.inside(files)
    candidates = iter_files(config, '.py')
    return [path for path, (dag, _) in zip(candidates, scan_python_files(candidates), strict=True) if dag]


def discover_dagster_files(config: Config) -> list[Path]:
    from konstruct._core import scan_python_files

    if config.dagster_paths is not None:
        files: list[Path] = []
        for path in config.dagster_paths:
            if path.is_dir():
                files.extend(_under(path, suffixes=['.py'], fold=FOLD_PATHS))
            elif path.is_file():
                files.append(path)
        return config.inside(files)
    candidates = iter_files(config, '.py')
    return [
        path for path, (_, dagster) in zip(candidates, scan_python_files(candidates), strict=True) if dagster
    ]


SPARK_SUFFIXES = ('.py', '.ipynb', '.sql')
"""What a Spark job's file may be: PySpark, a notebook, or a pipeline's SQL."""


def _dbt_owned(projects: Sequence[DbtProject]) -> tuple[list[Path], tuple[str, ...]]:
    """The paths a dbt project owns (its models, macros, seeds, analyses and target), and the
    prefix that holds what is under one of them."""
    owned = [p.resolve() for project in projects for p in [*project.source_paths, project.target_path]]
    owned += [(project.root / name).resolve() for project in projects for name in ('analyses', 'analysis')]
    # A path is under a base when it is the base or starts with it and a separator.
    return owned, tuple(f'{base}{os.sep}' for base in owned)


def discover_spark_files(config: Config, projects: Sequence[DbtProject] = ()) -> list[Path]:
    """PySpark jobs: the configured paths, or every Python file that uses Spark SQL. A ``.sql`` file
    in a dbt project's own paths (its models, macros and analyses) is dbt's, not a pipeline's."""
    if config.spark_paths is not None:
        files: list[Path] = []
        for path in config.spark_paths:
            if path.is_dir():
                files.extend(
                    f
                    for f in _under(path, suffixes=list(SPARK_SUFFIXES), fold=FOLD_PATHS)
                    if f.suffix == '.py' or _is_spark(f, '', ())
                )
            elif path.is_file():
                files.append(path)
        return config.inside(files)
    walked = _walk(config, suffixes=list(SPARK_SUFFIXES))
    found = config.inside_walked(walked)
    owned, inside = _dbt_owned(projects)
    # A file the walk found that is not a link has no link in its path, so it is its own resolved
    # path when the root is.
    real = config.root.resolve() == config.root
    links = {name for name, link in walked if link}

    def in_dbt_project(path: Path) -> bool:
        if not owned:
            return False
        resolved = path.resolve() if not real or str(path) in links else path
        return resolved in owned or str(resolved).startswith(inside)

    return [
        path
        for path in found
        if not (path.suffix == '.sql' and in_dbt_project(path)) and _is_spark(path, '', ())
    ]


def discover_bundle_files(config: Config) -> list[Path]:
    """Databricks asset bundle files: ``databricks.yml`` and the YAML files that declare jobs or
    pipelines as bundle resources."""

    found = config.inside_walked(_walk(config, suffixes=['.yml', '.yaml']))
    return [path for path in found if _is_bundle(path, '', ())]


def discover_looker_files(config: Config) -> list[Path]:
    """LookML files (``*.lkml``): the configured paths, or every one in the repository."""
    from konstruct.inputs.looker import INPUT

    return discover_input_files(config, 'looker', INPUT.patterns)


def discover_powerbi_files(config: Config) -> list[Path]:
    """Power BI TMDL files (``*.tmdl``): the configured paths, or every one in the repository."""
    if config.powerbi_paths is not None:
        files: list[Path] = []
        for path in config.powerbi_paths:
            if path.is_dir():
                files.extend(_under(path, suffixes=['.tmdl'], fold=FOLD_PATHS))
            elif path.is_file():
                files.append(path)
        return config.inside(files)
    return list(iter_files(config, '.tmdl'))


def discover_adf_files(config: Config) -> list[Path]:
    """Azure Data Factory, Synapse and Fabric files: the configured paths, or the JSON of a factory's
    resource folders, ARM templates and Fabric pipelines anywhere in the repository."""
    from konstruct._core import adf_is_factory_file

    if config.adf_paths is not None:
        files: list[Path] = []
        for path in config.adf_paths:
            if path.is_dir():
                files.extend(_under(path, suffixes=['.json', '.platform'], fold=FOLD_PATHS))
            elif path.is_file():
                files.append(path)
        return config.inside(files)
    walked = config.inside_walked(_walk(config, suffixes=['.json', '.platform'], fold=FOLD_PATHS))
    return [p for p in walked if adf_is_factory_file(relative_text(p, config.root))]


def discover_ssis_files(config: Config) -> list[Path]:
    """SSIS packages, connection managers and projects: the configured paths, or every one in the
    repository."""
    suffixes = ['.dtsx', '.conmgr', '.dtproj', '.params']
    if config.ssis_paths is not None:
        files: list[Path] = []
        for path in config.ssis_paths:
            if path.is_dir():
                files.extend(_under(path, suffixes=suffixes, fold=True))
            elif path.is_file():
                files.append(path)
        return [p for p in config.inside(files) if _ssis_kind(p)]
    return [p for p in config.inside_walked(_walk(config, suffixes=suffixes, fold=True)) if _ssis_kind(p)]


def _ssis_kind(path: Path) -> bool:
    """Whether a file is an SSIS file: ``.params`` is only ``Project.params``."""
    return path.suffix.lower() != '.params' or path.name.lower() == 'project.params'


def discover_definitions_files(config: Config) -> list[Path]:
    """``definitions.yml`` files: the configured paths, or every one in the repository."""
    from konstruct.semantics.definitions import FILE_NAMES

    if config.definitions_paths is not None:
        files: list[Path] = []
        for path in config.definitions_paths:
            if path.is_dir():
                files.extend(_under(path, patterns=list(FILE_NAMES), skip=False))
            elif path.is_file():
                files.append(path)
        return config.inside(files)
    return [p for name in FILE_NAMES for p in config.inside_walked(_walk(config, patterns=[name]))]


def discover_glossary_files(config: Config) -> list[Path]:
    """Glossary files of business terms: the configured paths, or every ``glossary.*`` and
    ``*.glossary.*`` file of a format Konstruct reads in the repository."""
    from konstruct.semantics.glossary import FILE_NAMES

    if config.glossary_paths is not None:
        files: list[Path] = []
        for path in config.glossary_paths:
            if path.is_dir():
                files.extend(_under(path, patterns=list(FILE_NAMES), skip=False))
            elif path.is_file():
                files.append(path)
        return config.inside(files)
    return config.inside_walked(_walk(config, patterns=list(FILE_NAMES)))


def discover_ossie_files(config: Config) -> list[Path]:
    """Apache Ossie semantic models: the configured paths, or every ``*.ossie.yaml`` in the repository."""

    from konstruct.semantics.ossie import FILE_SUFFIXES

    if config.ossie_paths is not None:
        files: list[Path] = []
        for path in config.ossie_paths:
            if path.is_dir():
                files.extend(_under(path, suffixes=list(FILE_SUFFIXES), skip=False))
            elif path.is_file():
                files.append(path)
        return config.inside(files)
    return [p for suffix in FILE_SUFFIXES for p in iter_files(config, suffix)]


def discover_ingestion_files(config: Config) -> list[tuple[Path, str]]:
    """Loader configuration files (dlt pipelines, ``meltano.yml``, Singer catalogs and the rest),
    each with its format: the configured paths, or every file in the repository whose name and
    text show a format Konstruct reads. Larger files are not configuration and are not read."""
    from konstruct.inputs.ingestion import SUFFIXES

    candidates: list[Path] = []
    if config.ingestion_paths is not None:
        for path in config.ingestion_paths:
            if path.is_dir():
                candidates.extend(_under(path, suffixes=list(SUFFIXES), fold=True))
            elif path.is_file():
                candidates.append(path)
    else:
        candidates = [Path(name) for name, _ in _walk(config, suffixes=list(SUFFIXES), fold=True)]
    # The path inside the project: a tap-<name> directory says a state file is a tap's. String
    # slicing, as pathlib's relative paths cost more than discovery's reading of most files.
    root = f'{config.root}{os.sep}'
    found = []
    for path in config.inside(candidates):
        name = str(path)
        kind = _loader_kind(path, (name[len(root) :] if name.startswith(root) else name).replace(os.sep, '/'))
        if kind is not None:
            found.append((path, kind))
    return found


def discover_sql_files(
    config: Config,
    projects: list[DbtProject],
    used: set[Path],
    spark: Sequence[Path] | None = None,
) -> list[Path]:
    if config.sql_paths is not None:
        files: list[Path] = []
        for pattern in config.sql_paths:
            # The files the glob gives that the test takes, so the check for a new file beside one
            # of them (FINDS['globs']) takes exactly what discovery does.
            globbed = (p for p in config.root.glob(pattern) if p.is_file())
            files.extend(
                sorted(p for p in globbed if FINDS['globs'](p, relative_text(p, config.root), (pattern,)))
            )
        claimed = _pipeline_sql(config, projects, spark)
        return [f for f in config.inside(files) if f.resolve() not in used and f not in claimed]
    owned, inside = _dbt_owned(projects)
    # A file the walk found that is not a link has no link in its path, so it is its own resolved path
    # when the root is.
    real = config.root.resolve() == config.root
    found = _walk(config, suffixes=['.sql'])
    links = {name for name, link in found if link}
    result = []
    claimed = _pipeline_sql(config, projects, spark)
    for path in config.inside_walked(found):
        resolved = path.resolve() if not real or str(path) in links else path
        if resolved in used or str(resolved).startswith(inside) or resolved in owned or path in claimed:
            continue
        result.append(path)
    return result


def _pipeline_sql(config: Config, projects: Sequence[DbtProject], spark: Sequence[Path] | None) -> set[Path]:
    """The ``.sql`` files that Spark reads (a pipeline's SQL), which the SQL reader leaves alone.
    ``spark`` is what discovery already found, so a build looks once."""
    found = spark if spark is not None else discover_spark_files(config, projects)
    return {p for p in found if p.suffix == '.sql'}


def discover_warehouses(config: Config, projects: list[DbtProject]) -> list[WarehouseConfig]:
    """The warehouses to read: those configured, or else each dbt profile's and every DuckDB file
    in the project. Each is marked trusted or not (see :class:`WarehouseConfig`); none is opened."""
    if config.warehouses is not None:
        return list(config.warehouses)
    if not config.discover_warehouses:
        return []
    found: list[WarehouseConfig] = []
    seen_paths: set[Path] = set()
    for project in projects:
        profile = _dbt_profile_target(project, config)
        if not profile:
            continue
        target, trusted = profile
        source = f'dbt profile {project.profile}'
        kind = str(target.get('type', '')).lower()
        if kind == 'duckdb' and target.get('path') and target['path'] != ':memory:':
            path = Path(str(target['path']))
            path = path if path.is_absolute() or _templated(str(path)) else project.root / path
            if _templated(str(path)):
                found.append(WarehouseConfig('duckdb', {'path': str(path)}, source=source, trusted=False))
            elif path.is_file() and path.resolve() not in seen_paths:
                seen_paths.add(path.resolve())
                found.append(WarehouseConfig('duckdb', {'path': str(path)}, source=source, trusted=trusted))
        elif kind in ('postgres', 'postgresql'):
            keys = ('host', 'port', 'user', 'password', 'pass', 'dbname', 'database', 'sslmode')
            options = {k: target.get(k) for k in keys}
            found.append(WarehouseConfig('postgres', options, source=source, trusted=trusted))
        elif kind == 'snowflake':
            keys = ('account', 'user', 'password', 'role', 'warehouse', 'database', 'schema', 'authenticator')
            options = {k: target[k] for k in keys if target.get(k)}
            if target.get('private_key_path'):
                options['private_key_file'] = target['private_key_path']
            found.append(WarehouseConfig('snowflake', options, source=source, trusted=trusted))
        elif kind == 'bigquery':
            found.append(
                WarehouseConfig(
                    'bigquery',
                    {
                        'project': target.get('project') or target.get('database'),
                        'location': target.get('location'),
                    },
                    source=source,
                    trusted=trusted,
                )
            )
        elif kind == 'databricks':
            options = {
                'server_hostname': target.get('host'),
                'http_path': target.get('http_path'),
                'access_token': target.get('token'),
                'catalog': target.get('catalog'),
                'schema': target.get('schema'),
            }
            found.append(
                WarehouseConfig(
                    'databricks', {k: v for k, v in options.items() if v}, source=source, trusted=trusted
                )
            )
        elif kind == 'trino':
            options = {
                'host': target.get('host'),
                'port': int(target['port']) if str(target.get('port') or '').isdigit() else None,
                'user': target.get('user'),
                'catalog': target.get('database'),
                'schema': target.get('schema'),
                'http_scheme': target.get('http_scheme'),
            }
            method = str(target.get('method') or 'none').lower()
            if method == 'ldap' and target.get('password'):
                options['password'] = target.get('password')
            elif method == 'jwt' and target.get('jwt_token'):
                options['token'] = target.get('jwt_token')
            elif method not in ('none', 'ldap', 'jwt'):
                options['unsupported_method'] = method
            found.append(
                WarehouseConfig(
                    'trino', {k: v for k, v in options.items() if v}, source=source, trusted=trusted
                )
            )
    for path in _walk_files(config, '.duckdb'):  # their own rule refuses links out, trusted or not
        if path.resolve() not in seen_paths:
            seen_paths.add(path.resolve())
            # No trust record names a file found later, so it is opened only inside the project,
            # which also refuses a symbolic link that leads outside it.
            found.append(WarehouseConfig('duckdb', {'path': str(path)}, source='discovered', trusted=False))
    return found


def _profile_files(project: DbtProject, root: Path) -> list[tuple[Path, bool]]:
    """The profiles.yml files a dbt project's profile can come from, in dbt's order
    (:func:`konstruct.inputs.dbt.profile_paths`), each with whether it is the user's own:
    ``DBT_PROFILES_DIR`` outside the project and ``~/.dbt/profiles.yml`` are, the dbt project's own
    file and anything else in the project are not."""
    from konstruct.inputs.dbt import profile_paths

    own = (project.root / 'profiles.yml').resolve()

    def users(path: Path) -> bool:
        resolved = path.resolve()
        return resolved != own and not resolved.is_relative_to(root)

    return [(path, users(path)) for path in profile_paths(project)]


def dbt_projects(config: Config) -> list[DbtProject]:
    """The dbt projects ``config`` builds: those ``[dbt] projects`` names, or every one found; for
    a repository built from GitHub (:attr:`Config.repository`), each read without the user's own
    dbt settings (:attr:`~konstruct.inputs.dbt.DbtProject.user_settings`)."""
    from konstruct.inputs import dbt

    if config.dbt_projects is not None:
        found = [p for r in config.dbt_projects if (p := dbt.read_project(r, config.root))]
    else:
        found = [p for p in dbt.find_projects(config.root, config.tree()) if not config.excluded(p.root)]
    for project in found:
        # A repository built from GitHub is read as it is, whatever the machine's dbt settings.
        project.user_settings = config.user_settings and config.repository is None
    return found


def repository_profiles(config: Config, projects: list[DbtProject]) -> list[Path]:
    """The repository's own profiles.yml files that ``projects`` (``config``'s dbt projects) can
    read, which need trust before Konstruct connects with them."""
    found: dict[Path, None] = {}
    for project in projects:
        for path, users in _profile_files(project, config.root):
            if not users and path.is_file():
                found.setdefault(path.resolve())
    return list(found)


def _dbt_profile_target(project: DbtProject, config: Config) -> tuple[dict[str, Any], bool] | None:
    """The target of the project's dbt profile (:func:`konstruct.inputs.dbt.profile_target`), and
    whether it is trusted: read from the user's own profiles.yml, or from the repository's once it
    is trusted. ``[dbt] target`` chooses the target models are rendered for, not the connection, so
    the target connected to is ``DBT_TARGET``'s, else the profile's."""
    from konstruct.inputs.dbt import profile_target

    users = dict(_profile_files(project, config.root))
    chosen = profile_target(project, expand=lambda path: users.get(path, False) or config.trusted)
    if chosen is None or chosen.output is None:
        return None
    return chosen.output, users.get(chosen.path, False) or config.trusted

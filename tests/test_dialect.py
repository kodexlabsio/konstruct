"""The SQL dialect a build reads a dbt project's SQL in when no option, configuration or manifest
names one: that of the warehouse it connects to, else the type of the project's dbt profile, else
the one adapter the repository's own files name, else sqlglot's default; the adapter its models
are rendered for; and what the build says of where its dialect came from."""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from konstruct.core.graph import Graph
from konstruct.core.sql import DIALECTS, dialect_for
from konstruct.engine.build import build
from konstruct.engine.config import load_config
from konstruct.inputs import dbt
from konstruct.inputs.dialect import describe
from konstruct.interfaces.cli import main


@pytest.fixture(autouse=True)
def _no_user_profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No profile of the machine's user, and no target or profile folder from the environment."""
    monkeypatch.setenv('HOME', str(tmp_path / 'home'))
    monkeypatch.delenv('DBT_PROFILES_DIR', raising=False)
    monkeypatch.delenv('DBT_TARGET', raising=False)


def test_what_each_source_says() -> None:
    assert describe('duckdb', 'option') == 'duckdb (given with --dialect)'
    assert describe('duckdb', 'configuration') == 'duckdb (set in the configuration)'
    assert describe('duckdb', 'manifest') == 'duckdb (the adapter of the dbt manifest)'
    assert describe('duckdb', 'warehouse') == 'duckdb (from the warehouse)'
    assert describe('snowflake', 'profile') == 'snowflake (from the dbt profile)'
    assert describe(None, 'default') == 'sqlglot default (none found; pass --dialect)'
    # A graph built before the source was recorded.
    assert describe('duckdb', None) == 'duckdb'
    assert describe(None, None) == 'sqlglot default'


# Builds


def transit(root: Path, model: str, name: str = 'transit') -> None:
    """A dbt project with no manifest, no profile and one model reading a source."""
    root.mkdir(parents=True, exist_ok=True)
    (root / 'dbt_project.yml').write_text(f'name: {name}\nprofile: {name}\n')
    (root / 'models').mkdir()
    (root / 'models' / 'sources.yml').write_text(
        'version: 2\nsources:\n  - name: raw\n    tables:\n      - name: feeds\n'
    )
    (root / 'models' / 'checks.sql').write_text(model)


# In BigQuery a double-quoted name is a string; in every other dialect it is a column.
QUOTED = "select id, \"#a feed is listed\" as check_name\nfrom {{ source('raw', 'feeds') }}\n"

BIGQUERY_MODEL = (
    "{{ config(materialized='table', partition_by={'field': 'dt', 'data_type': 'date'}) }}\n"
    'select dt, safe_cast(id as int64) as id, "#a feed is listed" as check_name\n'
    "from {{ source('raw', 'feeds') }}\n"
)


def built(root: Path, dialect: str | None = None, warehouses: bool = False) -> Graph:
    config = load_config(root)
    config.override(run_dbt=False, warehouses=warehouses, dialect=dialect)
    return build(config).graph


def node(graph: Graph, kind: str, name: str) -> str:
    return next(n.id for n in graph.nodes.values() if n.kind == kind and n.name == name)


def read_as_string(graph: Graph, model: str) -> bool:
    """Whether the model's double-quoted name was read as a string (BigQuery) rather than a column."""
    return graph.out_edges(f'{model}#check_name', 'derived_from') == []


def meta(graph: Graph) -> tuple[str | None, str, list[str]]:
    return graph.meta['dialect'], graph.meta['dialect_source'], graph.meta['dialect_evidence']


def test_the_profiles_type_names_the_dialect_without_trust(tmp_path: Path) -> None:
    # The repository's own profile is read as data, untrusted: its type, never its connection.
    transit(tmp_path, QUOTED)
    (tmp_path / 'profiles.yml').write_text(
        'transit:\n  target: dev\n  outputs:\n'
        '    prod: {type: snowflake, account: "{{ env_var(\'ACCOUNT\') }}"}\n'
        '    dev: {type: bigquery}\n'
    )
    graph = built(tmp_path)
    assert meta(graph) == ('bigquery', 'profile', ['transit'])
    assert read_as_string(graph, node(graph, 'model', 'checks'))
    # A target the profile does not have: the type its targets share.
    (tmp_path / 'profiles.yml').write_text('transit:\n  target: ci\n  outputs:\n    dev: {type: bigquery}\n')
    assert built(tmp_path).meta['dialect'] == 'bigquery'


def test_the_dialect_given_is_used_over_the_profiles(tmp_path: Path) -> None:
    transit(tmp_path, QUOTED)
    (tmp_path / 'profiles.yml').write_text('transit:\n  target: dev\n  outputs:\n    dev: {type: bigquery}\n')
    graph = built(tmp_path, dialect='duckdb')
    assert meta(graph) == ('duckdb', 'option', [])
    assert not read_as_string(graph, node(graph, 'model', 'checks'))
    (tmp_path / 'konstruct.toml').write_text('dialect = "duckdb"\n')
    assert built(tmp_path).meta['dialect_source'] == 'configuration'


def test_nothing_is_inferred_from_the_projects_files(tmp_path: Path) -> None:
    # SAFE_CAST, partition_by with a field and a backtick name name no dialect: only an option,
    # the configuration, a manifest, a warehouse or a profile does.
    transit(tmp_path, BIGQUERY_MODEL + '-- `my-project.raw.feeds`\n')
    graph = built(tmp_path)
    assert meta(graph) == (None, 'default', [])
    assert not read_as_string(graph, node(graph, 'model', 'checks'))


def test_a_type_written_as_a_template_is_not_read(tmp_path: Path) -> None:
    transit(tmp_path, 'select id from {{ source("raw", "feeds") }}\n')
    (tmp_path / 'profiles.yml').write_text(
        'transit:\n  target: dev\n  outputs:\n    dev: {type: "{{ env_var(\'DBT_TYPE\') }}"}\n'
    )
    graph = built(tmp_path)
    assert (graph.meta['dialect'], graph.meta['dialect_source']) == (None, 'default')
    # Nor is another target's type used in its place.
    (tmp_path / 'profiles.yml').write_text(
        'transit:\n  target: dev\n  outputs:\n    dev: {type: "{{ env_var(\'DBT_TYPE\') }}"}\n'
        '    ci: {type: duckdb}\n'
    )
    assert built(tmp_path).meta['dialect_source'] == 'default'


# dbt's cross-database macros, and a macro of the project dispatched by adapter whose default is
# BigQuery's type, which Snowflake and Redshift do not parse.
CROSS_DATABASE = """select
    cast(id as {{ dbt.type_string() }}) as id_text,
    {{ dbt.concat(['id', "'-'", 'amount']) }} as label,
    {{ dbt.safe_cast('amount', dbt.type_float()) }} as amount_float,
    {{ dbt.cast('amount', dbt.type_numeric()) }} as amount_numeric,
    cast(amount as {{ type_amount() }}) as amount_value,
    {{ dbt.datediff('created_at', 'updated_at', 'day') }} as gap
from {{ source('raw', 'orders') }}
"""

DISPATCHED = """{% macro type_amount() %}{{ return(adapter.dispatch('type_amount', 'transit')()) }}{% endmacro %}
{% macro default__type_amount() %}float64{% endmacro %}
{% macro snowflake__type_amount() %}float{% endmacro %}
{% macro postgres__type_amount() %}float{% endmacro %}
"""


def cross_database(root: Path, model: str) -> None:
    transit(root, model)
    (root / 'models' / 'sources.yml').write_text(
        'version: 2\nsources:\n  - name: raw\n    tables:\n      - name: orders\n        columns:\n'
        '          - name: id\n          - name: created_at\n          - name: updated_at\n'
        '          - name: amount\n'
    )
    (root / 'macros').mkdir()
    (root / 'macros' / 'types.sql').write_text(DISPATCHED)


def typed(root: Path, kind: str) -> None:
    """The project's profile, whose one target is of the adapter type ``kind``."""
    (root / 'profiles.yml').write_text(f'transit:\n  target: dev\n  outputs:\n    dev: {{type: {kind}}}\n')


def traced(graph: Graph, model: str) -> tuple[int, int]:
    """How many of the model's columns have lineage, and how many it has."""
    columns = graph.columns_of(model)
    return sum(1 for c in columns if graph.out_edges(c.id, 'derived_from')), len(columns)


@pytest.mark.parametrize('kind', ['snowflake', 'bigquery', 'redshift'])
def test_models_are_rendered_for_the_profiles_adapter(tmp_path: Path, kind: str) -> None:
    """A model dbt has not compiled is rendered for the adapter the profile names, as dbt renders
    it, so ``adapter.dispatch`` chooses that adapter's macros (Postgres's for Redshift, which is
    built on it), and its SQL then parses in that adapter's dialect: its lineage is at least what
    it is read with no profile."""
    cross_database(tmp_path, CROSS_DATABASE)
    without = traced(built(tmp_path), 'model.transit.checks')
    assert without == (6, 6)
    typed(tmp_path, kind)
    graph = built(tmp_path)
    assert meta(graph)[:2] == (dialect_for(kind), 'profile')
    assert traced(graph, 'model.transit.checks') == without
    assert not [w for w in graph.warnings if 'checks' in w]


@pytest.mark.parametrize(
    ('kind', 'expression'),
    [
        ('bigquery', "{{ dbt.date_trunc('month', 'created_at') }}"),
        ('redshift', "{{ dbt.dateadd('day', 1, 'created_at') }}"),
        ('snowflake', "{{ dbt.cast('amount', api.Column.translate_type('string')) }}"),
        ('snowflake', 'cast(amount as {{ type_string() }})'),
        ('bigquery', 'cast(amount as {{ dbt.type_int() }})'),
        ('postgres', "{{ dbt.dateadd('day', 1, 'created_at') }}"),
    ],
)
def test_cross_database_macros_are_written_for_the_adapter(
    tmp_path: Path, kind: str, expression: str
) -> None:
    cross_database(tmp_path, f"select {expression} as moment from {{{{ source('raw', 'orders') }}}}\n")
    typed(tmp_path, kind)
    assert traced(built(tmp_path), 'model.transit.checks') == (1, 1)


@pytest.mark.parametrize('kind', ['snowflake', 'bigquery', 'redshift', 'databricks', 'postgres', 'duckdb'])
@pytest.mark.parametrize(
    'expression',
    [
        'cast(amount as {{ api.Column.string_type(255) }})',
        "cast(amount as {{ api.Column.numeric_type('numeric', none, none) }})",
        "cast(amount as {{ api.Column.numeric_type('numeric', 12, 4) }})",
    ],
)
def test_the_api_columns_types_are_written_for_the_adapter(
    tmp_path: Path, kind: str, expression: str
) -> None:
    cross_database(tmp_path, f"select {expression} as a, created_at from {{{{ source('raw', 'orders') }}}}\n")
    typed(tmp_path, kind)
    assert traced(built(tmp_path), 'model.transit.checks') == (2, 2)


@pytest.mark.parametrize('kind', ['glue', 'vertica', 'firebolt', 'impala', 'no_such_engine'])
def test_a_profile_type_konstruct_cannot_read_keeps_the_default(tmp_path: Path, kind: str) -> None:
    transit(tmp_path, QUOTED)
    typed(tmp_path, kind)
    graph = built(tmp_path)
    assert meta(graph) == (None, 'default', [])
    unread = (
        f'dbt: transit: adapter type {kind} is not a dialect Konstruct reads; '
        'the dialect is chosen as if no adapter were named'
    )
    assert graph.warnings.count(unread) == 1
    assert graph.columns_of(node(graph, 'model', 'checks'))


def test_a_manifest_adapter_konstruct_cannot_read_keeps_the_default(tmp_path: Path) -> None:
    from tests.test_dbt import _manifest

    manifest = _manifest()
    manifest['metadata']['adapter_type'] = 'glue'
    (tmp_path / 'dbt_project.yml').write_text('name: shop\n')
    (tmp_path / 'target').mkdir()
    (tmp_path / 'target' / 'manifest.json').write_text(json.dumps(manifest))
    loaded = dbt.load(dbt.find_projects(tmp_path)[0], Graph(), dialect=None)
    assert loaded is not None and loaded.dialect is None
    graph = built(tmp_path)
    assert meta(graph) == (None, 'default', [])
    unread = [w for w in graph.warnings if 'is not a dialect Konstruct reads' in w]
    assert unread == [
        'dbt: shop: adapter type glue is not a dialect Konstruct reads; '
        'the dialect is chosen as if no adapter were named'
    ]
    assert graph.columns_of('model.shop.daily')


def test_a_connected_warehouse_comes_before_the_profile(tmp_path: Path) -> None:
    import duckdb

    transit(tmp_path, QUOTED)
    (tmp_path / 'profiles.yml').write_text('transit:\n  target: dev\n  outputs:\n    dev: {type: bigquery}\n')
    connection = duckdb.connect(str(tmp_path / 'warehouse.duckdb'))
    connection.execute('create table feeds (id int)')
    connection.close()
    graph = built(tmp_path, warehouses=True)
    assert meta(graph) == ('duckdb', 'warehouse', [])
    assert not read_as_string(graph, node(graph, 'model', 'checks'))


def test_one_projects_profile_is_not_applied_to_another(tmp_path: Path) -> None:
    transit(tmp_path / 'lake', QUOTED, name='lake')
    (tmp_path / 'lake' / 'profiles.yml').write_text(
        'lake:\n  target: dev\n  outputs:\n    dev: {type: bigquery}\n'
    )
    transit(tmp_path / 'shop', QUOTED, name='shop')
    graph = built(tmp_path)
    # The build's own SQL is read as the first profile says; the project without one keeps the default.
    assert meta(graph) == ('bigquery', 'profile', ['lake'])
    assert read_as_string(graph, 'model.lake.checks')
    assert not read_as_string(graph, 'model.shop.checks')
    # An option is every project's.
    graph = built(tmp_path, dialect='bigquery')
    assert read_as_string(graph, 'model.shop.checks')


@pytest.mark.parametrize(
    ('toml', 'environment', 'profile', 'expected'),
    [
        ('', None, 'transit:\n  target: dev\n', 'duckdb'),
        ('[dbt]\ntarget = "prod"\n', None, 'transit:\n  target: dev\n', 'bigquery'),
        ('', 'prod', 'transit:\n  target: dev\n', 'bigquery'),
        ('[dbt]\ntarget = "dev"\n', 'prod', 'transit:\n  target: dev\n', 'duckdb'),
        # A profile that names no target is read for dbt's default, dev.
        ('', None, 'transit:\n', 'duckdb'),
    ],
    ids=['profile', 'configuration', 'environment', 'configuration-over-environment', 'dev'],
)
def test_the_target_whose_type_is_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    toml: str,
    environment: str | None,
    profile: str,
    expected: str,
) -> None:
    transit(tmp_path, QUOTED)
    (tmp_path / 'konstruct.toml').write_text(toml)
    if environment:
        monkeypatch.setenv('DBT_TARGET', environment)
    (tmp_path / 'profiles.yml').write_text(
        f'{profile}  outputs:\n    dev: {{type: duckdb}}\n    prod: {{type: bigquery}}\n'
    )
    assert built(tmp_path).meta['dialect'] == expected


def test_the_first_profiles_file_that_has_the_profile_is_the_one_read(tmp_path: Path) -> None:
    """As dbt reads them: a later profiles.yml is not consulted for a target the first lacks."""
    transit(tmp_path, QUOTED)
    (tmp_path / 'profiles.yml').write_text(
        'transit:\n  target: prod\n  outputs:\n    dev: {type: bigquery}\n'
    )
    (tmp_path / 'home' / '.dbt').mkdir(parents=True)
    (tmp_path / 'home' / '.dbt' / 'profiles.yml').write_text(
        'transit:\n  target: prod\n  outputs:\n    prod: {type: snowflake}\n'
    )
    assert built(tmp_path).meta['dialect'] == 'bigquery'


def test_the_profiles_target_is_not_in_the_outputs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    transit(tmp_path, QUOTED)
    (tmp_path / 'profiles.yml').write_text(
        'transit:\n  target: secrettarget42\n  outputs:\n    secrettarget42: {type: bigquery}\n'
    )
    assert main(['--no-color', 'build', str(tmp_path), '--no-dbt', '--no-warehouse']) == 0
    why = 'bigquery (from the dbt profile)'
    assert f'  dialect   {why}' in capsys.readouterr().out.splitlines()
    out = tmp_path / 'konstruct-out'
    assert f'SQL dialect: {why}.' in (out / 'REPORT.md').read_text()
    assert main(['build', str(tmp_path), '--no-dbt', '--no-warehouse', '--json']) == 0
    printed = capsys.readouterr().out
    assert json.loads(printed)['dialect'] == {
        'name': 'bigquery',
        'source': 'profile',
        'evidence': ['transit'],
    }
    for text in (printed, (out / 'REPORT.md').read_text(), (out / 'graph.json').read_text()):
        assert 'secrettarget42' not in text


def test_a_profiles_dir_in_the_repository_is_read_only_as_its_own_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``DBT_PROFILES_DIR`` naming a folder of the repository reads the repository's file, so a
    link there to a file elsewhere on the machine is not read, as the project's own is not."""
    root = tmp_path / 'repo'
    transit(root / 'shop', QUOTED, name='shop')
    outside = tmp_path / 'outside' / 'profiles.yml'
    outside.parent.mkdir()
    outside.write_text('shop:\n  target: dev\n  outputs:\n    dev: {type: bigquery}\n')
    (root / 'ci').mkdir()
    (root / 'ci' / 'profiles.yml').symlink_to(outside)
    monkeypatch.setenv('DBT_PROFILES_DIR', '../ci')
    project = dbt.read_project(root / 'shop', repository=root)
    assert project is not None
    assert root / 'shop' / '../ci' / 'profiles.yml' not in dbt.profile_paths(project)
    assert built(root).meta['dialect_source'] == 'default'
    # A regular file there is the repository's profile, read as data.
    (root / 'ci' / 'profiles.yml').unlink()
    (root / 'ci' / 'profiles.yml').write_text(outside.read_text())
    assert built(root).meta['dialect'] == 'bigquery'
    # A folder outside the repository is the user's choice, link or not.
    (root / 'ci' / 'profiles.yml').unlink()
    monkeypatch.setenv('DBT_PROFILES_DIR', str(tmp_path / 'linked'))
    (tmp_path / 'linked').mkdir()
    (tmp_path / 'linked' / 'profiles.yml').symlink_to(outside)
    assert built(root).meta['dialect'] == 'bigquery'


def test_each_profiles_file_is_parsed_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from konstruct.core import yamlio

    transit(tmp_path, QUOTED)
    (tmp_path / 'profiles.yml').write_text('transit:\n  target: dev\n  outputs:\n    dev: {type: bigquery}\n')
    read = yamlio.read
    parsed: list[Path] = []

    def counted(path: Path) -> object:
        if Path(path).name == 'profiles.yml':
            parsed.append(Path(path))
        return read(path)

    monkeypatch.setattr(yamlio, 'read', counted)
    assert built(tmp_path).meta['dialect'] == 'bigquery'
    assert parsed == [tmp_path / 'profiles.yml']


def test_a_manifest_and_a_profile_konstruct_cannot_read_are_warned_of_once(tmp_path: Path) -> None:
    from tests.test_dbt import _manifest

    manifest = _manifest()
    manifest['metadata']['adapter_type'] = 'glue'
    (tmp_path / 'dbt_project.yml').write_text('name: shop\nprofile: shop\n')
    (tmp_path / 'profiles.yml').write_text('shop:\n  target: dev\n  outputs:\n    dev: {type: glue}\n')
    (tmp_path / 'target').mkdir()
    (tmp_path / 'target' / 'manifest.json').write_text(json.dumps(manifest))
    graph = built(tmp_path)
    assert [w for w in graph.warnings if 'is not a dialect Konstruct reads' in w] == [
        'dbt: shop: adapter type glue is not a dialect Konstruct reads; '
        'the dialect is chosen as if no adapter were named'
    ]


@pytest.mark.parametrize('kind', ['"glue\\e[31m"', '"glue\\nwarning: forged"', '"big\\tquery"'])
def test_a_type_that_is_not_plain_text_names_nothing(tmp_path: Path, kind: str) -> None:
    """No control character or line break of a repository's profile reaches a warning."""
    transit(tmp_path, QUOTED)
    typed(tmp_path, kind)
    graph = built(tmp_path)
    assert meta(graph) == (None, 'default', [])
    assert not [w for w in graph.warnings if 'adapter type' in w]
    assert all(w.isprintable() for w in graph.warnings)


@pytest.mark.parametrize(
    'kind', ['"BigQuery "', '"x' + 'y' * 64 + '"', '"big-query"', '"big query"', '"bigquery;drop"', '"a.b"']
)
def test_a_type_outside_the_adapter_alphabet_or_too_long_is_an_unknown_adapter(
    tmp_path: Path, kind: str
) -> None:
    """Only lower-case letters, digits and underscores, up to 64, are an adapter's name: nothing
    else of a repository's profile reaches a warning, REPORT.md or graph.json."""
    transit(tmp_path, QUOTED)
    typed(tmp_path, kind)
    graph = built(tmp_path)
    if kind == '"BigQuery "':  # lower-cased and trimmed, then a name
        assert meta(graph)[:2] == ('bigquery', 'profile')
        return
    assert meta(graph) == (None, 'default', [])
    assert not [w for w in graph.warnings if 'adapter type' in w]
    assert kind.strip('"') not in json.dumps(graph.meta)


def test_each_projects_models_are_compared_in_its_own_dialect(tmp_path: Path) -> None:
    """One project's profile names the build's dialect, but a model of a project with none is
    compared, by diff and review, in the dialect the build read it in."""
    from konstruct.interfaces.project import Project
    from tests.test_diff import git

    root = tmp_path / 'repo'
    model = "select id, status from {{ source('raw', 'orders') }}\n"
    for name in ('shop_a', 'shop_b'):
        transit(root / name, model, name=name)
        (root / name / 'models' / 'sources.yml').write_text(
            'version: 2\nsources:\n  - name: raw\n    tables:\n      - name: orders\n        columns:\n'
            '          - name: id\n          - name: status\n'
        )
    (root / 'shop_a' / 'profiles.yml').write_text(
        'shop_a:\n  target: dev\n  outputs:\n    dev: {type: bigquery}\n'
    )
    (root / '.gitignore').write_text('konstruct-out/\n')
    git(root, 'init', '-q', '-b', 'main')
    git(root, 'add', '-A')
    git(root, 'commit', '-qm', 'base')
    project = Project(root)
    graph = project.build(run_dbt=False, warehouses=False).graph
    assert meta(graph) == ('bigquery', 'profile', ['shop_a'])
    # Only the model whose dialect is not the build's records its own.
    assert 'dialect' not in graph.nodes['model.shop_a.checks'].attrs
    assert graph.nodes['model.shop_b.checks'].attrs['dialect'] is None
    from konstruct.inputs.dialect import dialect_of

    assert dialect_of(graph, 'model.shop_a.checks') == 'bigquery'
    assert dialect_of(graph, 'model.shop_b.checks') is None
    for name in ('shop_a', 'shop_b'):
        (root / name / 'models' / 'checks.sql').write_text(
            "select id, status, \"status\" as st2 from {{ source('raw', 'orders') }}\n"
        )
    changes = {
        relation['path'].partition('/')[0]: column['after']
        for relation in project.diff(base='main').to_dict()['relations']
        for column in relation['columns']
        if column['column'] == 'st2'
    }
    # In BigQuery a double-quoted name is a string; in shop_b, read in the default, a column.
    assert changes == {'shop_a': "'status'", 'shop_b': 'shop_b.raw.orders.status'}


def test_a_profile_changed_between_builds_is_read_again(tmp_path: Path) -> None:
    """A profiles.yml rewritten in place, its size, inode and time of change kept, is read again
    by the next build: what a build parses lasts only as long as the build."""
    import os

    transit(tmp_path, QUOTED)
    profile = tmp_path / 'profiles.yml'
    profile.write_text('transit:\n  target: dev\n  outputs:\n    dev: {type: duckdb}\n')
    assert built(tmp_path).meta['dialect'] == 'duckdb'
    stamp = profile.stat()
    with profile.open('r+') as file:
        file.write(profile.read_text().replace('duckdb', 'presto'))
    os.utime(profile, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    assert (profile.stat().st_size, profile.stat().st_ino, profile.stat().st_mtime_ns) == (
        stamp.st_size,
        stamp.st_ino,
        stamp.st_mtime_ns,
    )
    assert built(tmp_path).meta['dialect'] == 'presto'


def test_a_linked_profiles_dir_is_the_repositorys_where_it_leads_there(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``DBT_PROFILES_DIR`` naming a folder outside the repository that links to one of the
    repository's folders reads the repository's file as its own: a link in it to elsewhere on the
    machine is not followed."""
    root = tmp_path / 'repo'
    transit(root / 'shop', QUOTED, name='shop')
    outside = tmp_path / 'outside' / 'profiles.yml'
    outside.parent.mkdir()
    outside.write_text('shop:\n  target: dev\n  outputs:\n    dev: {type: bigquery}\n')
    (root / 'ci').mkdir()
    (root / 'ci' / 'profiles.yml').symlink_to(outside)
    (tmp_path / 'linked').symlink_to(root / 'ci', target_is_directory=True)
    monkeypatch.setenv('DBT_PROFILES_DIR', str(tmp_path / 'linked'))
    project = dbt.read_project(root / 'shop', repository=root)
    assert project is not None
    assert tmp_path / 'linked' / 'profiles.yml' not in dbt.profile_paths(project)
    assert built(root).meta['dialect_source'] == 'default'
    # A regular file there is the repository's, read as data.
    (root / 'ci' / 'profiles.yml').unlink()
    (root / 'ci' / 'profiles.yml').write_text(outside.read_text())
    assert built(root).meta['dialect'] == 'bigquery'


def test_a_repository_from_github_is_read_without_the_users_dbt_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``konstruct build OWNER/REPO`` reads the repository's own profile alone: the user's
    ``DBT_PROFILES_DIR``, ``DBT_TARGET`` and ``~/.dbt/profiles.yml`` choose neither the dialect
    nor ``target.name``."""
    root = tmp_path / 'repo'
    transit(root, "select '{{ target.name }}' as target_name, id from {{ source('raw', 'feeds') }}\n")
    users = tmp_path / 'users'
    users.mkdir()
    (users / 'profiles.yml').write_text('transit:\n  target: mine\n  outputs:\n    mine: {type: bigquery}\n')
    (tmp_path / 'home' / '.dbt').mkdir(parents=True)
    (tmp_path / 'home' / '.dbt' / 'profiles.yml').write_text(
        'transit:\n  target: mine\n  outputs:\n    mine: {type: bigquery}\n'
    )
    monkeypatch.setenv('DBT_PROFILES_DIR', str(users))
    monkeypatch.setenv('DBT_TARGET', 'mine')

    def remote() -> Graph:
        config = load_config(root, trusted=False)
        config.override(run_dbt=False, warehouses=False, plugins=False)
        config.repository = {'url': 'https://github.com/o/r/tree/0', 'name': 'o/r', 'ref': None}
        return build(config).graph

    def target_of(graph: Graph) -> object:
        column = next(c for c in graph.columns_of('model.transit.checks') if c.name == 'target_name')
        return column.attrs.get('expression')

    graph = built(root)  # the user's own build reads the user's settings
    assert (graph.meta['dialect'], target_of(graph)) == ('bigquery', "'mine'")
    graph = remote()
    assert (meta(graph), target_of(graph)) == ((None, 'default', []), "'prod'")
    (root / 'profiles.yml').write_text('transit:\n  target: ci\n  outputs:\n    ci: {type: snowflake}\n')
    graph = remote()
    assert meta(graph) == ('snowflake', 'profile', ['transit'])


# Every cross-database macro dbt gives a model, written for each adapter whose dialect Konstruct
# reads, must parse in that dialect with the lineage of each column it reads: a model that does not
# parse loses all its lineage, and a form the dialect reads otherwise (a date read as a unit word)
# loses a column's.
BUILTINS = [
    ("{{ dbt.date_trunc('month', 'created_at') }}", {'created_at'}),
    ("{{ dbt.dateadd('day', 3, 'created_at') }}", {'created_at'}),
    ("{{ dbt.dateadd('month', var('n', 3), 'created_at') }}", {'created_at'}),
    ("{{ dbt.datediff('created_at', 'updated_at', 'day') }}", {'created_at', 'updated_at'}),
    ("{{ dbt.datediff('created_at', 'updated_at', 'month') }}", {'created_at', 'updated_at'}),
    ("{{ dbt.datediff('created_at', 'updated_at', 'week') }}", {'created_at', 'updated_at'}),
    ("{{ dbt.datediff('created_at', 'updated_at', 'hour') }}", {'created_at', 'updated_at'}),
    ("{{ dbt.last_day('created_at', 'month') }}", {'created_at'}),
    ("{{ dbt.cast('amount', dbt.type_string()) }}", {'amount'}),
    ("{{ dbt.safe_cast('amount', dbt.type_float()) }}", {'amount'}),
    ("{{ dbt.concat(['id', 'amount']) }}", {'id', 'amount'}),
    ("{{ dbt.hash('id') }}", {'id'}),
    ("{{ dbt.split_part('id', \"','\", 1) }}", {'id'}),
    ("{{ dbt.replace('id', \"'x'\", \"'y'\") }}", {'id'}),
    ("{{ dbt.length('id') }}", {'id'}),
    ("{{ dbt.right('id', 2) }}", {'id'}),
    ("{{ dbt.position(\"'x'\", 'id') }}", {'id'}),
    ("{{ dbt.any_value('id') }}", {'id'}),
    ("{{ dbt.bool_or('amount') }}", {'amount'}),
    ("{{ dbt.listagg('id', \"','\") }}", {'id'}),
    ('cast(amount as {{ dbt.type_int() }})', {'amount'}),
    ('cast(amount as {{ dbt.type_bigint() }})', {'amount'}),
    ('cast(amount as {{ dbt.type_numeric() }})', {'amount'}),
    ('cast(amount as {{ dbt.type_boolean() }})', {'amount'}),
    ('cast(amount as {{ dbt.type_timestamp() }})', {'amount'}),
    ("cast(amount as {{ api.Column.translate_type('float') }})", {'amount'}),
    ("cast(amount as {{ api.Column.translate_type('string') }})", {'amount'}),
    ("cast(amount as {{ api.Column.translate_type('text') }})", {'amount'}),
    ('cast(amount as {{ api.Column.string_type(255) }})', {'amount'}),
]


def upstreams(graph: Graph, model: str) -> dict[str, set[str]]:
    """The names of the columns each of the model's columns is derived from."""
    return {
        column.name: {edge.target.rsplit('#', 1)[1] for edge in graph.out_edges(column.id, 'derived_from')}
        for column in graph.columns_of(model)
    }


# Every adapter whose dialect Konstruct reads, and a project whose profile names none, read in
# sqlglot's default dialect. An adapter Konstruct writes no forms of its own for is given a
# ``datediff`` that reads both dates whatever the dialect, as no portable form does: DuckDB's
# ``date_diff('<part>', a, b)`` reads the second date as a unit word in MySQL, Oracle, SQLite and
# sqlglot's default dialect.
ADAPTERS = [*sorted(set(DIALECTS) - {'postgresql'}), '']


def _macro_lineage(root: Path, kind: str, builtins: list[tuple[str, set[str]]]) -> None:
    """The lineage of each of ``builtins`` in a model rendered for the adapter ``kind``, or, for
    none, with no profile, read in sqlglot's default dialect."""
    columns = ',\n'.join(f'    {expression} as c{at}' for at, (expression, _) in enumerate(builtins))
    cross_database(root, f"select\n{columns}\nfrom {{{{ source('raw', 'orders') }}}}\n")
    if kind:
        typed(root, kind)
    found = upstreams(built(root), 'model.transit.checks')
    assert found == {f'c{at}': read for at, (_, read) in enumerate(builtins)}


@pytest.mark.parametrize('kind', ADAPTERS)
def test_every_cross_database_macro_parses_for_each_adapter(tmp_path: Path, kind: str) -> None:
    _macro_lineage(tmp_path, kind, BUILTINS)


# dbt gives its own macros by their plain names too, through its global macro namespace: a model that
# calls ``safe_cast('amount', type_int())`` reads as one that calls ``dbt.safe_cast``, with no column
# named for the type.
BARE = [(expression.replace('dbt.', ''), read) for expression, read in BUILTINS if 'dbt.' in expression]


@pytest.mark.parametrize('kind', ADAPTERS)
def test_every_cross_database_macro_reads_the_same_without_the_dbt_prefix(tmp_path: Path, kind: str) -> None:
    _macro_lineage(tmp_path, kind, BARE)


# A datediff part Konstruct cannot know (a var dbt renders from the environment) or one the adapter
# refuses is written as a stand-in that reads both dates: the column's lineage is kept, unsure of its
# formula, and the model's other columns keep theirs.
UNKNOWN_PARTS = """select
    id,
    {{ dbt.concat(['id', 'amount']) }} as label,
    created_at,
    {{ dbt.datediff('created_at', 'updated_at', var('grain')) }} as d_var,
    {{ dbt.datediff('created_at', 'updated_at', 'fortnight') }} as d_bad
from {{ source('raw', 'orders') }}
"""


@pytest.mark.parametrize('kind', sorted(set(DIALECTS) - {'postgresql'}))
def test_a_datediff_part_unknown_or_refused_keeps_the_models_lineage(tmp_path: Path, kind: str) -> None:
    cross_database(tmp_path, UNKNOWN_PARTS)
    with (tmp_path / 'dbt_project.yml').open('a') as project:
        project.write("vars:\n  grain: \"{{ env_var('GRAIN', 'day') }}\"\n")
    typed(tmp_path, kind)
    assert upstreams(built(tmp_path), 'model.transit.checks') == {
        'id': {'id'},
        'label': {'id', 'amount'},
        'created_at': {'created_at'},
        'd_var': {'created_at', 'updated_at'},
        'd_bad': {'created_at', 'updated_at'},
    }


# dbt's own macros dispatch through ``adapter.dispatch(name, 'dbt')``, which searches the project (or
# the packages ``dispatch`` lists for the ``dbt`` namespace) before dbt: the project's
# ``postgres__datediff`` writes the model's datediff, by its plain name, with the prefix and through
# ``adapter.dispatch`` alike, so the column reads only what the override reads.
OVERRIDDEN = """select
    {{ datediff('created_at', 'updated_at', 'day') }} as bare,
    {{ dbt.datediff('created_at', 'updated_at', 'day') }} as prefixed,
    {{ adapter.dispatch('datediff', 'dbt')('created_at', 'updated_at', 'day') }} as dispatched,
    cast(amount as {{ type_string() }}) as label
from {{ source('raw', 'orders') }}
"""


def test_a_projects_override_of_dbts_macro_writes_the_model(tmp_path: Path) -> None:
    cross_database(tmp_path, OVERRIDDEN)
    (tmp_path / 'macros' / 'overrides.sql').write_text(
        '{% macro postgres__datediff(first_date, second_date, datepart) %}'
        'my_pg_dd({{ second_date }}){% endmacro %}\n'
        '{% macro default__type_string() %}varchar(7){% endmacro %}\n'
    )
    typed(tmp_path, 'postgres')
    graph = built(tmp_path)
    assert upstreams(graph, 'model.transit.checks') == {
        'bare': {'updated_at'},
        'prefixed': {'updated_at'},
        'dispatched': {'updated_at'},
        'label': {'amount'},
    }
    expressions = {c.name: c.attrs.get('expression') for c in graph.columns_of('model.transit.checks')}
    assert 'MY_PG_DD' in str(expressions['bare']).upper()
    assert 'VARCHAR(7)' in str(expressions['label']).upper()


def _repository(root: Path, kind: str, model: str) -> Path:
    """A git repository of two commits of the cross-database project, whose profile is ``kind``."""
    from tests.test_history import commit, git

    cross_database(root, model)
    typed(root, kind)
    git(root, 'init', '-q', '-b', 'main')
    commit(root, 'Add the project', 'Ada', '2026-01-05T10:00:00+00:00')
    (root / 'models' / 'checks.sql').write_text(model + '-- changed\n')
    commit(root, 'Touch the model', 'Ada', '2026-01-06T10:00:00+00:00')
    return root


def _compared(
    root: Path, monkeypatch: pytest.MonkeyPatch, user_settings: bool = True
) -> tuple[list[str], list[tuple[bool, str]]]:
    """The adapter each commit's manifest names, which its models are rendered for, and each
    ``target.name`` read, in a comparison of the repository's two commits."""
    from konstruct.analysis.timeline import compare
    from konstruct.inputs import dbt_commit

    rendered: list[str] = []
    targets: list[tuple[bool, str]] = []
    real = dbt_commit.manifest_at
    real_target = dbt.target_name

    def manifest_at(*args: Any, **kwargs: Any) -> Any:
        made = real(*args, **kwargs)
        rendered.append(str(made.manifest['metadata'].get('adapter_type')))
        return made

    def target_name(project: dbt.DbtProject, configured: str | None = None) -> str:
        found = real_target(project, configured)
        targets.append((project.user_settings, found))
        return found

    graph = built(root)
    monkeypatch.setattr(dbt_commit, 'manifest_at', manifest_at)
    monkeypatch.setattr(dbt, 'target_name', target_name)
    compare(root, 'HEAD~1', 'HEAD', graph=graph, cache=False, user_settings=user_settings)
    return rendered, targets


def test_a_comparison_renders_each_commit_for_the_profiles_adapter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a manifest, the commits are rendered for the adapter the profile names, as the build
    renders the head, so the SQL is the form the world's dialect reads."""
    model = (
        "select {{ dbt.dateadd('day', var('n', 3), 'created_at') }} as m from {{ source('raw', 'orders') }}\n"
    )
    adapters, _ = _compared(_repository(tmp_path, 'redshift', model), monkeypatch)
    assert adapters == ['redshift', 'redshift']


def test_a_comparison_of_a_fetched_project_reads_no_user_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``DBT_TARGET`` chooses no target of the commits compared where the user's settings are not read."""
    model = "select id from {{ source('raw', 'orders') }}\n"
    root = _repository(tmp_path / 'repo', 'snowflake', model)
    monkeypatch.setenv('DBT_TARGET', 'mine')
    _, targets = _compared(root, monkeypatch, user_settings=False)
    assert targets
    assert not [flag for flag, _ in targets if flag]
    assert 'mine' not in {name for _, name in targets}


# What an audit hook saw opened or listed under the folders in ``_WATCHED``: Python has no way to
# remove a hook, so the one hook added watches only while a test names folders.
_WATCHED: list[str] = []
_SEEN: list[str] = []
_HOOKED: list[bool] = []


def _audit(event: str, args: tuple[Any, ...]) -> None:
    if _WATCHED and args and isinstance(args[0], (str, bytes, os.PathLike)):
        named = os.fsdecode(args[0])
        if any(named.startswith(folder) for folder in _WATCHED):
            _SEEN.append(f'{event} {named}')


class _Environment(dict[str, str]):
    """The process's environment, recording the names of the variables read from it."""

    def __init__(self, values: Mapping[str, str], read: list[str]) -> None:
        super().__init__(values)
        self.read = read

    def __getitem__(self, name: str) -> str:
        self.read.append(name)
        return super().__getitem__(name)

    def get(self, name: str, default: Any = None) -> Any:
        self.read.append(name)
        return super().get(name, default)

    def __contains__(self, name: object) -> bool:
        self.read.append(str(name))
        return super().__contains__(name)


def test_a_comparison_without_the_users_settings_reads_none_of_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Where the user's dbt settings are not read (``konstruct review`` of a fetched pull request),
    the key a commit's world is kept by reads none of them either: no profiles.yml in a hostile
    ``~/.dbt`` or ``DBT_PROFILES_DIR`` is opened, and ``DBT_TARGET`` is not read."""
    from konstruct.analysis.timeline import compare

    root = _repository(tmp_path / 'repo', 'snowflake', "select id from {{ source('raw', 'orders') }}\n")
    hostile = tmp_path / 'hostile'
    for folder in (hostile / 'home' / '.dbt', hostile / 'profiles'):
        folder.mkdir(parents=True)
        (folder / 'profiles.yml').write_text(
            'transit:\n  target: mine\n  outputs:\n    mine: {type: bigquery}\n'
        )
    monkeypatch.setenv('HOME', str(hostile / 'home'))
    monkeypatch.setenv('DBT_PROFILES_DIR', str(hostile / 'profiles'))
    monkeypatch.setenv('DBT_TARGET', 'mine')
    graph = built(root)
    read: list[str] = []
    monkeypatch.setattr(os, 'environ', _Environment(os.environ, read))
    if not _HOOKED:
        sys.addaudithook(_audit)
        _HOOKED.append(True)
    _SEEN.clear()
    _WATCHED.append(str(hostile))
    try:
        compare(root, 'HEAD~1', 'HEAD', graph=graph, cache=False, user_settings=False)
    finally:
        _WATCHED.clear()
    assert _SEEN == []
    assert not {'DBT_TARGET', 'DBT_PROFILES_DIR'} & set(read)


def test_a_kept_base_graph_is_named_for_the_target_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The graph of a base commit is kept by what it was built from, and ``DBT_TARGET`` chooses the
    target its models are read for."""
    from konstruct.analysis import sensitivity

    root = _repository(tmp_path, 'snowflake', "select id from {{ source('raw', 'orders') }}\n")
    plain = sensitivity._located(root, 'HEAD')
    assert plain is not None
    monkeypatch.setenv('DBT_TARGET', 'mine')
    named = sensitivity._located(root, 'HEAD')
    assert named is not None
    assert plain[3] is not None
    assert named[3] != plain[3]


# The adapter a repository's own files name, when no option, configuration, manifest, warehouse
# or profile names a dialect, and the adapter a model is rendered for when only a dialect is given.


def test_what_the_repository_says() -> None:
    assert describe('clickhouse', 'repository', ['requirements.txt']) == 'clickhouse (from requirements.txt)'
    assert (
        describe('bigquery', 'repository', ['a.txt', 'b.yml', 'c.toml', 'd.cfg'])
        == 'bigquery (from a.txt, b.yml, c.toml and 1 more)'
    )
    assert (
        describe(None, 'default', ['bigquery', 'duckdb'])
        == 'sqlglot default (the repository names bigquery and duckdb; pass --dialect)'
    )


def unprofiled(root: Path) -> Path:
    """A repository whose dbt project, in ``root``, has no profile and one model in which a
    double-quoted name is a string only in BigQuery."""
    transit(root, QUOTED)
    return root


@pytest.mark.parametrize(
    ('path', 'text'),
    [
        ('requirements.txt', 'dbt-core==1.9.0\ndbt-bigquery>=1.9,<2\n'),
        ('requirements-dev.txt', 'sqlfluff\ndbt-bigquery[ci]==1.9.0  # the warehouse\n'),
        ('pyproject.toml', '[project]\nname = "x"\ndependencies = ["dbt-core", "dbt-bigquery>=1.8"]\n'),
        ('setup.cfg', '[options]\ninstall_requires =\n    dbt-bigquery~=1.8\n'),
        ('Pipfile', '[packages]\ndbt-core = "*"\ndbt-bigquery = "==1.9.0"\n'),
        ('environment.yml', 'dependencies:\n  - pip\n  - pip:\n      - dbt-bigquery==1.9.0\n'),
        (
            'sample_profiles.yml',
            'transit:\n  target: ci\n  outputs:\n    ci: {type: bigquery, method: oauth}\n',
        ),
        ('ci/profiles.yml', 'other:\n  outputs:\n    ci: {type: bigquery}\n'),
        ('profiles/sample_profiles.yaml', 'transit:\n  outputs:\n    ci: {type: BigQuery}\n'),
        (
            '.github/workflows/ci.yml',
            'jobs:\n  t:\n    steps:\n      - run: pip install "dbt-bigquery==1.9"\n',
        ),
        (
            '.github/workflows/ci.yaml',
            'jobs:\n  t:\n    steps:\n      - run: |\n          python -m pip install --upgrade \\\n'
            '            dbt-core "dbt-bigquery>=1.8"  # the warehouse\n',
        ),
        (
            '.github/workflows/uv.yml',
            'jobs:\n  t:\n    steps:\n      - run: uv pip install dbt-bigquery && dbt build\n',
        ),
        (
            'pyproject.toml',
            '[project]\nname = "x"\n[project.optional-dependencies]\nwarehouse = ["dbt-bigquery"]\n',
        ),
        (
            'pyproject.toml',
            '[dependency-groups]\ndev = ["ruff", {include-group = "x"}, "dbt_BigQuery>=1.8"]\n',
        ),
        ('pyproject.toml', '[tool.poetry.dependencies]\npython = "^3.12"\ndbt-bigquery = "^1.9"\n'),
        ('pyproject.toml', '[tool.poetry.group.dbt.dependencies]\ndbt-bigquery = {version = "^1.9"}\n'),
        ('setup.cfg', '[options.extras_require]\nwarehouse =\n    dbt-bigquery; python_version>"3.9"\n'),
        ('Pipfile', '[dev-packages]\ndbt-bigquery = "*"\n'),
        ('environment.yml', 'dependencies:\n  - conda-forge::dbt-bigquery=1.9\n'),
    ],
)
def test_the_repositorys_files_name_its_adapter(tmp_path: Path, path: str, text: str) -> None:
    root = unprofiled(tmp_path / 'repo')
    (root / path).parent.mkdir(parents=True, exist_ok=True)
    (root / path).write_text(text)
    graph = built(root)
    assert meta(graph) == ('bigquery', 'repository', [path])
    assert read_as_string(graph, node(graph, 'model', 'checks'))
    # The option, and the configuration, come first.
    assert meta(built(root, dialect='duckdb'))[:2] == ('duckdb', 'option')


@pytest.mark.parametrize(
    'text',
    [
        'dbt-core==1.9\ndbt-utils\ndbt-prql\ndbt-osmosis\n',
        'git+https://github.com/dbt-labs/dbt-bigquery.git\n',
        'my-dbt-bigquery-tools\n',
        'dbt-glue==1.0\n',
    ],
)
def test_what_is_not_an_adapter_names_none(tmp_path: Path, text: str) -> None:
    """dbt's own packages and its plugins, a package within a URL or another name, and an adapter
    whose dialect Konstruct does not read name no adapter."""
    root = unprofiled(tmp_path / 'repo')
    (root / 'requirements.txt').write_text(text)
    assert meta(built(root)) == (None, 'default', [])


def test_a_dispatch_to_a_shim_names_no_adapter(tmp_path: Path) -> None:
    """A project's ``dispatch`` configuration is not read for its adapter: a package that runs on
    many adapters dispatches to ``spark_utils`` for Spark, which it is not therefore built on."""
    root = unprofiled(tmp_path / 'repo')
    (root / 'dbt_project.yml').write_text(
        'name: transit\nprofile: transit\ndispatch:\n'
        '  - macro_namespace: dbt_utils\n    search_order: [spark_utils, dbt_utils]\n'
    )
    assert meta(built(root)) == (None, 'default', [])


def test_several_adapters_name_none_and_a_profile_does_not_choose(tmp_path: Path) -> None:
    """Requirements that name adapters of several dialects name none: a profiles file, usually a CI
    test's, does not choose among them."""
    root = unprofiled(tmp_path / 'repo')
    (root / 'requirements.txt').write_text('dbt-bigquery\ndbt-duckdb\n')
    graph = built(root)
    assert meta(graph) == (None, 'default', ['bigquery', 'duckdb'])
    assert not read_as_string(graph, node(graph, 'model', 'checks'))
    (root / 'ci').mkdir()
    (root / 'ci' / 'profiles.yml').write_text('transit:\n  outputs:\n    ci: {type: bigquery}\n')
    assert meta(built(root)) == (None, 'default', ['bigquery', 'duckdb'])


def test_the_build_says_where_the_dialect_came_from(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = unprofiled(tmp_path / 'repo')
    (root / 'requirements.txt').write_text('dbt-clickhouse==1.8\n')
    assert main(['--no-color', '-C', str(root), 'build']) == 0
    assert 'clickhouse (from requirements.txt)' in capsys.readouterr().out
    (root / 'requirements.txt').write_text('dbt-bigquery\ndbt-duckdb\n')
    assert main(['--no-color', '-C', str(root), 'build']) == 0
    assert (
        'sqlglot default (the repository names bigquery and duckdb; pass --dialect)'
        in capsys.readouterr().out
    )


def test_a_profile_comes_before_the_repositorys_files(tmp_path: Path) -> None:
    root = unprofiled(tmp_path / 'repo')
    (root / 'requirements.txt').write_text('dbt-bigquery\n')
    typed(root, 'snowflake')
    assert meta(built(root)) == ('snowflake', 'profile', ['transit'])
    # A profile whose type is a template names none, and its project is not given another's.
    (root / 'profiles.yml').write_text(
        'transit:\n  target: dev\n  outputs:\n    dev: {type: "{{ env_var(\'DBT_TYPE\') }}"}\n'
    )
    assert meta(built(root)) == (None, 'default', [])


def test_the_files_above_the_project_are_read_up_to_its_repositorys_top(tmp_path: Path) -> None:
    """A project in a folder of a git repository (as ``konstruct build OWNER/REPO`` checks one out)
    reads the files directly in each folder above it, up to the repository's top, where its
    requirements and workflows are; above a folder that is no repository's, nothing."""
    repo = tmp_path / 'repo'
    root = unprofiled(repo / 'transform')
    (repo / 'requirements.txt').write_text('dbt-snowflake\n')
    (repo / 'elsewhere').mkdir()
    (repo / 'elsewhere' / 'requirements.txt').write_text('dbt-bigquery\n')
    assert meta(built(root)) == (None, 'default', [])
    (repo / '.git').mkdir()
    assert meta(built(root)) == ('snowflake', 'repository', ['requirements.txt'])
    (repo / '.github' / 'workflows').mkdir(parents=True)
    (repo / '.github' / 'workflows' / 'dbt.yaml').write_text('steps:\n  - run: pip install dbt-snowflake\n')
    assert meta(built(root)) == (
        'snowflake',
        'repository',
        ['requirements.txt', '.github/workflows/dbt.yaml'],
    )


def test_a_linked_or_installed_file_is_not_read(tmp_path: Path) -> None:
    root = unprofiled(tmp_path / 'repo')
    outside = tmp_path / 'outside.txt'
    outside.write_text('dbt-bigquery\n')
    (root / 'requirements.txt').symlink_to(outside)
    (root / 'dbt_packages' / 'utils').mkdir(parents=True)
    (root / 'dbt_packages' / 'utils' / 'requirements.txt').write_text('dbt-bigquery\n')
    assert meta(built(root)) == (None, 'default', [])


REVENUE = """select
    id,
    {% if target.type == 'bigquery' %}cast(date_trunc(created_at, month) as date)
    {% elif target.type == 'duckdb' %}date_trunc('month', created_at){% endif %} as revenue_month,
    {{ dbt.datediff('created_at', 'updated_at', 'minute') }} as minutes,
    cast(amount as {{ type_amount() }}) as amount_value
from {{ source('raw', 'orders') }}
"""


def expressions(graph: Graph, model: str) -> dict[str, str]:
    return {c.name: str(c.attrs.get('expression')) for c in graph.columns_of(model)}


@pytest.mark.parametrize('how', ['option', 'configuration', 'repository'])
def test_models_are_rendered_for_the_dialect_given_or_inferred(tmp_path: Path, how: str) -> None:
    """Without a profile, ``target.type`` and ``adapter.dispatch`` (dbt's cross-database macros and
    the project's own) are rendered for the adapter of the dialect given, or of the one the
    repository names, as they are for a profile's."""
    cross_database(tmp_path, REVENUE)
    (tmp_path / 'macros' / 'types.sql').write_text(
        DISPATCHED.replace(
            '{% macro default__type_amount() %}float64', '{% macro default__type_amount() %}x y z'
        )
        + '{% macro bigquery__type_amount() %}float64{% endmacro %}\n'
    )
    graph = built(tmp_path)
    assert any('checks' in w for w in graph.warnings)  # no branch is taken, nor a type written
    if how == 'option':
        graph = built(tmp_path, dialect='bigquery')
    elif how == 'configuration':
        (tmp_path / 'konstruct.toml').write_text('dialect = "bigquery"\n')
        graph = built(tmp_path)
    else:
        (tmp_path / 'requirements.txt').write_text('dbt-bigquery\n')
        graph = built(tmp_path)
    assert graph.meta['dialect'] == 'bigquery'
    assert not [w for w in graph.warnings if 'checks' in w]
    assert traced(graph, 'model.transit.checks') == (4, 4)
    found = expressions(graph, 'model.transit.checks')
    assert 'KONSTRUCT_MACRO' not in found['minutes'].upper()
    assert 'DATE_TRUNC' in found['revenue_month'].upper()
    assert 'FLOAT64' in found['amount_value'].upper()


def test_a_profiles_adapter_is_rendered_for_whatever_dialect_is_given(tmp_path: Path) -> None:
    cross_database(
        tmp_path,
        "select {% if target.type == 'duckdb' %}id{% endif %} as n from {{ source('raw', 'orders') }}\n",
    )
    typed(tmp_path, 'duckdb')
    graph = built(tmp_path, dialect='bigquery')
    assert traced(graph, 'model.transit.checks') == (1, 1)


@pytest.mark.parametrize(
    ('dialect', 'adapter'),
    [
        ('tsql', 'sqlserver'),
        ('spark2', 'spark'),
        ('databricks', 'databricks'),
        ('postgres', 'postgres'),
        (None, None),
    ],
)
def test_the_adapter_of_each_dialect(dialect: str | None, adapter: str | None) -> None:
    from konstruct.inputs.dialect import adapter_of

    assert adapter_of(dialect) == adapter


MONTHLY = """select
    id,
    {% if target.type == 'bigquery' %}cast(date_trunc(created_at, month) as date)
    {% elif target.type == 'duckdb' %}date_trunc('month', created_at){% endif %} as revenue_month,
    amount as revenue
from {{ source('raw', 'orders') }}
"""


def _review_repository(root: Path) -> Path:
    """A git repository whose model renders only for BigQuery or DuckDB, changed on a branch."""
    from tests.test_history import commit, git

    cross_database(root, MONTHLY)
    (root / '.gitignore').write_text('konstruct-out/\n')
    git(root, 'init', '-q', '-b', 'main')
    commit(root, 'Add the project', 'Ada', '2026-01-05T10:00:00+00:00')
    git(root, 'checkout', '-q', '-b', 'change')
    (root / 'models' / 'checks.sql').write_text(
        MONTHLY.replace('amount as revenue', 'amount * 100 as revenue')
    )
    commit(root, 'Count in cents', 'Sam', '2026-01-06T10:00:00+00:00')
    return root


@pytest.mark.parametrize('command', ['review', 'diff'])
def test_review_and_diff_read_both_sides_in_the_dialect_given(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], command: str
) -> None:
    """``--dialect`` builds the graph in it, so both sides of the change are rendered for its
    adapter and read in it, as ``build --dialect`` reads the project."""
    root = _review_repository(tmp_path / 'repo')
    given = ['--no-color', '-q', '-C', str(root), command, '--base', 'main']
    assert main(given) == 0
    assert 'could not parse the SQL at line 3' in capsys.readouterr().out
    assert main([*given, '--dialect', 'bigquery']) == 0
    printed = capsys.readouterr().out
    assert 'could not' not in printed
    assert ('checks.revenue' if command == 'review' else 'transit.raw.orders.amount * 100') in printed
    assert meta(Graph.read(root / 'konstruct-out' / 'graph.json'))[:2] == ('bigquery', 'option')


# What the repository's files are: its own, never a folder a link leads to, a hidden folder, an
# installed package or another project's profile.


def test_a_linked_folder_above_a_file_is_not_followed(tmp_path: Path) -> None:
    """A ``.github`` or ``.github/workflows`` that links elsewhere on the machine (to the reader's
    ``~/.dbt``, in a pull request reviewed by URL) is not read, though each file in it is a regular
    file: what a link leads to is not the repository's."""
    repo = tmp_path / 'repo'
    root = unprofiled(repo / 'transform')
    (repo / '.git').mkdir()
    outside = tmp_path / 'outside'
    (outside / 'workflows').mkdir(parents=True)
    (outside / 'workflows' / 'ci.yml').write_text(
        'jobs:\n  t:\n    steps:\n      - run: pip install dbt-bigquery\n'
    )
    (repo / '.github').mkdir()
    (repo / '.github' / 'workflows').symlink_to(outside / 'workflows', target_is_directory=True)
    (root / '.github').symlink_to(outside, target_is_directory=True)
    assert meta(built(root)) == (None, 'default', [])
    # Nor is a regular folder above a link to the project read as the repository's top.
    (repo / '.github' / 'workflows').unlink()
    (repo / 'requirements.txt').write_text('dbt-snowflake\n')
    elsewhere = tmp_path / 'elsewhere'
    (elsewhere / '.git').mkdir(parents=True)
    (elsewhere / 'requirements.txt').write_text('dbt-bigquery\n')
    (elsewhere / 'transform').symlink_to(root, target_is_directory=True)
    assert meta(built(elsewhere / 'transform')) == ('snowflake', 'repository', ['requirements.txt'])


def test_hidden_installed_and_virtual_environment_folders_are_not_read(tmp_path: Path) -> None:
    """The files are found as discovery finds a project's (no hidden folder), and not in a virtual
    environment (a folder holding ``pyvenv.cfg``), ``site-packages`` or ``node_modules``, where
    each installed adapter ships a ``sample_profiles.yml``."""
    root = unprofiled(tmp_path / 'repo')
    sample = 'default:\n  outputs:\n    dev: {type: postgres}\n'
    for folder in (
        '.github',
        '.tox/py312/lib/python3.12/site-packages/dbt/include/postgres',
        'env/lib/python3.12/dbt/include/postgres',
        'lib/python3.12/site-packages/dbt/include/postgres',
        'node_modules/dbt/include/postgres',
    ):
        (root / folder).mkdir(parents=True)
        (root / folder / 'sample_profiles.yml').write_text(sample)
    (root / 'env' / 'pyvenv.cfg').write_text('home = /usr/bin\n')
    (root / 'env' / 'requirements.txt').write_text('dbt-postgres\n')
    assert meta(built(root)) == (None, 'default', [])


def test_a_parent_projects_own_profile_is_not_read_for_a_nested_project(tmp_path: Path) -> None:
    """The ``profiles.yml`` beside a ``dbt_project.yml`` in a folder above names that project's
    adapter alone, as one beside a project under the root does."""
    repo = tmp_path / 'repo'
    root = unprofiled(repo / 'nested')
    (repo / '.git').mkdir()
    (repo / 'dbt_project.yml').write_text('name: outer\nprofile: outer\n')
    (repo / 'profiles.yml').write_text('outer:\n  target: dev\n  outputs:\n    dev: {type: snowflake}\n')
    assert meta(built(root)) == (None, 'default', [])
    # A profiles file in a folder above that holds no project still counts.
    (repo / 'dbt_project.yml').unlink()
    assert meta(built(root)) == ('snowflake', 'repository', ['profiles.yml'])


# What the repository's files say is read as its tools read them, not as text: a comment, a
# description or a script names no adapter.


@pytest.mark.parametrize(
    ('path', 'text'),
    [
        ('requirements.txt', '# we used dbt-snowflake before\ndbt-core\n'),
        ('requirements.txt', 'dbt-core  # not dbt-snowflake, which we left\n'),
        ('docs/requirements.txt', 'sphinx\n# example: pip install dbt-snowflake\ndbt-snowflake\n'),
        (
            'pyproject.toml',
            '[project]\nname = "x"\ndescription = "works with dbt-snowflake"\ndependencies = ["dbt-core"]\n'
            '# dbt-snowflake\n[tool.ruff]\nsrc = ["dbt-snowflake"]\n',
        ),
        ('pyproject.toml', '[tool.other]\ndependencies = ["dbt-snowflake"]\n'),
        (
            'setup.cfg',
            '[metadata]\ndescription = dbt-snowflake helpers\n[options]\ninstall_requires =\n'
            '    dbt-core\n    # dbt-snowflake\n',
        ),
        (
            'Pipfile',
            '[packages]\ndbt-core = "*"\n# dbt-snowflake = "*"\n[scripts]\nup = "pip install dbt-snowflake"\n',
        ),
        ('environment.yml', 'name: dbt-snowflake\ndependencies:\n  - pip\n  # - dbt-snowflake\n'),
        (
            '.github/workflows/ci.yml',
            'name: dbt-snowflake checks\njobs:\n  t:\n    container: acme/ci-dbt-snowflake:6\n    steps:\n'
            '      - run: |\n          # pip install dbt-snowflake\n          echo dbt-snowflake\n'
            '          dbt-snowflake-runner --install\n',
        ),
    ],
)
def test_a_comment_or_a_description_names_no_adapter(tmp_path: Path, path: str, text: str) -> None:
    """Only a requirement names an adapter: a dependency entry of a Python project's files, a
    package a workflow's step installs. A ``docs`` folder's requirements are those its
    documentation is built with."""
    root = unprofiled(tmp_path / 'repo')
    (root / path).parent.mkdir(parents=True, exist_ok=True)
    (root / path).write_text(text)
    assert meta(built(root)) == (None, 'default', [])


def test_the_main_requirements_outrank_the_development_ones_and_the_profiles(tmp_path: Path) -> None:
    """The requirements the project is installed with name its adapter, over those it is developed
    and tested with (``requirements-dev.txt``, a workflow's install) and over a profiles file, such
    as the DuckDB target a CI test runs on; the development requirements choose only where the main
    ones name none and they name one dialect, and the profiles files only where no requirement
    names an adapter."""
    root = unprofiled(tmp_path / 'repo')
    (root / 'ci').mkdir()
    (root / 'ci' / 'profiles.yml').write_text('transit:\n  outputs:\n    test: {type: duckdb}\n')
    assert meta(built(root)) == ('duckdb', 'repository', ['ci/profiles.yml'])
    (root / 'requirements-dev.txt').write_text('dbt-duckdb\n')
    assert meta(built(root)) == ('duckdb', 'repository', ['requirements-dev.txt', 'ci/profiles.yml'])
    (root / 'requirements.txt').write_text('dbt-snowflake==1.8\n')
    graph = built(root)
    assert meta(graph) == ('snowflake', 'repository', ['requirements.txt'])
    assert describe(*meta(graph)) == 'snowflake (from requirements.txt)'
    # Development requirements of several dialects name none, and a profile does not choose.
    (root / 'requirements.txt').unlink()
    (root / 'requirements-test.txt').write_text('dbt-postgres\n')
    assert meta(built(root)) == (None, 'default', ['duckdb', 'postgres'])
    # Nor do main requirements of several dialects, whatever the others name.
    (root / 'requirements.txt').write_text('dbt-snowflake\ndbt-bigquery\n')
    assert meta(built(root)) == (None, 'default', ['bigquery', 'snowflake'])
    # Without requirements, profiles files of several dialects name none.
    for name in ('requirements.txt', 'requirements-dev.txt', 'requirements-test.txt'):
        (root / name).unlink()
    (root / 'sample_profiles.yml').write_text('transit:\n  outputs:\n    dev: {type: postgres}\n')
    assert meta(built(root)) == (None, 'default', ['duckdb', 'postgres'])


@pytest.mark.parametrize(
    ('path', 'text'),
    [
        ('requirements.txt', 'dbt-snowflake\n'),
        ('requirements.in', 'dbt-snowflake\n'),
        (
            'pyproject.toml',
            '[project]\nname = "x"\ndependencies = ["dbt-snowflake"]\n'
            '[project.optional-dependencies]\ntest = ["dbt-duckdb"]\n[dependency-groups]\ndev = ["dbt-postgres"]\n'
            '[tool.uv]\ndev-dependencies = ["dbt-trino"]\n',
        ),
        (
            'pyproject.toml',
            '[tool.poetry.dependencies]\ndbt-snowflake = "^1.8"\n[tool.poetry.dev-dependencies]\n'
            'dbt-duckdb = "*"\n[tool.poetry.group.test.dependencies]\ndbt-postgres = "*"\n',
        ),
        (
            'setup.cfg',
            '[options]\ninstall_requires =\n    dbt-snowflake\n[options.extras_require]\ntest =\n    dbt-duckdb\n',
        ),
        ('Pipfile', '[packages]\ndbt-snowflake = "*"\n[dev-packages]\ndbt-duckdb = "*"\n'),
        ('environment.yml', 'dependencies:\n  - pip:\n      - dbt-snowflake\n'),
    ],
)
def test_each_kind_of_main_requirement_outranks_the_development_ones(
    tmp_path: Path, path: str, text: str
) -> None:
    """A Python project's main dependencies name its adapter over its optional dependencies, its
    dependency groups, Poetry's and uv's development dependencies, ``extras_require``, a
    ``Pipfile``'s ``[dev-packages]``, the ``requirements-{dev,test,ci,local}`` files and the
    packages a workflow installs."""
    root = unprofiled(tmp_path / 'repo')
    (root / path).write_text(text)
    (root / 'requirements-ci.txt').write_text('dbt-duckdb\n')
    (root / 'requirements_local.txt').write_text('dbt-duckdb\n')
    (root / '.github' / 'workflows').mkdir(parents=True)
    (root / '.github' / 'workflows' / 'ci.yml').write_text('steps:\n  - run: pip install dbt-duckdb\n')
    assert meta(built(root)) == ('snowflake', 'repository', [path])


@pytest.mark.parametrize(
    ('text', 'dialect', 'adapter'),
    [
        # A lock file lists each adapter's dependencies too.
        ('dbt-databricks==1.9.0\ndbt-spark==1.9.0\n', 'databricks', 'databricks'),
        ('dbt-postgres==1.9.0\ndbt-redshift==1.9.0\n', 'redshift', 'redshift'),
        ('dbt-fabric==1.9\ndbt-sqlserver==1.9\ndbt-synapse==1.9\n', 'tsql', 'synapse'),
        # Adapters of one dialect are one dialect.
        ('dbt-fabric\ndbt-sqlserver\n', 'tsql', 'sqlserver'),
        ('dbt-postgres\ndbt-snowflake\n', None, None),
    ],
)
def test_adapters_are_told_apart_by_dialect(
    tmp_path: Path, text: str, dialect: str | None, adapter: str | None
) -> None:
    from konstruct.inputs.dialect import infer

    root = unprofiled(tmp_path / 'repo')
    (root / 'requirements.txt').write_text(text)
    found = infer(root)
    choice = found.choice()
    assert choice is not None
    assert (choice.dialect, found.adapter) == (dialect, adapter)
    assert choice.source == ('repository' if dialect else 'default')


def test_the_adapters_are_those_konstruct_reads_a_dialect_of() -> None:
    """Every adapter type Konstruct maps to a dialect, and every dialect sqlglot reads that a dbt
    adapter of that name has, but no dialect that is no dbt adapter (``dbt-prql`` is a plugin)."""
    from konstruct.inputs.dialect import adapter_of, adapters

    found = adapters()
    assert set(DIALECTS) - {'postgresql'} <= found
    assert {'materialize', 'starrocks', 'exasol'} <= found
    assert not {'prql', 'tableau', 'dune', 'dax', 'tsql', 'spark2', 'postgresql'} & found
    assert all(dialect_for(name) for name in found)
    assert all(adapter_of(dialect_for(name)) in found for name in found)


def test_the_files_named_as_evidence_are_shown_as_plain_text(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A file's name is the repository's text: in REPORT.md it starts no link, image, HTML or
    emphasis, and on the terminal no escape sequence colours it; graph.json and --json keep it."""
    root = unprofiled(tmp_path / 'repo')
    name = 'requirements-\x1b[31m[x](https:evil.example)<img src=x>*a*‮.txt'
    (root / name).write_text('dbt-bigquery\n')
    assert main(['--no-color', '-C', str(root), 'build']) == 0
    printed = capsys.readouterr().out
    line = next(line for line in printed.splitlines() if 'dialect' in line and 'bigquery' in line)
    assert '\x1b' not in line and '‮' not in line
    report = (root / 'konstruct-out' / 'REPORT.md').read_text()
    line = next(line for line in report.splitlines() if 'SQL dialect:' in line)
    assert '\x1b' not in line and '‮' not in line
    # Each character that would start a link, an image, HTML or emphasis is escaped.
    assert not re.search(r'(?<!\\)[\[\]<>*]', line)
    assert 'requirements\\-\\[31m\\[x\\]\\(https' in line
    graph = Graph.read(root / 'konstruct-out' / 'graph.json')
    assert graph.meta['dialect_evidence'] == [name]
    assert main(['--no-color', '-C', str(root), 'build', '--json']) == 0
    printed = capsys.readouterr().out
    assert '\x1b' not in printed and '‮' not in printed
    assert json.loads(printed)['dialect']['evidence'] == [name]


# What a reading of the project at another commit, or of the base the gate builds, takes from the
# head's build: the dialect it was given and the adapters the repository's files named.


def _monorepo(root: Path) -> Path:
    """A git repository whose requirements name BigQuery, and its development requirements
    Snowflake, with a project whose profile names Snowflake and one with no profile, in two
    commits."""
    from tests.test_history import commit, git

    transit(root / 'shop_a', QUOTED, name='shop_a')
    (root / 'shop_a' / 'profiles.yml').write_text(
        'shop_a:\n  target: dev\n  outputs:\n    dev: {type: snowflake}\n'
    )
    transit(root / 'shop_b', QUOTED, name='shop_b')
    (root / 'requirements.txt').write_text('dbt-bigquery\n')
    (root / 'requirements-dev.txt').write_text('dbt-snowflake\n')
    (root / 'ci').mkdir()
    (root / 'ci' / 'profiles.yml').write_text('shop_b:\n  outputs:\n    ci: {type: bigquery}\n')
    (root / '.gitignore').write_text('konstruct-out/\n')
    git(root, 'init', '-q', '-b', 'main')
    commit(root, 'Add the shops', 'Ada', '2026-01-05T10:00:00+00:00')
    (root / 'shop_b' / 'models' / 'checks.sql').write_text(QUOTED + '-- changed\n')
    commit(root, 'Touch shop_b', 'Ada', '2026-01-06T10:00:00+00:00')
    return root


def test_the_build_records_what_the_repositorys_files_name(tmp_path: Path) -> None:
    """``meta.dialect_inferred`` holds the adapters the repository's files name, where the build
    read them, whatever chose the build's own dialect: shop_b, with no profile, is read in the
    repository's dialect though the build's is shop_a's profile's."""
    from konstruct.inputs.dialect import Choice, inferred_of

    graph = built(_monorepo(tmp_path / 'repo'))
    assert meta(graph) == ('snowflake', 'profile', ['shop_a'])
    assert graph.nodes[node(graph, 'model', 'checks')].attrs.get('dialect') in ('bigquery', None)
    assert graph.meta['dialect_inferred'] == [
        {'adapter': 'snowflake', 'file': 'requirements-dev.txt', 'role': 'dev'},
        {'adapter': 'bigquery', 'file': 'requirements.txt', 'role': 'main'},
        {'adapter': 'bigquery', 'file': 'ci/profiles.yml', 'role': 'profiles'},
    ]
    found = inferred_of(graph.meta)
    assert found.adapter == 'bigquery'
    assert found.choice() == Choice('bigquery', 'repository', ('requirements.txt', 'ci/profiles.yml'))
    # A build that read none of them records none.
    assert built(tmp_path / 'repo', dialect='duckdb').meta['dialect_inferred'] == []


def test_a_comparison_renders_each_project_as_the_build_did(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In a repository whose first project has a profile, the project with none is rendered at
    each commit for the adapter the build took from the repository's files, as at the head."""
    adapters, _ = _compared(_monorepo(tmp_path / 'repo'), monkeypatch)
    assert sorted(adapters) == ['bigquery', 'bigquery', 'snowflake', 'snowflake']


def test_the_gates_base_is_read_as_the_head_was(tmp_path: Path) -> None:
    """The gate builds the base from its files alone, in a folder without the repository's top
    or its git directory: it reads them in the dialect the head was given and for the adapter the
    head's build took from the files above the project."""
    from konstruct.analysis.sensitivity import base_graph
    from tests.test_history import commit, git

    repo = tmp_path / 'repo'
    root = unprofiled(repo / 'transform')
    (repo / 'requirements.txt').write_text('dbt-bigquery\n')
    (repo / '.gitignore').write_text('konstruct-out/\n')
    git(repo, 'init', '-q', '-b', 'main')
    commit(repo, 'Add the project', 'Ada', '2026-01-05T10:00:00+00:00')
    head = built(root)
    assert meta(head) == ('bigquery', 'repository', ['requirements.txt'])
    base = base_graph(root, 'HEAD', head=head.meta)
    assert base is not None
    assert meta(base) == ('bigquery', 'repository', ['requirements.txt'])
    assert read_as_string(base, node(base, 'model', 'checks'))
    given = base_graph(root, 'HEAD', head=built(root, dialect='duckdb').meta)
    assert given is not None
    assert meta(given)[:2] == ('duckdb', 'option')


def test_a_change_to_a_file_above_the_project_makes_the_graph_stale(tmp_path: Path) -> None:
    """Each file the build read for the adapter is watched, those above the project too."""
    from konstruct import Project

    repo = tmp_path / 'repo'
    root = unprofiled(repo / 'transform')
    (repo / '.git').mkdir()
    (repo / 'requirements.txt').write_text('dbt-bigquery\n')
    (repo / '.github' / 'workflows').mkdir(parents=True)
    (repo / '.github' / 'workflows' / 'ci.yml').write_text('jobs: {}\n')
    project = Project(root)
    assert project.build().graph.meta['dialect'] == 'bigquery'
    assert project.changed_inputs() == []
    (repo / 'requirements.txt').write_text('dbt-snowflake\n')
    (repo / '.github' / 'workflows' / 'ci.yml').write_text('jobs: {t: {steps: []}}\n')
    assert project.changed_inputs() == ['../.github/workflows/ci.yml', '../requirements.txt']


def test_a_repository_without_a_dbt_project_reads_its_sql_in_the_adapters_dialect(tmp_path: Path) -> None:
    """With no dbt project, nothing names a dialect, so the build's own, which the SQL outside dbt
    is read in, is the one of the adapter the repository installs."""
    (tmp_path / 'jobs').mkdir()
    (tmp_path / 'jobs' / 'checks.sql').write_text(
        'create table main.checks as select id, "#a feed is listed" as check_name from raw.feeds\n'
    )
    (tmp_path / 'requirements.txt').write_text('dbt-bigquery\n')
    graph = built(tmp_path)
    assert meta(graph) == ('bigquery', 'repository', ['requirements.txt'])
    assert read_as_string(graph, 'table.main.checks')
    # A dialect given reads none of the files.
    given = built(tmp_path, dialect='duckdb')
    assert given.meta['dialect_inferred'] == []
    assert not read_as_string(given, 'table.main.checks')


# A file of the repository is untrusted: whatever it holds, it names no adapter or fails the build
# with a clear error, never a traceback.

UNREADABLE_TOML = {
    'digits': 'x = ' + '1' * 5000 + '\n',
    'arrays': 'x = ' + '[' * 200_000 + ']' * 200_000 + '\n',
    'tables': 'x = ' + '{a = ' * 3000 + '1' + '}' * 3000 + '\n',
    'syntax': 'x = [\n',
}


@pytest.mark.parametrize('name', ['pyproject.toml', 'Pipfile'])
@pytest.mark.parametrize('kind', sorted(UNREADABLE_TOML))
def test_a_toml_file_python_cannot_read_names_nothing(tmp_path: Path, name: str, kind: str) -> None:
    """An integer longer than Python reads (``ValueError``) or arrays and tables nested deeper than
    its stack (``RecursionError``), in a pull request's ``pyproject.toml`` or ``Pipfile``, name no
    adapter, as a file that is not TOML names none."""
    from konstruct.inputs.dialect import Choice, infer

    root = unprofiled(tmp_path / 'repo')
    (root / 'tools').mkdir()
    (root / 'tools' / name).write_text(UNREADABLE_TOML[kind])
    (root / 'requirements.txt').write_text('dbt-bigquery\n')
    assert infer(root).choice() == Choice('bigquery', 'repository', ('requirements.txt',))
    assert meta(built(root)) == ('bigquery', 'repository', ['requirements.txt'])


@pytest.mark.parametrize('kind', sorted(UNREADABLE_TOML))
def test_a_projects_own_pyproject_python_cannot_read_is_a_clear_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], kind: str
) -> None:
    """The project's own ``pyproject.toml``, read for ``[tool.konstruct]``, fails the build with
    the error an unreadable ``konstruct.toml`` gives, not a traceback."""
    root = unprofiled(tmp_path / 'repo')
    (root / 'pyproject.toml').write_text(UNREADABLE_TOML[kind])
    assert main(['--no-color', '-C', str(root), 'build']) == 1
    error = capsys.readouterr().err
    assert f'konstruct: error: cannot read {root / "pyproject.toml"}: ' in error
    assert 'Traceback' not in error

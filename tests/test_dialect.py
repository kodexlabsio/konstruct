"""The SQL dialect of a dbt project that nothing names, read from its profile or inferred from
its files, and what the build says of where its dialect came from."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from konstruct.core.graph import Graph
from konstruct.engine.build import build
from konstruct.engine.config import load_config
from konstruct.inputs.dialect import Choice, describe, infer
from konstruct.interfaces.cli import main


@pytest.fixture(autouse=True)
def _no_user_profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No profile of the machine's user, and no target or profile folder from the environment."""
    monkeypatch.setenv('HOME', str(tmp_path / 'home'))
    monkeypatch.delenv('DBT_PROFILES_DIR', raising=False)
    monkeypatch.delenv('DBT_TARGET', raising=False)


def texts(*files: str) -> dict[Path, str]:
    return {Path(f'f{at}.sql'): text for at, text in enumerate(files)}


# Each engine's signals


@pytest.mark.parametrize(
    ('files', 'dialect', 'evidence'),
    [
        (
            [
                "{{ config(partition_by={'field': 'dt', 'data_type': 'date'}) }}\n"
                'select safe_cast(id as int64) as id from `my-project.raw.feeds`',
                'select safe_divide(a, b) as share from t',
            ],
            'bigquery',
            ('SAFE_CAST', 'SAFE_DIVIDE', 'backtick names', 'partition_by'),
        ),
        (
            ['models:\n  shop:\n    +partition_by:\n      field: dt\n      data_type: date\n', 'select 1'],
            None,
            (),
        ),
        (
            [
                "{{ config(snowflake_warehouse='TRANSFORMING', transient=false) }}\nselect div0(a, b) as r from t",
            ],
            'snowflake',
            ('DIV0', 'snowflake_warehouse', 'transient'),
        ),
        (
            ["{{ config(dist='customer_id', sort_type='interleaved', sort=['day']) }}\nselect * from t"],
            'redshift',
            ('dist', 'sort_type'),
        ),
        (
            ["{{ config(location_root='/mnt/lake', zorder=['id']) }}\nselect * from t"],
            'databricks',
            ('location_root', 'zorder'),
        ),
    ],
    ids=['bigquery', 'one-signal', 'snowflake', 'redshift', 'databricks'],
)
def test_a_dialect_is_inferred_from_its_engines_signals(
    files: list[str], dialect: str | None, evidence: tuple[str, ...]
) -> None:
    assert infer(texts(*files)) == Choice(dialect, 'inferred' if dialect else 'default', evidence)


def test_signals_of_two_engines_keep_the_default() -> None:
    found = infer(
        texts('select safe_cast(a as int64) as a, safe_divide(a, b) as r from t', 'select div0(a, b) from t')
    )
    assert found == Choice(None, 'default', ('bigquery', 'snowflake'))
    assert (
        found.describe()
        == 'sqlglot default (the project is written for bigquery and snowflake; pass --dialect)'
    )


def test_a_project_written_for_several_adapters_keeps_the_default() -> None:
    # A package's macros dispatched to each adapter, and branches on the adapter, as Fivetran's
    # packages have, beside SQL with BigQuery's signals.
    bigquery = 'select safe_cast(a as int64) as a, safe_divide(a, b) as r from t'
    dispatched = '{% macro bigquery__json(x) %}{% endmacro %}\n{%- macro snowflake__json(x) %}{% endmacro %}'
    assert infer(texts(bigquery, dispatched)) == Choice(None, 'default', ('bigquery', 'snowflake'))
    branch = "{% if target.type in ('bigquery', 'databricks') %}{{ x }}{% endif %}"
    assert infer(texts(bigquery, branch)) == Choice(None, 'default', ('bigquery', 'databricks'))
    assert infer(texts("{% if target.type == 'sqlserver' %}1{% endif %}", bigquery)) == Choice(
        None, 'default', ('bigquery', 'tsql')
    )


def test_one_adapters_macros_and_branches_agree_with_its_signals() -> None:
    files = texts(
        'select safe_cast(a as int64) as a, safe_divide(a, b) as r from t',
        "{% macro bigquery__json(x) %}{% if target.type == 'bigquery' %}{{ x }}{% endif %}{% endmacro %}",
    )
    assert infer(files) == Choice('bigquery', 'inferred', ('SAFE_CAST', 'SAFE_DIVIDE'))


def test_nothing_found_keeps_the_default() -> None:
    assert infer(texts('select id, amount from orders')) == Choice(None, 'default')
    assert describe(None, 'default') == 'sqlglot default (none found; pass --dialect)'


def test_what_each_source_says() -> None:
    inferred = Choice('bigquery', 'inferred', ('SAFE_CAST', 'partition_by', 'backtick names'))
    assert inferred.describe() == (
        'bigquery (inferred from SAFE_CAST, partition_by and backtick names; pass --dialect to override)'
    )
    assert (
        describe('snowflake', 'profile', ['prod']) == "snowflake (the type of the dbt profile's target prod)"
    )
    assert describe('duckdb', 'option') == 'duckdb (given with --dialect)'
    # A graph built before the source was recorded.
    assert describe('duckdb', None) == 'duckdb'
    assert describe(None, None) == 'sqlglot default'


# Builds


def transit(root: Path, model: str) -> None:
    """A dbt project with no manifest, no profile and one model reading a source."""
    (root / 'dbt_project.yml').write_text('name: transit\nprofile: transit\n')
    (root / 'models').mkdir()
    (root / 'models' / 'sources.yml').write_text(
        'version: 2\nsources:\n  - name: raw\n    tables:\n      - name: feeds\n'
    )
    (root / 'models' / 'checks.sql').write_text(model)


BIGQUERY_MODEL = (
    "{{ config(materialized='table', partition_by={'field': 'dt', 'data_type': 'date'}) }}\n"
    'select dt, safe_cast(id as int64) as id, "#a feed is listed" as check_name\n'
    "from {{ source('raw', 'feeds') }}\n"
)


def built(root: Path, dialect: str | None = None) -> Graph:
    config = load_config(root)
    config.override(run_dbt=False, warehouses=False, dialect=dialect)
    return build(config).graph


def node(graph: Graph, kind: str, name: str) -> str:
    return next(n.id for n in graph.nodes.values() if n.kind == kind and n.name == name)


def test_a_bigquery_string_in_double_quotes_is_a_literal_once_the_dialect_is_inferred(tmp_path: Path) -> None:
    transit(tmp_path, BIGQUERY_MODEL)
    graph = built(tmp_path)
    assert graph.meta['dialect'] == 'bigquery'
    assert graph.meta['dialect_source'] == 'inferred'
    assert graph.meta['dialect_evidence'] == ['SAFE_CAST', 'partition_by']
    model, source = node(graph, 'model', 'checks'), node(graph, 'source', 'feeds')
    assert {c.name for c in graph.columns_of(model)} == {'dt', 'id', 'check_name'}
    # The string is a constant: no column of the source is named after it, and none feeds it.
    assert '#a feed is listed' not in {c.name for c in graph.columns_of(source)}
    assert graph.out_edges(f'{model}#check_name', 'derived_from') == []
    assert [e.target for e in graph.out_edges(f'{model}#id', 'derived_from')] == [f'{source}#id']


def test_the_dialect_given_is_used_over_the_one_inferred(tmp_path: Path) -> None:
    transit(tmp_path, BIGQUERY_MODEL)
    graph = built(tmp_path, dialect='duckdb')
    assert (graph.meta['dialect'], graph.meta['dialect_source'], graph.meta['dialect_evidence']) == (
        'duckdb',
        'option',
        [],
    )
    (tmp_path / 'konstruct.toml').write_text('dialect = "duckdb"\n')
    assert built(tmp_path).meta['dialect_source'] == 'configuration'


def test_the_profiles_type_names_the_dialect_without_trust(tmp_path: Path) -> None:
    # The repository's own profile is read as data, untrusted: its type, never its connection.
    transit(tmp_path, 'select id from {{ source("raw", "feeds") }}\n')
    (tmp_path / 'profiles.yml').write_text(
        'transit:\n  target: dev\n  outputs:\n'
        '    prod: {type: snowflake, account: "{{ env_var(\'ACCOUNT\') }}"}\n'
        '    dev: {type: snowflake}\n'
    )
    graph = built(tmp_path)
    assert (graph.meta['dialect'], graph.meta['dialect_source'], graph.meta['dialect_evidence']) == (
        'snowflake',
        'profile',
        ['dev'],
    )
    # A target the profile does not have: the type its targets share.
    (tmp_path / 'profiles.yml').write_text('transit:\n  target: ci\n  outputs:\n    dev: {type: bigquery}\n')
    assert built(tmp_path).meta['dialect'] == 'bigquery'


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


def test_an_ambiguous_project_keeps_the_default_and_says_why(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    transit(tmp_path, BIGQUERY_MODEL)
    (tmp_path / 'macros').mkdir()
    (tmp_path / 'macros' / 'json.sql').write_text(
        '{% macro bigquery__json(x) %}{% endmacro %}\n{% macro postgres__json(x) %}{% endmacro %}\n'
    )
    code = main(['--no-color', 'build', str(tmp_path), '--no-dbt', '--no-warehouse'])
    out = capsys.readouterr().out
    assert code == 0
    why = 'sqlglot default (the project is written for bigquery and postgres; pass --dialect)'
    assert f'  dialect   {why}' in out.splitlines()
    graph = Graph.read(tmp_path / 'konstruct-out' / 'graph.json')
    assert (graph.meta['dialect'], graph.meta['dialect_source'], graph.meta['dialect_evidence']) == (
        None,
        'default',
        ['bigquery', 'postgres'],
    )
    assert f'SQL dialect: {why}.' in (tmp_path / 'konstruct-out' / 'REPORT.md').read_text()
    main(['build', str(tmp_path), '--no-dbt', '--no-warehouse', '--json'])
    assert json.loads(capsys.readouterr().out)['dialect'] == {
        'name': None,
        'source': 'default',
        'evidence': ['bigquery', 'postgres'],
    }


def test_the_inferred_dialect_is_on_the_terminal_and_in_the_report(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    transit(tmp_path, BIGQUERY_MODEL)
    assert main(['--no-color', 'build', str(tmp_path), '--no-dbt', '--no-warehouse']) == 0
    why = 'bigquery (inferred from SAFE_CAST and partition_by; pass --dialect to override)'
    assert f'  dialect   {why}' in capsys.readouterr().out.splitlines()
    assert f'SQL dialect: {why}.' in (tmp_path / 'konstruct-out' / 'REPORT.md').read_text()

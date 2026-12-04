from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from konstruct import __version__
from konstruct.interfaces import toolkit
from konstruct.interfaces.cli import find_out_dir, main
from konstruct.interfaces.console import Console, colour_enabled


def run(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    code = main(['--no-color', *args])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


@pytest.mark.dbt
def test_build_prints_what_it_found(
    jaffle: Path, dbt_on_path: None, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = run(capsys, 'build', str(jaffle))
    assert code == 0
    assert 'building' in err
    lines = out.splitlines()
    assert lines[0] == f'Built {jaffle}'
    assert (
        '  dbt          jaffle_shop (.)            6 models, 3 seeds, 26 tests, 1 exposure  '
        '(ran dbt docs generate)' in lines
    )
    assert '  duckdb       duckdb jaffle_shop.duckdb  10 relations  (dbt profile jaffle_shop)' in lines
    assert '  airflow      dags/jaffle_shop_daily.py  1 DAG, 6 tasks' in lines
    assert '  lineage      36 of 36 columns of models and built tables (100%)' in lines
    assert '  warnings     none' in lines
    assert any(
        line.startswith(
            '  wrote        graph.json, REPORT.md, graph.html, ontology.yml, BRIEF.md, explain.json to '
        )
        for line in lines
    )

    code, out, _ = run(capsys, 'build', str(jaffle), '--update')
    assert code == 0
    assert '  reused       8 of 8 cached analyses' in out.splitlines()

    code, out, _ = run(capsys, 'build', '-C', str(jaffle), '--json', '-u')
    data = json.loads(out)
    assert data['nodes']['model'] == 6
    assert data['lineage'] == {'covered': 36, 'columns': 36}
    assert data['cache'] == {'hits': 8, 'misses': 0}
    assert {i['input'] for i in data['inputs']} == {'dbt', 'duckdb', 'airflow', 'definitions'}


@pytest.mark.dbt
def test_query_commands(jaffle_built_graph: Path, capsys: pytest.CaptureFixture[str]) -> None:
    project = str(jaffle_built_graph)
    code, out, _ = run(capsys, 'impact', 'stg_payments.amount', '-C', project)
    assert code == 0
    # The summary is the one --json and the MCP tool give; the text says which relations only join.
    assert out.splitlines()[:3] == [
        'Downstream of stg_payments.amount (model, DOUBLE)',
        '8 columns, 4 relations, 5 tests, 1 exposure, 2 tasks and 2 business terms downstream.',
        '1 of the relations reads the column in a join or filter.',
    ]
    code, out, _ = run(capsys, '-C', project, 'trace', 'orders.amount', '--json')
    assert code == 0 and json.loads(out)['direction'] == 'upstream'
    code, out, _ = run(capsys, 'path', 'raw_orders', 'orders', '--project', project)
    assert code == 0 and '  v feeds\n  orders      model' in out
    code, out, _ = run(capsys, 'search', 'lifetime', 'value', '-C', project, '-n', '1')
    assert code == 0 and out.startswith('Customer lifetime value')
    code, out, _ = run(capsys, 'search', '--meaning', 'turnover', '-C', project, '-k', 'column', '--json')
    found = json.loads(out)['results']
    assert code == 0 and 'orders.amount' in [r['label'] for r in found]
    assert all(r['kind'] == 'column' and r.get('matched') for r in found)
    graph_file = str(jaffle_built_graph / 'konstruct-out' / 'graph.json')
    code, out, _ = run(capsys, 'describe', 'customers', '--graph', graph_file)
    assert code == 0 and out.startswith('customers (model)')
    code, out, _ = run(capsys, 'list', 'models', '-C', project)
    assert code == 0 and out.splitlines()[0].startswith('customers')
    code, out, _ = run(capsys, 'list', 'tasks', 'dags', '-C', project, '--json')
    assert {i['kind'] for i in json.loads(out)['items']} == {'task', 'dag'}
    code, _, err = run(capsys, 'list', 'widgets', '-C', project)
    assert code == 2 and "unknown kind 'widgets'" in err
    code, out, _ = run(capsys, 'query', 'which', 'models', 'use', 'payments', '-C', project)
    assert code == 0 and 'stg_payments' in out
    code, out, _ = run(capsys, 'open', '--print-only', '-C', project)
    assert code == 0 and out.strip().endswith('konstruct-out/graph.html')
    code, _, err = run(capsys, 'impact', 'nope', '-C', project)
    assert code == 1 and "nothing in the graph matches 'nope'" in err


def test_path_without_a_connection_exits_3(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / 'a.sql').write_text('create table b as select x from a; create table d as select y from c')
    code, out, _ = run(capsys, 'path', 'b', 'd', '-C', str(tmp_path))
    assert code == 3 and out.startswith('No path between b and d')


def test_query_commands_build_a_missing_graph(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / 'x.sql').write_text('create table t2 as select a + 1 as b from t1')
    code, _, err = run(capsys, 'impact', 'x', '-C', str(tmp_path), '--no-build')
    assert code == 1 and 'run `konstruct build` first' in err
    code, out, err = run(capsys, 'trace', 't2.b', '-C', str(tmp_path))
    assert code == 0
    assert 'no graph yet; building' in err
    assert '`- t1.a  transformed  table' in out


def test_stale_graphs_are_reported_and_refreshed(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    sql = tmp_path / 'x.sql'
    sql.write_text('create table t2 as select a from t1')
    assert run(capsys, 'build', str(tmp_path))[0] == 0
    sql.write_text('create table t2 as select a, c from t1')
    later = time.time() + 5
    os.utime(sql, (later, later))
    code, out, err = run(capsys, 'describe', 't2', '-C', str(tmp_path))
    assert code == 0 and 'older than 1 changed input(s) (x.sql)' in err
    assert 'Columns (1)' in out
    code, out, err = run(capsys, 'describe', 't2', '-C', str(tmp_path), '--refresh')
    assert 'updating the graph' in err
    assert 'Columns (2)' in out


def test_build_options_and_errors(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / 'x.sql').write_text('create table t2 as select a from t1')
    out_dir = tmp_path / 'o'
    code, _, _ = run(
        capsys,
        'build',
        str(tmp_path),
        '--no-dbt',
        '--no-warehouse',
        '--dialect',
        'postgres',
        '--out',
        str(out_dir),
    )
    assert code == 0
    assert json.loads((out_dir / 'graph.json').read_text())['meta']['dialect'] == 'postgres'
    code, _, err = run(capsys, 'build', str(tmp_path / 'missing'))
    assert code == 1 and 'is not a directory' in err
    (tmp_path / 'bad.sql').write_text('select from where (')
    code, out, _ = run(capsys, 'build', str(tmp_path), '--strict')
    assert code == 1 and re.search(r'^  warnings +1$', out, re.M)
    (tmp_path / 'konstruct.toml').write_text("[[warehouse]]\ntype = 'oracle'\n")
    code, _, err = run(capsys, 'build', str(tmp_path))
    assert code == 1 and "unknown warehouse type 'oracle'" in err
    (tmp_path / 'konstruct.toml').write_text('not = [toml')
    code, _, err = run(capsys, 'build', str(tmp_path))
    assert code == 1 and 'cannot read' in err


def test_build_takes_dbt_vars(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """``--vars`` as dbt takes it: a model a var enables is read, and text that is not a mapping
    of vars is a usage error that says what is wrong."""
    (tmp_path / 'models').mkdir()
    (tmp_path / 'dbt_project.yml').write_text('name: shop\nprofile: shop\n')
    (tmp_path / 'models' / 'orders.sql').write_text('select 1 as id')
    (tmp_path / 'models' / 'claims.sql').write_text(
        "{{ config(enabled=var('claims_enabled', false)) }}\nselect id from {{ ref('orders') }}"
    )
    code, out, _ = run(capsys, 'build', str(tmp_path), '--json')
    assert code == 0 and json.loads(out)['nodes']['model'] == 1
    code, out, _ = run(capsys, 'build', str(tmp_path), '--json', '--vars', '{"claims_enabled": true}')
    assert code == 0 and json.loads(out)['nodes']['model'] == 2
    graph = json.loads((tmp_path / 'konstruct-out' / 'graph.json').read_text())
    assert graph['meta']['dbt_vars'] == {'claims_enabled': True}
    for given, error in (
        ('{claims_enabled: [', 'argument --vars: the value is not YAML or JSON: '),
        ('claims_enabled', 'argument --vars: the value is a mapping of names to values'),
        (
            '{big: 99999999999999999999}',
            'argument --vars: the value: big holds 99999999999999999999, outside',
        ),
        ('{rate: .nan}', 'argument --vars: the value: rate holds nan, which JSON cannot hold'),
    ):
        with pytest.raises(SystemExit) as exited:
            run(capsys, 'build', str(tmp_path), '--vars', given)
        assert exited.value.code == 2 and error in capsys.readouterr().err
    # A repository's own konstruct.toml is an error that names it, not a traceback.
    (tmp_path / 'konstruct.toml').write_text('[dbt]\nvars = { big = 99999999999999999999 }\n')
    code, _, err = run(capsys, 'build', str(tmp_path))
    assert code == 1 and '[dbt] vars: big holds 99999999999999999999, outside' in err
    assert 'Traceback' not in err


_TUVA_BOOLEAN_VAR = """{% macro tuva_boolean_var(name, default=false) %}
    {%- set value = var(name, default) -%}
    {%- if value is string -%}{% do return(value | lower in ('true', 'yes', '1')) %}{%- endif -%}
    {% do return(var(name, default)) %}
{% endmacro %}
"""


@pytest.mark.parametrize(
    ('given', 'claims'),
    [
        ((), False),
        (('--vars', '{claims_enabled: true}'), True),
        # The macro's default is another var, as a mart's switch falls back on the project's.
        (('--vars', '{tuva_marts_enabled: true}'), True),
        (('--vars', '{tuva_marts_enabled: true, claims_enabled: false}'), False),
        (('--vars', '{claims_enabled: "True"}'), True),
        (('--vars', '{claims_enabled: "false"}'), False),
    ],
)
def test_build_switches_a_model_by_a_macro_that_returns_a_var(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], given: tuple[str, ...], claims: bool
) -> None:
    """A model enabled by a macro that returns a var (``{% do return(var(name, default)) %}``), as
    the Tuva Project's ``tuva_boolean_var`` does: the macro's call is the value it returns, read
    with the vars ``--vars`` gives, so the model is in the graph exactly when they enable it, and
    Konstruct knows it, so nothing is kept for want of a value."""
    (tmp_path / 'models').mkdir()
    (tmp_path / 'macros').mkdir()
    (tmp_path / 'macros' / 'tuva_boolean_var.sql').write_text(_TUVA_BOOLEAN_VAR)
    (tmp_path / 'dbt_project.yml').write_text(
        'name: shop\nprofile: shop\nvars:\n  tuva_marts_enabled: false\n'
    )
    (tmp_path / 'models' / 'eligibility.sql').write_text('select 1 as person_id, 2 as plan_id')
    (tmp_path / 'models' / 'claims.sql').write_text(
        "{{ config(enabled=tuva_boolean_var('claims_enabled', var('tuva_marts_enabled', false))) }}\n"
        "select person_id, plan_id as plan from {{ ref('eligibility') }}"
    )
    code, out, _ = run(capsys, 'build', str(tmp_path), '--json', *given)
    assert code == 0
    assert json.loads(out)['nodes']['model'] == (2 if claims else 1)
    graph = json.loads((tmp_path / 'konstruct-out' / 'graph.json').read_text())
    assert ('model.shop.claims' in {n['id'] for n in graph['nodes']}) is claims
    assert [w for w in graph['warnings'] if 'whether dbt enables' in w] == []
    if claims:
        plan = [
            e['target']
            for e in graph['edges']
            if e['source'] == 'model.shop.claims#plan' and e['kind'] == 'derived_from'
        ]
        assert plan == ['model.shop.eligibility#plan_id']


def test_review_reads_both_sides_with_the_dbt_vars(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A change to a model only a var enables is reviewed once the var is given: the graph is
    built with it, and the base is read with it too."""
    from tests.test_history import commit, git

    git(tmp_path, 'init', '-q', '-b', 'main')
    (tmp_path / 'models').mkdir()
    (tmp_path / 'dbt_project.yml').write_text('name: shop\nprofile: shop\n')
    (tmp_path / 'models' / 'orders.sql').write_text('select 1 as id, 2 as amount')
    gate = "{{ config(enabled=var('claims_enabled', false)) }}\n"
    (tmp_path / 'models' / 'claims.sql').write_text(
        gate + "select id, amount as total from {{ ref('orders') }}"
    )
    commit(tmp_path, 'Add the shop', 'Ada', '2026-01-05T10:00:00+00:00')
    (tmp_path / 'models' / 'claims.sql').write_text(gate + "select id from {{ ref('orders') }}")
    reviewed = ['-q', '-C', str(tmp_path), 'review', '--base', 'HEAD', '--json']
    code, out, _ = run(capsys, *reviewed)
    assert code == 0 and json.loads(out)['diff']['counts']['removed'] == 0
    code, out, _ = run(capsys, *reviewed, '--vars', '{claims_enabled: true}')
    assert code == 0 and json.loads(out)['diff']['counts']['removed'] == 1


@pytest.mark.parametrize('given', [['--vars', '{claims_enabled: true}'], []])
def test_review_builds_without_dbt_or_warehouses_when_asked(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, given: list[str]
) -> None:
    """The build review makes, for --vars or for a project with no graph yet, runs no dbt and
    connects to no warehouse with --no-dbt and --no-warehouse, even in a trusted project."""
    from konstruct.interfaces.project import Project
    from tests.test_history import commit, git

    git(tmp_path, 'init', '-q', '-b', 'main')
    (tmp_path / 'models').mkdir()
    (tmp_path / 'dbt_project.yml').write_text('name: shop\nprofile: shop\n')
    (tmp_path / 'models' / 'orders.sql').write_text('select 1 as id')
    commit(tmp_path, 'Add the shop', 'Ada', '2026-01-05T10:00:00+00:00')
    monkeypatch.setenv('KONSTRUCT_TRUST_CONFIG', '1')
    builds: list[dict[str, Any]] = []
    real = Project.build

    def build(self: Project, **options: Any) -> Any:
        builds.append(options)
        return real(self, **options)

    monkeypatch.setattr(Project, 'build', build)
    reviewed = ['-q', '-C', str(tmp_path), 'review', '--base', 'HEAD', '--json', *given]
    code, _, _ = run(capsys, *reviewed, '--no-dbt', '--no-warehouse')
    assert code == 0
    assert [(b.get('run_dbt'), b.get('warehouses')) for b in builds] == [(False, False)]
    builds.clear()
    code, _, _ = run(capsys, *reviewed)
    assert code == 0
    assert [(b.get('run_dbt'), b.get('warehouses', True)) for b in builds] == (
        [(None, True)] if given else []
    )


def test_empty_project(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = run(capsys, 'build', str(tmp_path))
    assert code == 0
    assert re.search(r'^  inputs +none found: no dbt project, DAG, SQL file or warehouse$', out, re.M)


@pytest.mark.dbt
def test_status_and_init(
    built_jaffle: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    jaffle = tmp_path / 'jaffle_shop'
    shutil.copytree(built_jaffle, jaffle)
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('PATH', '/usr/bin:/bin')
    code, out, _ = run(capsys, 'status', '-C', str(jaffle))
    assert code == 0
    assert '  dbt          jaffle_shop (.): no target/manifest.json yet' in out
    assert '  warehouse    duckdb jaffle_shop.duckdb (dbt profile jaffle_shop)' in out
    assert '  sql          no SQL files found' in out
    assert '  graph        not built yet; run `konstruct build`' in out
    assert '  skills       not installed; run `konstruct install`' in out
    code, out, _ = run(capsys, 'status', '-C', str(jaffle), '--json')
    assert json.loads(out)['dag_files'] == ['dags/jaffle_shop_daily.py']

    code, out, _ = run(capsys, 'init', '-C', str(jaffle))
    assert code == 0 and 'wrote' in out
    text = (jaffle / 'konstruct.toml').read_text()
    assert 'projects = ["."]' in text and 'dags = ["dags"]' in text and 'path = "jaffle_shop.duckdb"' in text
    code, _, err = run(capsys, 'init', '-C', str(jaffle))
    assert code == 1 and 'already exists' in err
    assert run(capsys, 'init', '-C', str(jaffle), '--force')[0] == 0
    code, out, _ = run(capsys, 'init', '-C', str(jaffle), '--stdout')
    assert out.startswith('# Konstruct configuration')
    assert '[spark]\n# paths = ["jobs/"]\n# dialect = "spark"' in out
    assert '[looker]\n# paths = ["lookml/"]' in out
    code, out, _ = run(capsys, 'status', '-C', str(jaffle))
    assert '  config       konstruct.toml' in out
    run(capsys, 'install', '--target', str(jaffle))
    code, out, _ = run(capsys, 'status', '-C', str(jaffle))
    assert '  skills       project (Claude Code and Cursor)' in out
    code, out, _ = run(capsys, 'status', '-C', str(jaffle), '--json')
    status = json.loads(out)
    # The values keep the shape `status --json` has always had; the counts are a new key.
    assert 'project (Claude Code and Cursor)' in status['skills']
    assert {'scope': 'project', 'path': '.claude/skills', 'skills': len(toolkit.SKILLS)} in status[
        'skill_directories'
    ]


def test_find_out_dir_looks_upwards(tmp_path: Path) -> None:
    (tmp_path / 'konstruct-out').mkdir()
    (tmp_path / 'konstruct-out' / 'graph.json').write_text('{}')
    nested = tmp_path / 'a' / 'b'
    nested.mkdir(parents=True)
    assert find_out_dir(nested) == tmp_path / 'konstruct-out'
    assert find_out_dir(tmp_path / 'konstruct-out') == tmp_path / 'konstruct-out'


def test_no_command_prints_help(capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = run(capsys)
    assert code == 2 and 'Usage: konstruct <command>' in out and '\nExamples\n' in out


def test_colour(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv('FORCE_COLOR', '1')
    monkeypatch.delenv('NO_COLOR', raising=False)
    assert Console().ui.paint('x', 'strong') == '\x1b[1mx\x1b[0m'
    monkeypatch.setenv('NO_COLOR', '1')
    assert not colour_enabled(sys.stdout)
    assert Console(colour=False).ui.paint('x', 'error') == 'x'
    Console(quiet=True).info('hidden')
    Console(colour=False).warn('shown')
    assert capsys.readouterr().err == 'konstruct: shown\n'


def test_version_and_help() -> None:
    env = {**os.environ, 'PYTHONPATH': str(Path(__file__).resolve().parents[1] / 'src')}

    def cli(*args: str) -> str:
        return subprocess.run(
            [sys.executable, '-m', 'konstruct.interfaces.cli', *args],
            capture_output=True,
            text=True,
            env=env,
            check=True,
        ).stdout

    assert cli('--version').strip() == f'konstruct {__version__}'
    help_text = cli('--help')
    for command in (
        'build',
        'status',
        'init',
        'query',
        'impact',
        'trace',
        'path',
        'search',
        'describe',
        'list',
        'open',
        'install',
        'mcp',
    ):
        assert re.search(rf'^  {command} +\w', help_text, re.M)
    assert '--refresh' in cli('impact', '--help') and '-C DIR' in cli('impact', '--help')


def test_verify_needs_a_duckdb_warehouse(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / 'x.sql').write_text('create table t2 as select a from t1')
    code, _, err = run(capsys, 'verify', '-C', str(tmp_path))
    assert (
        code == 1
        and 'needs the models built in a DuckDB file or a Postgres database' in err
        and '--warehouse snowflake, bigquery, databricks or trino' in err
    )


def test_verify_why(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from .test_why import make_project

    make_project(tmp_path)
    base = ['verify', '-C', str(tmp_path), '--warehouse', str(tmp_path / 'shop.duckdb')]
    code, out, _ = run(capsys, *base, '--why', 'ltv.total', '--where', 'customer_id=1')
    assert code == 0 and out.startswith('ltv.total where customer_id = 1: 35\n  = SUM(orders.amount)')
    assert 'Contributing rows (3)' in out and "ltv: WHERE o.status <> 'void'" in out
    assert 'Run read-only against shop.duckdb' in out
    code, out, _ = run(capsys, *base, '--why', 'ltv.total', '--where', 'customer_id=1', '-n', '1', '--json')
    data = json.loads(out)
    assert code == 0 and data['value'] == 35 and len(data['contributions']) == 1 and data['capped'] is True
    code, _, err = run(capsys, *base, '--where', 'customer_id=1')
    assert code == 2 and '--where picks the row for --why' in err
    code, _, err = run(capsys, *base, '--why', 'ltv.total', '--where', 'customer_id')
    assert code == 1 and "--where takes column=value, not 'customer_id'" in err


def test_verify_mutate(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from .test_mutation import make_shop

    make_shop(tmp_path)
    report = tmp_path / 'report.md'
    options = [
        '--warehouse',
        str(tmp_path / 'shop.duckdb'),
        '--max-mutants',
        '6',
        '--operators',
        'coalesce, aggregate',
    ]
    code, out, _ = run(
        capsys, 'verify', '-C', str(tmp_path), '--mutate', *options, '--no-suggest', '--markdown', str(report)
    )
    assert code == 0 and out.startswith('Mutation testing against shop.duckdb (seed 1729, up to 6 mutants')
    assert (
        'Mutation score' in out and 'customer_value' in out and 'Wrote MUTATION.md and mutation.json' in out
    )
    assert report.read_text().startswith('# Konstruct mutation testing')
    written = json.loads((tmp_path / 'konstruct-out' / 'mutation.json').read_text())
    assert written['operators'] == ['coalesce', 'aggregate'] and written['max_rows'] == 1000
    code, out, _ = run(capsys, 'verify', '-C', str(tmp_path), '--mutate', *options, '--json', '--seed', '3')
    data = json.loads(out)
    assert code == 0 and data['seed'] == 3 and data['totals']['mutants'] <= 6
    assert all(m['suggestions'] for m in data['models'][0]['mutants'] if m['status'] == 'survived')
    code, _, err = run(capsys, 'verify', '-C', str(tmp_path), '--mutate', '--operators', 'nope')
    assert code == 1 and "unknown mutation operator 'nope'" in err


@pytest.mark.usefixtures('trust_config')
def test_status_lists_every_input_and_the_packs_bound(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import duckdb

    monkeypatch.setenv('HOME', str(tmp_path))
    con = duckdb.connect(str(tmp_path / 'w.duckdb'))
    con.execute('create schema stripe')
    con.execute(
        'create table stripe.charge (id varchar, amount bigint, amount_refunded bigint, captured boolean, '
        'paid boolean, currency varchar, livemode boolean)'
    )
    con.execute('create table stripe.customer (id varchar, delinquent boolean, livemode boolean)')
    con.close()
    (tmp_path / 'assets.py').write_text('from dagster import asset\n\n@asset\ndef a():\n    pass\n')
    (tmp_path / 'shop.ossie.yaml').write_text('version: "0.2.0.dev0"\nname: shop\ndatasets: []\n')
    (tmp_path / 'terms.ttl').write_text('')
    (tmp_path / 'vocabdir').mkdir()
    other = tmp_path.parent / f'{tmp_path.name}-other'  # beside the project, not inside it
    other.mkdir()
    (other / 'assets.py').write_text('from dagster import asset\n\n@asset\ndef b():\n    pass\n')
    (tmp_path / 'konstruct.toml').write_text(
        f'repositories = ["../{other.name}"]\n\n[vocabularies]\npaths = ["terms.ttl", "vocabdir"]\n'
    )
    code, out, _ = run(capsys, 'status', '-C', str(tmp_path))
    assert code == 0
    assert '  dagster       1 Dagster file: assets.py' in out
    assert '  ossie         1 Ossie model: shop.ossie.yaml' in out
    assert '  vocabularies  1 vocabulary file: terms.ttl' in out  # a directory is not one
    assert f'  repository    {other.name} (../{other.name}): 1 Dagster file' in out
    assert 'packs' not in out  # nothing built yet
    run(capsys, 'build', '-C', str(tmp_path))
    code, out, _ = run(capsys, 'status', '-C', str(tmp_path), '--json')
    assert json.loads(out)['ontology_packs'] == [{'name': 'stripe', 'detail': 'w.stripe: 4 terms'}]
    code, out, _ = run(capsys, 'status', '-C', str(tmp_path))
    assert '  packs         stripe (w.stripe: 4 terms)' in out


def test_status_shows_what_the_last_build_read_from_the_warehouse(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv('HOME', str(tmp_path))
    (tmp_path / 'x.sql').write_text('create table t2 as select a from t1')
    run(capsys, 'build', '-C', str(tmp_path))
    path = tmp_path / 'konstruct-out' / 'graph.json'
    data = json.loads(path.read_text())
    data['meta']['sources'] += [
        {'input': 'fivetran', 'name': 'stripe', 'detail': '12 tables'},
        {'input': 'usage', 'path': 'snowflake', 'detail': '12 columns queried in the last 90 days'},
    ]
    path.write_text(json.dumps(data))
    code, out, _ = run(capsys, 'status', '-C', str(tmp_path))
    assert code == 0
    assert '  fivetran     stripe: 12 tables' in out
    assert '  usage        snowflake: 12 columns queried in the last 90 days' in out
    code, out, _ = run(capsys, 'status', '-C', str(tmp_path), '--json')
    assert code == 0
    assert json.loads(out)['built_from'] == [
        {'input': 'fivetran', 'name': 'stripe', 'detail': '12 tables'},
        {'input': 'usage', 'name': 'snowflake', 'detail': '12 columns queried in the last 90 days'},
    ]


def test_check_sql(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import io

    from tests.test_checksql import NET_REVENUE, make_shop

    make_shop(tmp_path)
    query = tmp_path / 'query.sql'
    query.write_text(NET_REVENUE)
    project = ['-C', str(tmp_path), 'check-sql']
    code, out, _ = run(capsys, *project, str(query))
    assert code == 1 and out.startswith('1 error, 0 warnings, 0 notes in 1 statement.\n')
    assert '\nCorrected SQL\n' in out
    code, out, _ = run(capsys, *project, str(query), '--format', 'markdown')
    assert code == 1 and '| error | `missing-filter` |' in out and '```sql' in out
    code, out, _ = run(capsys, *project, str(query), '--json')
    data = json.loads(out)
    assert code == 1 and data['format_version'] == 1 and data['findings'][0]['term'] == 'Net revenue'
    # A warning fails the check only with --strict; SQL can come on standard input.
    retired = 'select sum(gross_revenue) as revenue from mart.customer_revenue'
    for strict, expected in (([], 0), (['--strict'], 1)):
        monkeypatch.setattr(sys, 'stdin', io.StringIO(retired))
        code, out, _ = run(capsys, *project, '-', *strict)
        # The query is checked as written: the retired column computes what Net revenue's does.
        assert (code, out.splitlines()[0]) == (expected, '0 errors, 1 warning, 1 note in 1 statement.')
    query.write_text(
        'select p.customer_id, p.returned from (pivot raw.orders on status using sum(amount) group by customer_id) p'
    )
    code, out, _ = run(capsys, *project, str(query))
    assert code == 1 and 'unchecked' in out  # a statement never analysed does not pass
    for args, message in (
        ([], 'give a file of SQL, - for standard input, or --history'),
        ([str(query), '--history'], 'give a file of SQL or --history, not both'),
        (['--history', '--format', 'markdown'], '--format markdown is for a check of SQL'),
    ):
        code, _, err = run(capsys, *project, *args)
        assert code == 2 and message in err
    code, _, err = run(capsys, *project, str(tmp_path / 'missing.sql'))
    assert code == 1 and 'cannot read' in err and 'missing.sql' in err
    code, _, err = run(capsys, *project, '--history')
    assert code == 1 and 'no Snowflake, BigQuery or Databricks warehouse is configured' in err
    for option in ('--days', '--limit'):
        for value in ('0', '-1'):
            code, _, err = run(capsys, *project, '--history', option, value)
            assert code == 2 and f'{option} must be at least 1' in err


def test_check_sql_history_fails_with_strict_on_an_approved_measure_computed_differently(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from konstruct.inputs import usage
    from tests.test_checksql import make_shop

    make_shop(tmp_path)
    texts = {
        'approved': 'select c.region, sum(o.amount) as net_revenue from raw.orders o '
        'join raw.customers c on c.customer_id = o.customer_id group by c.region',
        'none': 'select region, sum(net_revenue) as net_revenue from mart.customer_revenue group by region',
    }
    project = ['-C', str(tmp_path), 'check-sql', '--history']
    for name, expected in (('approved', 1), ('none', 0)):
        found = usage.QueryHistory([usage.HistoryQuery(texts[name], 'ANA', 3)])
        monkeypatch.setattr(usage, 'project_history', lambda config, found=found, **options: found)
        code, out, _ = run(capsys, *project)
        assert code == 0 and out.startswith('1 query checked (3 runs);')
        assert run(capsys, *project, '--strict')[0] == expected, name


def test_diff_and_gate_take_json_and_history_takes_n() -> None:
    from konstruct.interfaces.cli import parser

    root = parser()
    assert root.parse_args(['diff', '--json']).json
    assert root.parse_args(['gate', '--json']).json
    assert root.parse_args(['history', 'orders.amount', '-n', '5']).limit == 5
    assert not root.parse_args(['diff']).json


@pytest.mark.parametrize('args', [['--help'], ['impact', '--help'], []])
def test_help_loads_neither_the_build_nor_the_sql_parser(args: list[str]) -> None:
    code = (
        'import sys\n'
        'from konstruct.interfaces.cli import main\n'
        'try:\n'
        f'    main({args!r})\n'
        'except SystemExit:\n'
        '    pass\n'
        "print(sorted(m for m in ('sqlglot', 'konstruct.engine.build', 'konstruct.analysis.explain') "
        'if m in sys.modules))\n'
    )
    shown = subprocess.run(
        [sys.executable, '-c', code], capture_output=True, text=True, check=True
    ).stdout.splitlines()
    assert shown[-1] == '[]'


def loaded_by(code: str, stdin: str = '') -> tuple[list[str], set[str]]:
    """What ``code`` prints, run in a fresh interpreter, and which of the slow imports it loads:
    the SQL parser, Jinja, YAML, the MCP SDK and the build."""
    probe = (
        'import json, sys\n'
        f'{code}\n'
        "print(json.dumps([m for m in ('sqlglot', 'jinja2', 'yaml', 'mcp', 'konstruct.engine.build') "
        'if m in sys.modules]))\n'
    )
    shown = subprocess.run(
        [sys.executable, '-c', probe], input=stdin, capture_output=True, text=True, check=True
    ).stdout.splitlines()
    return shown[:-1], set(json.loads(shown[-1]))


@pytest.mark.parametrize('command', ['trace', 'impact'])
def test_walks_load_neither_the_build_nor_the_sql_parser(jaffle_built_graph: Path, command: str) -> None:
    """A walk reads the graph and asks whether its inputs changed; neither needs sqlglot, Jinja,
    YAML, the MCP SDK or the build."""
    _, loaded = loaded_by(
        'from konstruct.interfaces.cli import main\n'
        f'assert main(["-C", {str(jaffle_built_graph)!r}, {command!r}, "orders.amount"]) == 0'
    )
    assert loaded == set()


def test_a_hook_that_finds_the_files_unchanged_loads_neither_the_sql_parser_nor_the_mcp_sdk(
    jaffle_built_graph: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The hook runs after every edit, and first asks whether the files are as its last run left
    them. Answering that, and giving the last run's answer again, needs neither sqlglot nor
    Jinja, nor the MCP SDK the answer's notice was once read from."""
    from .test_hook import git

    monkeypatch.delenv('CLAUDE_PROJECT_DIR', raising=False)
    project = tmp_path / 'jaffle_shop'
    shutil.copytree(jaffle_built_graph, project)
    (project / '.gitignore').write_text('konstruct-out/\ntarget/\nlogs/\n*.duckdb*\n.user.yml\n')
    git(project, 'init', '-q', '-b', 'main')
    git(project, 'add', '-A')
    git(project, 'commit', '-q', '-m', 'Example')
    staging = project / 'models' / 'staging' / 'stg_payments.sql'
    staging.write_text(staging.read_text() + '\n')
    edit = json.dumps({'cwd': str(project), 'tool_input': {'file_path': str(staging)}})
    hook = 'from konstruct.interfaces.cli import main\nmain(["hook", "post-edit"])'
    first, loaded = loaded_by(hook, edit)
    # The renderer is in the core, so jinja2 is never loaded, here or on the build path.
    assert {'sqlglot', 'konstruct.engine.build'} <= loaded and loaded.isdisjoint({'mcp', 'jinja2'})
    again, loaded = loaded_by(hook, edit)
    assert again == first and 'Konstruct gate passed' in first[0]
    assert loaded.isdisjoint({'sqlglot', 'jinja2', 'mcp', 'konstruct.engine.build'})


def test_every_hint_names_a_command_the_parser_accepts() -> None:
    # An error's hint is a command to try next, so it must parse: a wrong option would send the
    # user, or an agent, to a second error.
    import re
    import shlex

    from konstruct.interfaces.cli import parser

    pattern = re.compile(r"hint=f?'`konstruct ([^`]+)`'")
    sources = (Path(__file__).parent.parent / 'konstruct').rglob('*.py')
    hints = [h for path in sources for h in pattern.findall(path.read_text(encoding='utf-8'))]
    assert hints
    for hint in hints:
        parser().parse_args(shlex.split(re.sub(r'\{[^}]*\}', 'orders', hint)))


def test_conform(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from tests.test_checksql import make_shop

    make_shop(tmp_path)
    layer = tmp_path / 'layer.sql'
    layer.write_text(
        'CREATE SEMANTIC VIEW v TABLES (o AS shop.raw.orders PRIMARY KEY (order_id)) '
        'METRICS (o.total AS SUM(o.no_such_column));'
    )
    code, out, _ = run(capsys, '-C', str(tmp_path), 'conform', str(layer))
    assert code == 1
    assert 'metric total  column-missing' in out
    code, out, _ = run(capsys, '-C', str(tmp_path), 'conform', str(layer), '--json')
    assert code == 1
    data = json.loads(out)
    assert data['format_version'] == 1 and data['summary']['column_missing'] >= 1
    clean = tmp_path / 'clean.sql'
    clean.write_text('CREATE SEMANTIC VIEW v TABLES (o AS shop.raw.orders PRIMARY KEY (order_id));')
    assert run(capsys, '-C', str(tmp_path), 'conform', str(clean))[0] == 0
    code, _, err = run(capsys, '-C', str(tmp_path), 'conform')
    assert code == 2 and 'give a file or folder' in err
    code, _, err = run(capsys, '-C', str(tmp_path), 'conform', str(clean), '--view', 'x')
    assert code == 2 and '--warehouse' in err

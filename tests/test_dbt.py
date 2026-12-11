from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from konstruct.core.graph import Graph, Node
from konstruct.inputs import dbt

from .conftest import cpu_seconds

pytestmark = pytest.mark.dbt


@pytest.fixture
def loaded(jaffle_with_artefacts: Path) -> tuple[Graph, dbt.DbtLoad]:
    graph = Graph()
    graph.meta['root'] = str(jaffle_with_artefacts)
    project = dbt.find_projects(jaffle_with_artefacts)[0]
    dbt.ensure_artefacts(project, run_dbt=False, graph=graph)
    result = dbt.load(project, graph, dialect=None)
    assert result is not None
    return graph, result


def test_find_projects_skips_packages_and_targets(tmp_path: Path) -> None:
    (tmp_path / 'a').mkdir()
    (tmp_path / 'a' / 'dbt_project.yml').write_text('name: alpha\nmodel-paths: [src]\n')
    for ignored in ('dbt_packages/pkg', 'a/target/x', '.venv/lib'):
        (tmp_path / ignored).mkdir(parents=True)
        (tmp_path / ignored / 'dbt_project.yml').write_text('name: ignored\n')
    projects = dbt.find_projects(tmp_path)
    assert [p.name for p in projects] == ['alpha']
    assert projects[0].source_paths[0] == tmp_path / 'a' / 'src'


def test_ensure_artefacts_generates_a_compiled_manifest_and_catalog(jaffle: Path, dbt_on_path: None) -> None:
    graph = Graph()
    project = dbt.find_projects(jaffle)[0]
    assert not project.manifest_path.exists()
    dbt.ensure_artefacts(project, run_dbt=True, graph=graph)
    result = dbt.load(project, graph, dialect=None)
    assert result is not None
    assert result.project.manifest_path.is_file()
    assert result.project.catalog_path.is_file()
    assert result.dialect == 'duckdb'
    assert (result.default_catalog, result.default_schema) == ('jaffle_shop', 'main')
    assert all(m.compiled for m in result.models)
    assert graph.warnings == []


def test_models_seeds_and_relations(loaded: tuple[Graph, dbt.DbtLoad]) -> None:
    graph, _ = loaded
    orders = graph.nodes['model.jaffle_shop.orders']
    assert orders.kind == 'model'
    assert orders.relation == 'jaffle_shop.main.orders'
    assert orders.path == 'models/orders.sql'
    assert orders.attrs['materialized'] == 'table'
    assert orders.description and 'orders' in orders.description
    assert graph.nodes['seed.jaffle_shop.raw_payments'].kind == 'seed'
    assert (
        graph.node_for_relation('jaffle_shop.main.stg_orders') is graph.nodes['model.jaffle_shop.stg_orders']
    )
    feeds = {(e.source, e.target) for e in graph.edges if e.kind == 'feeds'}
    assert ('model.jaffle_shop.stg_payments', 'model.jaffle_shop.orders') in feeds
    assert ('seed.jaffle_shop.raw_orders', 'model.jaffle_shop.stg_orders') in feeds


def test_columns_come_from_the_catalog_in_order_with_docs(loaded: tuple[Graph, dbt.DbtLoad]) -> None:
    graph, _ = loaded
    columns = graph.columns_of('model.jaffle_shop.orders')
    assert [c.name for c in columns][:4] == ['order_id', 'customer_id', 'order_date', 'status']
    assert 'amount' in [c.name for c in columns]
    order_id = graph.column('model.jaffle_shop.orders', 'order_id')
    assert order_id is not None
    assert order_id.data_type == 'INTEGER'
    assert order_id.description == 'This is a unique identifier for an order'


def test_tests_attach_to_columns(loaded: tuple[Graph, dbt.DbtLoad]) -> None:
    graph, _ = loaded
    tests = [n for n in graph.nodes.values() if n.kind == 'test']
    assert len(tests) >= 20
    unique = next(n for n in tests if n.name == 'unique_orders_order_id')
    assert unique.attrs['test'] == 'unique'
    assert [e.target for e in graph.out_edges(unique.id, 'tests')] == ['model.jaffle_shop.orders#order_id']
    relationship = next(n for n in tests if n.attrs.get('test') == 'relationships' and 'orders' in n.name)
    targets = {e.target: e.attrs.get('role') for e in graph.out_edges(relationship.id, 'tests')}
    assert targets == {
        'model.jaffle_shop.orders#customer_id': None,
        'model.jaffle_shop.customers#customer_id': 'relationship target',
    }


def test_a_source_s_relationships_test_tests_its_own_column(tmp_path: Path) -> None:
    """dbt attaches a source's test to no node and lists both tables it reads, in no order: the
    tested table is the one its ``model`` argument reads, and only the other is the target."""

    def source(name: str) -> dict[str, Any]:
        return {
            'unique_id': f'source.shop.raw.{name}',
            'resource_type': 'source',
            'name': name,
            'source_name': 'raw',
            'package_name': 'shop',
            'relation_name': f'"db"."raw"."{name}"',
            'columns': {'id': {'name': 'id'}},
        }

    test = {
        'unique_id': 'test.shop.source_relationships_raw_y_id__id__source_raw_x_.af77a48282',
        'resource_type': 'test',
        'name': 'source_relationships_raw_y_id__id__source_raw_x_',
        'package_name': 'shop',
        'attached_node': None,
        'column_name': 'id',
        'depends_on': {'nodes': ['source.shop.raw.x', 'source.shop.raw.y']},
        'test_metadata': {
            'name': 'relationships',
            'kwargs': {
                'to': "source('raw', 'x')",
                'field': 'id',
                'column_name': 'id',
                'model': "{{ get_where_subquery(source('raw', 'y')) }}",
            },
        },
        'config': {'severity': 'ERROR'},
    }
    (tmp_path / 'target').mkdir()
    (tmp_path / 'target' / 'manifest.json').write_text(
        json.dumps(
            {
                'metadata': {'adapter_type': 'duckdb'},
                'nodes': {test['unique_id']: test},
                'sources': {f'source.shop.raw.{n}': source(n) for n in ('x', 'y')},
            }
        )
    )
    (tmp_path / 'dbt_project.yml').write_text('name: shop\n')
    graph = Graph()
    dbt.load(dbt.find_projects(tmp_path)[0], graph, dialect=None)
    edges = {e.target: e.attrs.get('role') for e in graph.out_edges(str(test['unique_id']), 'tests')}
    assert edges == {'source.shop.raw.y#id': None, 'source.shop.raw.x#id': 'relationship target'}


def test_a_test_records_what_decides_whether_passing_it_proves_its_claim(tmp_path: Path) -> None:
    """dbt's own ``unique`` test (its macro ``macro.dbt.test_unique``, in no other namespace) that
    counts its failing rows (``fail_calc: count(*)``) and fetches at least one proves the column
    unique. A test of another package, one whose macro the project or a package replaces, one that
    counts its failures as something else and one that fetches none can pass on any rows."""
    from konstruct.semantics.ontology import unique_tested

    def test(name: str, namespace: str | None, macro: str, **config: Any) -> dict[str, Any]:
        return {
            'unique_id': f'test.shop.{name}',
            'resource_type': 'test',
            'name': name,
            'package_name': 'shop',
            'attached_node': 'model.shop.m',
            'column_name': 'k',
            'depends_on': {'macros': [macro, 'macro.dbt.get_where_subquery'], 'nodes': ['model.shop.m']},
            'test_metadata': {'name': 'unique', 'namespace': namespace, 'kwargs': {'column_name': 'k'}},
            'config': {
                'severity': 'ERROR',
                'error_if': '!= 0',
                'fail_calc': 'count(*)',
                'limit': None,
                **config,
            },
        }

    tests = [
        test('own', None, 'macro.dbt.test_unique'),
        test('fetched', 'dbt', 'macro.dbt.test_unique', limit=1, fail_calc='COUNT( * )'),
        test('lax', 'lax', 'macro.lax.test_unique'),
        test('replaced', None, 'macro.shop.test_unique'),
        test('counted', None, 'macro.dbt.test_unique', fail_calc='0'),
        test('unfetched', None, 'macro.dbt.test_unique', limit=0),
    ]
    model = {
        'unique_id': 'model.shop.m',
        'resource_type': 'model',
        'name': 'm',
        'package_name': 'shop',
        'relation_name': '"db"."main"."m"',
        'columns': {'k': {'name': 'k'}},
    }
    (tmp_path / 'target').mkdir()
    (tmp_path / 'target' / 'manifest.json').write_text(
        json.dumps(
            {
                'metadata': {'adapter_type': 'duckdb'},
                'nodes': {'model.shop.m': model, **{t['unique_id']: t for t in tests}},
            }
        )
    )
    (tmp_path / 'dbt_project.yml').write_text('name: shop\n')
    graph = Graph()
    dbt.load(dbt.find_projects(tmp_path)[0], graph, dialect=None)
    recorded = {
        t['name']: {
            k: v
            for k, v in graph.nodes[t['unique_id']].attrs.items()
            if k not in ('test', 'severity', 'column')
        }
        for t in tests
    }
    assert recorded == {
        'own': {},
        'fetched': {'limit': 1},
        'lax': {'namespace': 'lax', 'test_macro': 'macro.lax.test_unique'},
        'replaced': {'test_macro': 'macro.shop.test_unique'},
        'counted': {'fail_calc': '0'},
        'unfetched': {'limit': 0},
    }
    proven = {t['name'] for t in tests if unique_tested(graph, graph.nodes[t['unique_id']])}
    assert proven == {'own', 'fetched'}


def test_macros_that_change_how_models_are_built_are_recorded(tmp_path: Path) -> None:
    """A macro of the project or an installed package that replaces how dbt creates a view or a
    table (``*create_view_as``, ``*create_table_as``, ``get_create_view_as_sql``,
    ``get_create_table_as_sql``) or a view or table materialization can write other rows than a
    model's query makes. dbt's own and an adapter's macros, which no package installs, do not."""

    def macro(package: str, name: str) -> tuple[str, dict[str, Any]]:
        unique_id = f'macro.{package}.{name}'
        return unique_id, {
            'unique_id': unique_id,
            'name': name,
            'package_name': package,
            'original_file_path': f'macros/{name}.sql',
        }

    macros = dict(
        macro(package, name)
        for package, name in (
            ('shop', 'duckdb__create_view_as'),
            ('shop', 'cents_to_dollars'),
            ('dbt', 'get_create_view_as_sql'),
            ('dbt', 'materialization_view_default'),
            ('dbt_duckdb', 'duckdb__create_table_as'),
            ('rebuilt', 'materialization_table_default'),
            ('rebuilt', 'get_create_table_as_sql'),
            ('elsewhere', 'default__create_table_as'),
        )
    )
    (tmp_path / 'dbt_packages' / 'rebuilt').mkdir(parents=True)
    (tmp_path / 'target').mkdir()
    (tmp_path / 'target' / 'manifest.json').write_text(
        json.dumps({'metadata': {'adapter_type': 'duckdb'}, 'nodes': {}, 'macros': macros})
    )
    (tmp_path / 'dbt_project.yml').write_text('name: shop\n')
    graph = Graph()
    dbt.load(dbt.find_projects(tmp_path)[0], graph, dialect=None)
    assert graph.meta['dbt_build_macros'] == {
        'shop': [
            'macro.shop.duckdb__create_view_as',
            'macro.rebuilt.materialization_table_default',
            'macro.rebuilt.get_create_table_as_sql',
        ]
    }


def test_exposures(loaded: tuple[Graph, dbt.DbtLoad]) -> None:
    graph, _ = loaded
    exposure = graph.nodes['exposure.jaffle_shop.customer_dashboard']
    assert exposure.attrs == {
        'type': 'dashboard',
        'label': 'Customer dashboard',
        'maturity': 'medium',
        'owner': 'Analytics',
    }
    assert {e.source for e in graph.in_edges(exposure.id, 'feeds')} == {
        'model.jaffle_shop.customers',
        'model.jaffle_shop.orders',
    }


@pytest.mark.parametrize(
    ('selectors', 'excludes', 'expected'),
    [
        (['staging'], [], {'stg_customers', 'stg_orders', 'stg_payments'}),
        (['customers', 'orders'], [], {'customers', 'orders'}),
        (['+orders'], [], {'orders', 'stg_orders', 'stg_payments', 'raw_orders', 'raw_payments'}),
        (['1+orders'], [], {'orders', 'stg_orders', 'stg_payments'}),
        (['stg_payments+'], [], {'stg_payments', 'orders', 'customers', 'finance_orders'}),
        (['path:models/staging'], [], {'stg_customers', 'stg_orders', 'stg_payments'}),
        (['models/staging/stg_orders.sql'], [], {'stg_orders'}),
        (['resource_type:seed'], [], {'raw_customers', 'raw_orders', 'raw_payments'}),
        (['stg_*'], ['stg_orders'], {'stg_customers', 'stg_payments'}),
        (['jaffle_shop.staging.stg_orders'], [], {'stg_orders'}),
        (['staging,stg_orders+'], [], {'stg_orders'}),
        (['config.materialized:view'], [], {'stg_customers', 'stg_orders', 'stg_payments'}),
        (['tag:nightly'], [], set()),
    ],
)
def test_select_nodes(
    loaded: tuple[Graph, dbt.DbtLoad], selectors: list[str], excludes: list[str], expected: set[str]
) -> None:
    graph, _ = loaded
    assert {n.name for n in dbt.select_nodes(graph, selectors, excludes)} == expected


def test_selectors_match_as_every_node_compared_would(loaded: tuple[Graph, dbt.DbtLoad]) -> None:
    """The index of what selectors name finds the nodes that comparing each node with the selector
    finds, for parts of names, paths and fqns, any case and wildcards."""
    graph, _ = loaded
    graph.nodes['model.jaffle_shop.orders'].attrs['tags'] = ['Nightly', 'finance']
    graph.changed()
    nodes = [
        n for n in graph.nodes.values() if 'dbt' in n.origins and n.kind in ('model', 'seed', 'snapshot')
    ]
    values = [
        'orders', 'ORDERS', 'stg', 'stg_*', 'staging', 'jaffle_shop', 'jaffle_shop.staging',
        'jaffle_shop.staging.stg_orders', 'staging.stg_orders', 'models', 'models/', 'models/sta',
        'models/staging', 'staging/stg_orders.sql', 'stg_orders.sql', 'seeds/raw_orders.csv', 'mod',
        'stg_orders', 's?g_orders', '[sr]*', 'nightly', 'Nightly', 'night*', 'finance', 'seed', 'model',
        'view', 'table', '', '/', 'models/staging/', 'jaffle_shop.*',
    ]  # fmt: skip
    methods = ['default', 'fqn', 'tag', 'path', 'resource_type', 'package', 'config.materialized', 'other']
    for method in methods:
        for value in values:
            selector = value if method == 'default' else f'{method}:{value}'
            expected = {n.id for n in nodes if dbt._matches(method, value, n)}
            assert {n.id for n in dbt.select_nodes(graph, [selector], [])} == expected, selector


def test_selection_sees_nodes_added_after_it(loaded: tuple[Graph, dbt.DbtLoad]) -> None:
    graph, _ = loaded
    assert dbt.select_nodes(graph, ['late'], []) == []
    graph.add_node(Node(id='model.jaffle_shop.late', kind='model', name='late', origins=['dbt']))
    assert [n.id for n in dbt.select_nodes(graph, ['late'], [])] == ['model.jaffle_shop.late']


def test_selection_sees_a_path_given_in_place_after_it() -> None:
    """A build sets a node's path where it had none (a SQL file that writes it), without adding
    a node: selectors by path match it from then on."""
    graph = Graph()
    late = graph.add_node(Node('model.shop.late', 'model', 'late', origins=['dbt']))
    graph.add_node(Node('model.shop.early', 'model', 'early', origins=['dbt'], path='models/early.sql'))
    assert [n.id for n in dbt.select_nodes(graph, ['path:models'], [])] == ['model.shop.early']
    late.path = 'models/late.sql'
    assert sorted(n.id for n in dbt.select_nodes(graph, ['path:models'], [])) == [
        'model.shop.early',
        'model.shop.late',
    ]
    assert [n.id for n in dbt.select_nodes(graph, ['models/late.sql'], [])] == ['model.shop.late']


def test_select_nothing_means_everything(loaded: tuple[Graph, dbt.DbtLoad]) -> None:
    graph, _ = loaded
    assert len(dbt.select_nodes(graph, [], [])) == 9


def test_stale_manifest_is_regenerated(jaffle: Path, dbt_on_path: None) -> None:
    project = dbt.find_projects(jaffle)[0]
    assert dbt.artefacts_stale(project)
    dbt.ensure_artefacts(project, run_dbt=True, graph=Graph())
    assert not dbt.artefacts_stale(project)
    model = project.root / 'models' / 'staging' / 'stg_orders.sql'
    later = project.manifest_path.stat().st_mtime + 0.5
    os.utime(model, (later, later))
    assert dbt.artefacts_stale(project)
    dbt.ensure_artefacts(project, run_dbt=True, graph=Graph())
    assert not dbt.artefacts_stale(project)


def test_a_deleted_or_moved_model_makes_the_manifest_stale(tmp_path: Path) -> None:
    """Deleting or moving a file leaves no file newer than the manifest, but the manifest names a
    file that is gone; a file dbt never reads (an editor's swap file) changes nothing."""
    (tmp_path / 'dbt_project.yml').write_text('name: shop\n')
    models = tmp_path / 'models' / 'staging'
    models.mkdir(parents=True)
    (models / 'a.sql').write_text('select 1 as x')
    project = dbt.find_projects(tmp_path)[0]
    project.manifest_path.parent.mkdir()
    node = {'package_name': 'shop', 'original_file_path': 'models/staging/a.sql'}
    package = {'package_name': 'dbt_utils', 'original_file_path': 'macros/gone.sql'}
    project.manifest_path.write_text(json.dumps({'nodes': {'model.shop.a': node, 'macro.x': package}}))
    # Compiled after the files it read were last written, and before anything below happens.
    past = project.manifest_path.stat().st_mtime - 60
    for path in (tmp_path / 'dbt_project.yml', models / 'a.sql'):
        os.utime(path, (past - 10, past - 10))
    os.utime(project.manifest_path, (past, past))
    assert not dbt.artefacts_stale(project)
    (models / '.a.sql.swp').write_text('swap')
    (tmp_path / 'models' / '.DS_Store').write_text('')
    assert not dbt.artefacts_stale(project)
    (models / 'a.sql').rename(tmp_path / 'models' / 'a.sql')
    assert dbt.artefacts_stale(project)


def test_the_vars_record_is_the_manifests_and_kept_in_the_users_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The vars Konstruct ran dbt with are recorded in the user's private cache, by the manifest's
    path and the invocation of dbt that wrote it: a manifest dbt wrote since is read as made with
    none, and a record that is a link, or that someone else can write, is not read."""
    for variable in ('CI', 'GITHUB_ACTIONS'):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv('XDG_CACHE_HOME', str(tmp_path / 'cache'))
    (tmp_path / 'dbt_project.yml').write_text('name: shop\n')
    project = dbt.find_projects(tmp_path)[0]
    project.manifest_path.parent.mkdir()
    project.manifest_path.write_text('{"metadata": {"dbt_version": "1.12.7", "invocation_id": "a-1"}}')
    assert dbt.invocation(project.manifest_path) == 'a-1'
    assert dbt.made_with(project) == {}
    dbt.record_vars(project, {'claims_enabled': True})
    assert dbt.made_with(project) == {'claims_enabled': True}
    [record] = (tmp_path / 'cache' / 'konstruct' / dbt.VARS_CACHE).iterdir()
    assert json.loads(record.read_text())['invocation_id'] == 'a-1'
    # Nothing is written into the project.
    assert sorted(p.name for p in tmp_path.iterdir()) == ['cache', 'dbt_project.yml', 'target']
    record.chmod(0o666)
    assert dbt.made_with(project) == {}
    record.chmod(0o600)
    record.rename(tmp_path / 'record.json')
    record.symlink_to(tmp_path / 'record.json')
    assert dbt.made_with(project) == {}
    record.unlink()
    (tmp_path / 'record.json').rename(record)
    assert dbt.made_with(project) == {'claims_enabled': True}
    # dbt run since, by hand: the manifest's vars are not known, so read as none.
    project.manifest_path.write_text('{"metadata": {"invocation_id": "b-2"}}')
    assert dbt.made_with(project) == {}
    # A run without vars leaves no record.
    dbt.record_vars(project, {})
    assert not record.exists()
    # In CI there is no cache, so nothing is recorded.
    monkeypatch.setenv('CI', 'true')
    dbt.record_vars(project, {'claims_enabled': True})
    assert dbt.made_with(project) == {} and not record.exists()
    assert not dbt.same_vars({'a': 1}, {'a': True}) and dbt.same_vars({'a': 1, 'b': 2}, {'b': 2, 'a': 1})


def test_the_vars_record_is_private_whatever_the_umask(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A umask that lets the group write (002, common where users have their own group) does not
    make the record one :func:`made_with` refuses, which would run dbt again on every build; nor
    does a record left writable by others before stay so once it is written again."""
    for variable in ('CI', 'GITHUB_ACTIONS'):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv('XDG_CACHE_HOME', str(tmp_path / 'cache'))
    (tmp_path / 'dbt_project.yml').write_text('name: shop\n')
    project = dbt.find_projects(tmp_path)[0]
    project.manifest_path.parent.mkdir()
    project.manifest_path.write_text('{"metadata": {"invocation_id": "a-1"}}')
    before = os.umask(0o002)
    try:
        dbt.record_vars(project, {'claims_enabled': True})
        assert dbt.made_with(project) == {'claims_enabled': True}
        [record] = (tmp_path / 'cache' / 'konstruct' / dbt.VARS_CACHE).iterdir()
        assert record.stat().st_mode & 0o777 == 0o600
        record.chmod(0o664)
        dbt.record_vars(project, {'claims_enabled': False})
        assert record.stat().st_mode & 0o777 == 0o600
        assert dbt.made_with(project) == {'claims_enabled': False}
    finally:
        os.umask(before)


def test_a_manifest_made_with_other_vars_is_a_warning_without_dbt_on_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / 'dbt_project.yml').write_text('name: shop\n')
    project = dbt.find_projects(tmp_path)[0]
    project.manifest_path.parent.mkdir()
    project.manifest_path.write_text('{}')
    monkeypatch.setenv('PATH', str(tmp_path))
    graph = Graph()
    assert dbt.ensure_artefacts(project, run_dbt=True, graph=graph) == 'artefacts up to date'
    note = dbt.ensure_artefacts(project, run_dbt=True, graph=graph, vars={'a': 1})
    assert note == 'manifest was made with other vars and dbt is not on PATH'
    [warning] = graph.warnings
    assert 'was not made with the vars this build is given' in warning and 'dbt is not on PATH' in warning


def test_missing_manifest_without_dbt_is_a_warning(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / 'dbt_project.yml').write_text('name: nothing\n')
    project = dbt.find_projects(tmp_path)[0]
    graph = Graph()
    dbt.ensure_artefacts(project, run_dbt=False, graph=graph)
    assert 'running dbt is disabled' in graph.warnings[0]
    monkeypatch.setenv('PATH', str(tmp_path))
    graph = Graph()
    dbt.ensure_artefacts(project, run_dbt=True, graph=graph)
    assert 'dbt is not on PATH' in graph.warnings[0]
    # With no manifest the models are read from their files: here there are none.
    loaded = dbt.load(project, graph, dialect=None)
    assert loaded is not None and loaded.models == []


@pytest.mark.parametrize(
    ('given', 'enabled'),
    # What dbt 1.12.7 enables (`dbt ls --resource-type model --vars ...`) for each.
    [
        ({}, ['plain']),
        ({'doms': ['eu'], 'cfg': {'en': True}}, ['by_map', 'eu_orders', 'plain']),
        ({'doms': ['us'], 'cfg': {'en': False}}, ['plain']),
        ({'doms': 'eu', 'cfg': {'other': 1}}, ['eu_orders', 'plain']),
    ],
)
def test_an_enabled_setting_reads_list_and_mapping_vars_as_dbt_does(
    tmp_path: Path, given: dict[str, Any], enabled: list[str]
) -> None:
    """An ``enabled`` in dbt_project.yml or a model's YAML is rendered with every var, as dbt
    renders it, not only those that are text, a number or a boolean."""
    (tmp_path / 'dbt_project.yml').write_text(
        "name: shop\nmodels:\n  shop:\n    by_list:\n      +enabled: \"{{ 'eu' in var('doms', []) }}\"\n"
    )
    models = tmp_path / 'models'
    (models / 'by_list').mkdir(parents=True)
    for name in ('by_list/eu_orders', 'by_map', 'plain'):
        (models / f'{name}.sql').write_text('select 1 as id')
    (models / 'schema.yml').write_text(
        "models:\n  - name: by_map\n    config:\n      enabled: \"{{ var('cfg', {}).get('en', false) }}\"\n"
    )
    project = dbt.find_projects(tmp_path)[0]
    loaded = dbt.load(project, Graph(), dialect=None, vars=given)
    assert loaded is not None
    assert sorted(m.node_id.rsplit('.', 1)[1] for m in loaded.models) == enabled


def test_models_dbt_disables_are_left_out_without_a_manifest(tmp_path: Path) -> None:
    # A package such as Fivetran's ships two versions of each model and enables one by a var, and a
    # project can turn a folder off in dbt_project.yml; dbt leaves a disabled model out of the
    # manifest, so a build from the files alone must too.
    (tmp_path / 'dbt_project.yml').write_text(
        'name: shop\n'
        'vars:\n  use_returns: false\n  api: rest\n'
        'models:\n  shop:\n    legacy:\n      +enabled: false\n'
    )
    models = tmp_path / 'models'
    (models / 'legacy').mkdir(parents=True)
    files = {
        'orders': 'select 1 as id',
        'off': "{{ config(enabled=false, materialized='table') }}\nselect 1 as id",
        'returns': "{{ config(enabled=var('use_returns', true)) }}\nselect 1 as id",
        'rest_orders': "{{ config(enabled=var('api', 'graphql') == 'rest') }}\nselect 1 as id",
        'gql_orders': "{{ config(enabled=var('api', 'rest') == var('api_override', 'graphql')) }}\nselect 1 as id",
        'both': "{{ config(enabled=(var('use_returns', true) or var('api') in ['rest'])) }}\nselect 1 as id",
        'unknown': "{{ config(enabled=fivetran_utils.enabled_vars(['x'])) }}\nselect 1 as id",
        # Jinja that is not Python (`~`) beside enabled, and a macro that returns a boolean.
        'prefixed': "{{ config(enabled=var('use_returns', true), schema=var('prefix', 'x') ~ '_dq') }}\nselect 1",
        'flagged': "{{ config(\n  enabled = shop.flag('use_returns') and flag('api_on', true)\n) }}\nselect 1",
        'legacy/old_orders': 'select 1 as id',
        'legacy/kept': '{{ config(enabled=True) }}\nselect 1 as id',
        'hidden': 'select 1 as id',
    }
    for name, sql in files.items():
        (models / f'{name}.sql').write_text(sql)
    (models / 'schema.yml').write_text('models:\n  - name: hidden\n    config:\n      enabled: false\n')
    (tmp_path / 'macros').mkdir()
    (tmp_path / 'macros' / 'flag.sql').write_text(
        '{% macro flag(name, default=false) %}{% do return(var(name, default)) %}{% endmacro %}'
    )
    project = dbt.find_projects(tmp_path)[0]
    loaded = dbt.load(project, Graph(), dialect=None)
    assert loaded is not None
    # A config() Konstruct cannot evaluate (a package's macro) leaves the model in, as before.
    assert sorted(m.node_id for m in loaded.models) == [
        'model.shop.both',
        'model.shop.kept',
        'model.shop.orders',
        'model.shop.rest_orders',
        'model.shop.unknown',
    ]


def test_an_enabled_config_konstruct_cannot_evaluate_keeps_the_model_and_says_so(tmp_path: Path) -> None:
    """dbt decides from what Konstruct may not know: a macro of a package that is not installed, a
    name nothing defines, a var or env_var with no default, or the adapter. Such a model is kept,
    and the warning names it, rather than dropped on a guess. A config() dbt never runs, in a
    comment or a raw block, gives nothing, and one inside a block may not run either."""
    (tmp_path / 'dbt_project.yml').write_text(
        "name: shop\nvars:\n  api: rest\n  feature_on: \"{{ env_var('FEATURE', 'true') }}\"\n"
    )
    models = tmp_path / 'models'
    models.mkdir()
    files = {
        'unknown_macro': '{{ config(enabled=missing_pkg.is_on() == true) }}\nselect 1 as id',
        'unknown_name': '{{ config(enabled=some_flag == true) }}\nselect 1 as id',
        'var_no_default': "{{ config(enabled=var('missing_var') == 'x') }}\nselect 1 as id",
        'env_no_default': "{{ config(enabled=env_var('KONSTRUCT_TEST_UNSET') == 'true') }}\nselect 1 as id",
        'target_type': "{{ config(enabled=target.type == 'duckdb') }}\nselect 1 as id",
        'adapter_type': "{{ config(enabled=adapter.type() == 'duckdb') }}\nselect 1 as id",
        'in_a_block': "{% if target.name == 'dev' %}{{ config(enabled=false) }}{% endif %}\nselect 1 as id",
        'templated_var': "{{ config(enabled=var('feature_on', false)) }}\nselect 1 as id",
        'broken': '{{ config(enabled=) }}\nselect 1 as id',
        'jinja_comment': '{# {{ config(enabled=false) }} #}\nselect 1 as id',
        'raw_block': '{% raw %}{{ config(enabled=false) }}{% endraw %}\nselect 1 as id',
        # What Konstruct knows still decides: a default, a project var, and a SQL comment, whose
        # Jinja dbt renders.
        'env_default': "{{ config(enabled=env_var('KONSTRUCT_TEST_UNSET', 'false') == 'true') }}\nselect 1",
        'graphql': "{{ config(enabled=var('api') == 'graphql') }}\nselect 1 as id",
        'sql_comment': '-- {{ config(enabled=false) }}\nselect 1 as id',
    }
    for name, sql in files.items():
        (models / f'{name}.sql').write_text(sql)
    graph = Graph()
    loaded = dbt.load(dbt.find_projects(tmp_path)[0], graph, dialect=None)
    assert loaded is not None
    unsure = [
        'adapter_type',
        'broken',
        'env_no_default',
        'in_a_block',
        'target_type',
        'templated_var',
        'unknown_macro',
        'unknown_name',
        'var_no_default',
    ]
    assert sorted(m.node_id.split('.')[-1] for m in loaded.models) == sorted(
        [*unsure, 'jinja_comment', 'raw_block']
    )
    (warning,) = [w for w in graph.warnings if 'dbt enables' in w]
    assert warning == (
        f'dbt: shop: whether dbt enables {len(unsure)} models depends on what Konstruct does not know '
        '(a macro or name nothing defines, a var or env_var without a default, the adapter, a '
        f'block around config(), or Jinja that does not close), so they are kept: {", ".join(unsure)}'
    )
    # Ten are named, so a package whose every model asks a macro that is not installed is one line.
    many = [f'm{n:02}' for n in range(12)]
    assert dbt.unsure_enabled(many).endswith(
        'so they are kept: m00, m01, m02, m03, m04, m05, m06, m07, m08, m09 and 2 more'
    )
    one = dbt.unsure_enabled(['m'])
    assert one.startswith('whether dbt enables 1 model depends') and one.endswith('so it is kept: m')


# A hand-written manifest covers what jaffle_shop does not: sources, uncompiled SQL and packages.


def _manifest() -> dict[str, Any]:
    def model(name: str, raw: str, deps: list[str], **extra: Any) -> dict[str, Any]:
        return {
            'unique_id': f'model.shop.{name}',
            'resource_type': 'model',
            'name': name,
            'alias': name,
            'package_name': 'shop',
            'database': 'warehouse',
            'schema': 'analytics',
            'relation_name': f'"warehouse"."analytics"."{name}"',
            'original_file_path': f'models/{name}.sql',
            'fqn': ['shop', name],
            'raw_code': raw,
            'language': 'sql',
            'depends_on': {'nodes': deps, 'macros': []},
            'config': {'materialized': 'view'},
            'tags': ['nightly'],
            'columns': {},
            **extra,
        }

    return {
        'metadata': {'adapter_type': 'postgres', 'invocation_id': 'abc'},
        'nodes': {
            'model.shop.stg_events': model(
                'stg_events',
                "select id, {{ dbt_utils.star(x) }} kind from {{ source('app', 'events') }} {% if is_incremental() %}where 1=1{% endif %}",
                ['source.shop.app.events'],
                columns={'id': {'name': 'id', 'description': 'Event id', 'data_type': 'bigint'}},
            ),
            'model.shop.daily': model(
                'daily',
                "select kind, count(*) as n from {{ ref('stg_events') }} group by 1",
                ['model.shop.stg_events'],
            ),
            'model.shop.py_model': {
                **model('py_model', 'def model(dbt, session): ...', []),
                'language': 'python',
            },
        },
        'sources': {
            'source.shop.app.events': {
                'unique_id': 'source.shop.app.events',
                'resource_type': 'source',
                'name': 'events',
                'identifier': 'raw_events',
                'source_name': 'app',
                'package_name': 'shop',
                'database': 'warehouse',
                'schema': 'app',
                'relation_name': '"warehouse"."app"."raw_events"',
                'description': '',
                'source_description': 'Application database',
                'columns': {'id': {'name': 'id', 'description': '', 'data_type': None}},
            }
        },
        'exposures': {},
    }


def test_uncompiled_manifest_renders_refs_and_sources(tmp_path: Path) -> None:
    (tmp_path / 'dbt_project.yml').write_text('name: shop\n')
    (tmp_path / 'target').mkdir()
    (tmp_path / 'target' / 'manifest.json').write_text(json.dumps(_manifest()))
    project = dbt.find_projects(tmp_path)[0]
    graph = Graph()
    result = dbt.load(project, graph, dialect=None)
    assert result is not None
    assert result.dialect == 'postgres'
    by_id = {m.node_id: m for m in result.models}
    assert set(by_id) == {'model.shop.stg_events', 'model.shop.daily'}
    stg = by_id['model.shop.stg_events']
    assert not stg.compiled
    assert '"warehouse"."app"."raw_events"' in stg.sql
    assert 'is_incremental' not in stg.sql
    assert '"warehouse"."analytics"."stg_events"' in by_id['model.shop.daily'].sql
    source = graph.nodes['source.shop.app.events']
    assert source.name == 'raw_events'
    assert source.relation == 'warehouse.app.raw_events'
    assert source.description == 'Application database'
    column = graph.column('model.shop.stg_events', 'id')
    assert column is not None and column.description == 'Event id' and column.data_type == 'bigint'
    assert not result.has_catalog
    assert result.counts == {'model': 3, 'seed': 0, 'snapshot': 0, 'test': 0, 'source': 1, 'exposure': 0}


def test_an_uncompiled_model_renders_the_macros_of_the_project_s_macro_paths(tmp_path: Path) -> None:
    """dbt reads macros from the folders ``macro-paths`` names, whatever they are called, and only
    from those: a macro in ``jinja/`` renders, one left in ``macros/`` does not."""
    (tmp_path / 'dbt_project.yml').write_text('name: shop\nmacro-paths: [jinja]\n')
    (tmp_path / 'jinja').mkdir()
    (tmp_path / 'jinja' / 'keep.sql').write_text(
        '{% macro latest_only(col) %}qualify row_number() over (partition by {{ col }}) = 1{% endmacro %}'
    )
    (tmp_path / 'macros').mkdir()
    (tmp_path / 'macros' / 'old.sql').write_text('{% macro stale() %}where false{% endmacro %}')
    manifest = _manifest()
    manifest['nodes']['model.shop.daily']['raw_code'] = (
        "select kind from {{ ref('stg_events') }} {{ latest_only('kind') }} {{ stale() }}"
    )
    (tmp_path / 'target').mkdir()
    (tmp_path / 'target' / 'manifest.json').write_text(json.dumps(manifest))
    result = dbt.load(dbt.find_projects(tmp_path)[0], Graph(), dialect=None)
    assert result is not None
    daily = next(m for m in result.models if m.node_id == 'model.shop.daily')
    assert daily.sql is not None
    assert 'qualify row_number() over (partition by kind) = 1' in daily.sql
    assert 'where false' not in daily.sql


def test_render_refs_with_packages_and_versions() -> None:
    manifest = _manifest()
    sql = (
        "select * from {{ ref('shop', 'daily') }} join {{ ref('stg_events', v=2) }} join {{ ref('unknown') }}"
    )
    rendered = dbt.render_refs(sql, manifest)
    assert rendered == (
        'select * from "warehouse"."analytics"."daily" join "warehouse"."analytics"."stg_events" join unknown'
    )


def test_parse_relation_name() -> None:
    assert dbt.parse_relation_name('"DB"."Sch"."T"', 'snowflake') == 'db.sch.t'
    assert dbt.parse_relation_name('`proj`.`ds`.`t`', 'bigquery') == 'proj.ds.t'
    assert dbt.parse_relation_name(None, None) is None


MALFORMED = [
    {'tags': None},
    {'tags': [1]},
    {'tags': [None, 'nightly']},
    {'tags': 'nightly'},
    {'fqn': [None]},
    {'fqn': None},
    {'fqn': ['big', None, 'odd']},
    {'fqn': [['big'], 'odd']},
    {'materialized': ['table']},
    {'materialized': {'kind': 'table'}},
    {'package': ['big']},
    {'dbt_name': 7},
]


@pytest.mark.parametrize('attrs', MALFORMED)
def test_a_node_with_an_attribute_that_is_not_a_name_is_skipped_by_selectors(attrs: dict[str, Any]) -> None:
    """A manifest can hold anything (``"tags": null``, a number for a tag): what a selector does
    not compare as a name it does not match, and the build does not fail on it."""
    graph = Graph()
    graph.add_node(
        Node('model.big.odd', 'model', 'odd', origins=['dbt'], path='models/odd.sql', attrs=dict(attrs))
    )
    fine = {'tags': ['nightly'], 'fqn': ['big', 'fine'], 'materialized': 'table', 'package': 'big'}
    graph.add_node(
        Node('model.big.fine', 'model', 'fine', origins=['dbt'], path='models/fine.sql', attrs=fine)
    )
    nodes = list(graph.nodes.values())
    for selector in [
        'odd', 'fine', 'big', 'big.odd', 'big.fine', 'fqn:big.*', 'tag:nightly', 'tag:night*', '*',
        'config.materialized:table', 'package:big', 'path:models', 'models/odd.sql', 'resource_type:model',
    ]:  # fmt: skip
        method, _, value = selector.rpartition(':')
        expected = {n.id for n in nodes if dbt._matches(method or 'default', value, n)}
        assert {n.id for n in dbt.select_nodes(graph, [selector], [])} == expected, selector
        assert 'model.big.fine' in expected or selector in ('odd', 'big.odd', 'models/odd.sql'), selector


def test_a_manifest_with_null_tags_builds_and_its_dag_runs_its_models(
    jaffle_with_artefacts: Path, tmp_path: Path
) -> None:
    import shutil

    from konstruct import Project

    jaffle = tmp_path / 'jaffle_shop'
    shutil.copytree(jaffle_with_artefacts, jaffle)
    manifest_path = jaffle / 'target' / 'manifest.json'
    manifest = json.loads(manifest_path.read_text())
    for node in manifest['nodes'].values():
        node['tags'] = None
    manifest_path.write_text(json.dumps(manifest))
    graph = Project(jaffle).build(run_dbt=False, warehouses=False).graph
    staging = [e.target for e in graph.edges if e.kind == 'runs' and e.source.endswith('dbt_run_staging')]
    assert sorted(staging) == [
        'model.jaffle_shop.stg_customers',
        'model.jaffle_shop.stg_orders',
        'model.jaffle_shop.stg_payments',
    ]


def test_select_nodes_ignores_non_dbt_nodes() -> None:
    graph = Graph()
    graph.add_node(Node('table.x', 'table', 'x'))
    assert dbt.select_nodes(graph, [], []) == []


def test_primary_key_constraints(tmp_path: Path) -> None:
    models: dict[str, dict[str, Any]] = {
        'declared': {
            'constraints': [
                {'type': 'not_null', 'columns': ['a']},
                {'type': 'primary_key', 'columns': ['a', 'b']},
            ]
        },
        'on_a_column': {'columns': {'id': {'name': 'ID', 'constraints': [{'type': 'primary_key'}]}}},
        'unique_only': {'columns': {'id': {'constraints': [{'type': 'unique'}]}}},
        'composite': {
            'columns': {c: {'constraints': [{'type': 'primary_key'}]} for c in ('order_id', 'line')},
            'config': {'contract': {'enforced': True}},
        },
    }
    nodes = {
        f'model.p.{name}': {
            'resource_type': 'model',
            'unique_id': f'model.p.{name}',
            'name': name,
            'package_name': 'p',
            'relation_name': f'"db"."main"."{name}"',
            **item,
        }
        for name, item in models.items()
    }
    (tmp_path / 'target').mkdir()
    (tmp_path / 'target' / 'manifest.json').write_text(
        json.dumps({'metadata': {'adapter_type': 'duckdb'}, 'nodes': nodes})
    )
    (tmp_path / 'dbt_project.yml').write_text('name: p\n')
    graph = Graph()
    dbt.load(dbt.find_projects(tmp_path)[0], graph, dialect=None)
    keys = {name: graph.nodes[f'model.p.{name}'].attrs.get('primary_key') for name in models}
    assert keys == {
        'declared': ['a', 'b'],
        'on_a_column': ['ID'],
        'unique_only': None,
        'composite': ['order_id', 'line'],
    }
    assert graph.nodes['model.p.composite'].attrs['primary_key_enforced'] is True
    assert 'primary_key_enforced' not in graph.nodes['model.p.declared'].attrs
    assert graph.nodes['model.p.composite'].attrs['contract_enforced'] is True
    assert 'contract_enforced' not in graph.nodes['model.p.declared'].attrs


def test_dbt_runs_with_its_usage_statistics_off(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / 'dbt_project.yml').write_text('name: nothing\n')
    project = dbt.find_projects(tmp_path)[0]
    seen: list[dict[str, str]] = []

    def run(*args: Any, **kwargs: Any) -> Any:
        seen.append(kwargs['env'])
        raise FileNotFoundError

    monkeypatch.setattr('shutil.which', lambda name: '/bin/dbt')
    monkeypatch.setattr('subprocess.run', run)
    monkeypatch.setenv('DBT_SEND_ANONYMOUS_USAGE_STATS', 'true')
    with pytest.raises(FileNotFoundError):
        dbt.ensure_artefacts(project, run_dbt=True, graph=Graph())
    assert seen[0]['DBT_SEND_ANONYMOUS_USAGE_STATS'] == 'false'
    assert seen[0]['DO_NOT_TRACK'] == '1'


def test_dbt_semantic_layer_metrics_are_read_from_the_manifest() -> None:
    manifest = {
        'semantic_models': {
            'semantic_model.shop.orders': {
                'name': 'orders',
                'original_file_path': 'models/semantic.yml',
                'depends_on': {'nodes': ['model.shop.orders']},
                'measures': [
                    {'name': 'order_total', 'agg': 'sum', 'expr': 'amount'},
                    {'name': 'orders', 'agg': 'count'},
                ],
            }
        },
        'metrics': {
            'metric.shop.revenue': {
                'name': 'revenue',
                'label': 'Revenue',
                'type': 'simple',
                'original_file_path': 'models/semantic.yml',
                'type_params': {
                    'measure': {'name': 'order_total'},
                    'input_measures': [{'name': 'order_total'}],
                },
                'filter': {
                    'where_filters': [{'where_sql_template': "{{ Dimension('order__status') }} = 'done'"}]
                },
            }
        },
    }
    found = dbt.semantic_metrics(manifest, lambda item: item.get('original_file_path'))
    # The measure no metric names is not listed.
    assert found == [
        {
            'name': 'revenue',
            'label': 'Revenue',
            'type': 'simple',
            'agg': 'sum',
            'expr': 'amount',
            'model': 'model.shop.orders',
            'filters': ["{{ Dimension('order__status') }} = 'done'"],
            'path': 'models/semantic.yml',
        },
    ]
    assert dbt.semantic_metrics({}, lambda item: None) == []


def test_yaml_tests_read_every_form_dbt_declares() -> None:
    import yaml

    from konstruct.inputs.dbt import yaml_tests

    data = yaml.safe_load("""
models:
  - name: orders
    data_tests:
      - dbt_utils.unique_combination_of_columns:
          arguments: {combination_of_columns: [order_id, line]}
          config: {severity: warn}
    columns:
      - name: order_id
        tests:
          - unique
          - not_null: {where: "order_id > 0"}
          - name: order_key_present
            test_name: not_null
            severity: error
          - relationships: {name: orders_have_customers, to: "ref('customers')", field: id}
          - 7
          - {}
          - unique: {enabled: false, severity: '', error_if: '>5', config: {severity: error, where: x}}
          - accepted_values: {arguments: {values: [a], where: x > 0, severity: warn, limit: 3}}
          - not_null:
              tags: [t]
              meta: {o: p}
              store_failures: true
              store_failures_as: view
              sql_header: select 1
              database: dbx
              schema: sx
              alias: al
sources:
  - name: raw
    tables:
      - name: payments
        data_tests: [unique_payment]
        columns: [{name: id, data_tests: [unique]}]
seeds: [{name: codes, columns: [{name: code, data_tests: [unique]}]}, not-a-model]
""")
    found = [
        (t.resource, t.owner, t.column, t.label, t.short, t.package, t.kwargs, t.config)
        for t in yaml_tests(data)
    ]
    assert found == [
        (
            'model',
            'orders',
            None,
            'dbt_utils.unique_combination_of_columns',
            'unique_combination_of_columns',
            'dbt_utils',
            {'combination_of_columns': ['order_id', 'line']},
            {'severity': 'warn'},
        ),
        ('model', 'orders', 'order_id', 'unique', 'unique', None, {}, {}),
        ('model', 'orders', 'order_id', 'not_null', 'not_null', None, {}, {'where': 'order_id > 0'}),
        (
            'model',
            'orders',
            'order_id',
            'not_null (order_key_present)',
            'not_null',
            None,
            {},
            {'severity': 'error'},
        ),
        (
            'model',
            'orders',
            'order_id',
            'relationships (orders_have_customers)',
            'relationships',
            None,
            {'to': "ref('customers')", 'field': 'id'},
            {},
        ),
        # Configs beside the arguments are config. One that is false or empty gives way to the
        # test's own config whenever it has one, even a config that does not give it, as in dbt
        # 1.12 (which refuses a test that gives a config both ways otherwise).
        (
            'model',
            'orders',
            'order_id',
            'unique',
            'unique',
            None,
            {},
            {'severity': 'error', 'where': 'x', 'error_if': '>5'},
        ),
        # dbt reads the arguments under ``arguments:`` as if beside them, configs among them.
        (
            'model',
            'orders',
            'order_id',
            'accepted_values',
            'accepted_values',
            None,
            {'values': ['a']},
            {'where': 'x > 0', 'severity': 'warn', 'limit': 3},
        ),
        # Every config dbt allows beside the arguments is config, not an argument.
        (
            'model',
            'orders',
            'order_id',
            'not_null',
            'not_null',
            None,
            {},
            {
                'tags': ['t'],
                'meta': {'o': 'p'},
                'store_failures': True,
                'store_failures_as': 'view',
                'sql_header': 'select 1',
                'database': 'dbx',
                'schema': 'sx',
                'alias': 'al',
            },
        ),
        ('seed', 'codes', 'code', 'unique', 'unique', None, {}, {}),
        ('source', 'raw.payments', None, 'unique_payment', 'unique_payment', None, {}, {}),
        ('source', 'raw.payments', 'id', 'unique', 'unique', None, {}, {}),
    ]
    assert yaml_tests(['not', 'a', 'mapping']) == []


def test_a_model_the_catalog_does_not_list_keeps_its_columns_for_sql_that_reads_it(tmp_path: Path) -> None:
    """A model built after the catalog was generated is in the manifest but not the catalog: its
    documented columns are its SQL's own, and SQL that reads it still has their lineage."""
    from konstruct import Project

    (tmp_path / 'models').mkdir()
    (tmp_path / 'dbt_project.yml').write_text('name: shop\nprofile: shop\n')
    sql = "select id as customer_id, name as customer_name, 'new' as segment from raw.customers"
    (tmp_path / 'models' / 'customers.sql').write_text(sql)
    model = {
        'unique_id': 'model.shop.customers',
        'resource_type': 'model',
        'name': 'customers',
        'alias': 'customers',
        'package_name': 'shop',
        'database': 'wh',
        'schema': 'main',
        'relation_name': '"wh"."main"."customers"',
        'original_file_path': 'models/customers.sql',
        'raw_code': sql,
        'compiled_code': sql,
        'language': 'sql',
        'depends_on': {'nodes': []},
        'columns': {'customer_id': {'name': 'customer_id'}, 'customer_name': {'name': 'customer_name'}},
    }
    (tmp_path / 'target').mkdir()
    (tmp_path / 'target' / 'manifest.json').write_text(
        json.dumps(
            {'metadata': {'adapter_type': 'duckdb'}, 'nodes': {model['unique_id']: model}, 'sources': {}}
        )
    )
    (tmp_path / 'target' / 'catalog.json').write_text(json.dumps({'nodes': {}, 'sources': {}}))
    (tmp_path / 'report.sql').write_text(
        'create table wh.main.report as select c.customer_id, c.segment from wh.main.customers as c'
    )
    graph = Project(tmp_path).build(run_dbt=False, warehouses=False).graph
    assert not [w for w in graph.warnings if 'lineage failed' in w]
    report = next(n for n in graph.relations() if n.name == 'report')
    column = graph.column(report.id, 'customer_id')
    assert column is not None
    assert [e.target for e in graph.out_edges(column.id, 'derived_from')] == [
        'model.shop.customers#customer_id'
    ]


def test_a_var_dbt_would_render_is_not_known(tmp_path: Path) -> None:
    """A var whose value is itself a template is rendered by dbt, with what only dbt has (the
    environment, the target): it is not known here, so var() gives the call's default."""
    from konstruct import Project
    from konstruct.inputs.jinja import project_vars

    (tmp_path / 'models').mkdir()
    (tmp_path / 'dbt_project.yml').write_text(
        "name: shop\nprofile: shop\nvars:\n  start: \"{{ env_var('START_DATE', '2020-01-01') }}\"\n"
        '  dates: ["{% if target.name == \'prod\' %}2021{% endif %}"]\n  rate: 2\n'
    )
    assert project_vars(tmp_path) == {'rate': 2}
    sql = "select id as order_id, amount * {{ var('rate') }} as amount from raw.orders\nwhere ordered_at >= '{{ var('start', '2020-01-01') }}'"
    (tmp_path / 'models' / 'orders.sql').write_text(sql)
    model = {
        'unique_id': 'model.shop.orders',
        'resource_type': 'model',
        'name': 'orders',
        'alias': 'orders',
        'package_name': 'shop',
        'database': 'wh',
        'schema': 'main',
        'relation_name': '"wh"."main"."orders"',
        'original_file_path': 'models/orders.sql',
        'raw_code': sql,
        'language': 'sql',
        'depends_on': {'nodes': []},
        'columns': {},
    }
    (tmp_path / 'target').mkdir()
    (tmp_path / 'target' / 'manifest.json').write_text(
        json.dumps(
            {'metadata': {'adapter_type': 'duckdb'}, 'nodes': {model['unique_id']: model}, 'sources': {}}
        )
    )
    graph = Project(tmp_path).build(run_dbt=False, warehouses=False).graph
    assert not [w for w in graph.warnings if 'lineage failed' in w or 'Invalid expression' in w]
    assert [c.name for c in graph.columns_of('model.shop.orders')] == ['order_id', 'amount']


def test_a_vars_block_under_a_packages_name_is_no_var(tmp_path: Path) -> None:
    """A vars block under a package's name is that package's, not a var named after it. dbt picks
    a var by the package of the model it compiles, and Konstruct renders only the project's own
    models: every macro, a package's too, sees the global vars with the project's block over them."""
    from konstruct.inputs.jinja import Renderer, project_vars

    (tmp_path / 'dbt_project.yml').write_text(
        'name: shop\nvars:\n  rate: 2\n  region: all\n  shop:\n    region: eu\n'
        '  dbt_utils:\n    region: us\n  settings:\n    tax: 0.2\n'
    )
    macros = tmp_path / 'dbt_packages' / 'dbt_utils' / 'macros'
    macros.mkdir(parents=True)
    (macros / 'where.sql').write_text(
        "{% macro region() %}'{{ var('region') }}' as region, {{ var('rate') }} as rate{% endmacro %}"
    )
    (tmp_path / 'macros').mkdir()
    (tmp_path / 'macros' / 'own.sql').write_text(
        "{% macro own_region() %}'{{ var('region') }}'{% endmacro %}"
    )
    assert project_vars(tmp_path, packages={'dbt_utils'}) == {
        'rate': 2,
        'region': 'eu',
        'settings': {'tax': 0.2},
    }
    renderer = Renderer(tmp_path, {'metadata': {'project_name': 'shop'}})
    assert renderer.render(
        "select {{ dbt_utils.region() }}, {{ own_region() }}, '{{ var('dbt_utils', 'none') }}'"
    ) == ("select 'eu' as region, 2 as rate, 'eu', 'none'")


def test_var_takes_its_value_from_dbt_project_yml(tmp_path: Path) -> None:
    from konstruct.inputs.jinja import Renderer, project_vars

    (tmp_path / 'dbt_project.yml').write_text(
        'name: shop\nvars:\n  rate: 2\n  shop:\n    region: eu\n  other_package:\n    region: us\n'
    )
    assert project_vars(tmp_path) == {'rate': 2, 'other_package': {'region': 'us'}, 'region': 'eu'}
    renderer = Renderer(tmp_path, {'metadata': {'project_name': 'shop'}})
    assert renderer.render("select {{ var('rate') }}, '{{ var('region') }}', {{ var('missing', 7) }}") == (
        "select 2, 'eu', 7"
    )
    (tmp_path / 'dbt_project.yml').write_text('vars: [not, a, mapping]\n')
    assert project_vars(tmp_path) == {}
    assert project_vars(tmp_path / 'missing') == {}


def test_vars_given_go_over_the_projects_own_and_reach_every_macro(tmp_path: Path) -> None:
    """dbt's order: the vars given on the command line, then the project's, then the call's
    default. The vars given apply to every package, so a package's macro sees them too."""
    from konstruct.inputs.jinja import Renderer, project_vars

    (tmp_path / 'dbt_project.yml').write_text(
        'name: shop\nvars:\n  rate: 2\n  region: all\n  shop:\n    region: eu\n'
    )
    macros = tmp_path / 'dbt_packages' / 'dbt_utils' / 'macros'
    macros.mkdir(parents=True)
    (macros / 'where.sql').write_text("{% macro region() %}'{{ var('region') }}'{% endmacro %}")
    given = {'region': 'us', 'flag': True}
    assert project_vars(tmp_path, packages={'dbt_utils'}, given=given) == {
        'rate': 2,
        'region': 'us',
        'flag': True,
    }
    renderer = Renderer(tmp_path, {'metadata': {'project_name': 'shop'}}, vars=given)
    assert renderer.render(
        "select {{ dbt_utils.region() }}, {{ var('rate') }}, {{ var('flag') }}, {{ var('other', 7) }}"
    ) == ("select 'us', 2, True, 7")
    # A value given as a template is dbt's to render: neither its text nor the project's value
    # stands in for what dbt renders it to.
    templated = Renderer(tmp_path, {'metadata': {'project_name': 'shop'}}, vars={'region': '{{ 7 * 6 }}'})
    assert templated.render("{{ var('region') }}") not in ('{{ 7 * 6 }}', 'eu', 'all')


_CLAIMS = "{{ config(enabled=var('claims_enabled', false)) }}\n"
_CLAIMS_PROJECT = 'models:\n  shop:\n    claims:\n      +enabled: "{{ var(\'claims_enabled\', false) }}"\n'
_CLAIMS_YAML = (
    'models:\n  - name: claims\n    config:\n      enabled: "{{ var(\'claims_enabled\', false) }}"\n'
)


@pytest.mark.parametrize(
    ('config_call', 'project_yml', 'properties', 'given', 'read'),
    [
        ('', '', '', {}, True),
        ('{{ config(enabled=false) }}\n', '', '', {}, False),
        # In the model's config(): the call's default, the project's var and the vars given.
        (_CLAIMS, '', '', {}, False),
        (_CLAIMS, '', '', {'claims_enabled': True}, True),
        (_CLAIMS, 'vars: {claims_enabled: true}\n', '', {}, True),
        (_CLAIMS, 'vars: {claims_enabled: true}\n', '', {'claims_enabled': False}, False),
        # Through a macro of the project, called by the project's name.
        ("{{ config(enabled=shop.flag('claims_enabled')) }}\n", '', '', {}, False),
        ("{{ config(enabled=shop.flag('claims_enabled')) }}\n", '', '', {'claims_enabled': True}, True),
        # In dbt_project.yml, by the project and the model's folder.
        ('', _CLAIMS_PROJECT, '', {}, False),
        ('', _CLAIMS_PROJECT, '', {'claims_enabled': True}, True),
        # In the model's properties.
        ('', '', _CLAIMS_YAML, {}, False),
        ('', '', _CLAIMS_YAML, {'claims_enabled': True}, True),
        # The model's own config() over the project's.
        (
            '{{ config(enabled=true) }}\n',
            'models:\n  shop:\n    claims:\n      +enabled: false\n',
            '',
            {},
            True,
        ),
        # One that cannot be rendered here leaves the model read.
        ('{{ config(enabled=no_such_macro()) }}\n', '', '', {}, True),
    ],
)
def test_a_model_its_config_disables_is_not_read_from_its_files(
    tmp_path: Path, config_call: str, project_yml: str, properties: str, given: dict[str, Any], read: bool
) -> None:
    """A project without a manifest is read from its files: a model dbt would disable, by its own
    config(), its properties or dbt_project.yml, with the vars given, the project's or the
    default, is not in the manifest, as dbt leaves it out of its own."""
    from konstruct.inputs.dbt_commit import files_manifest

    (tmp_path / 'models' / 'claims').mkdir(parents=True)
    (tmp_path / 'macros').mkdir()
    (tmp_path / 'macros' / 'flag.sql').write_text(
        '{% macro flag(name) %}{{ var(name, false) }}{% endmacro %}'
    )
    (tmp_path / 'dbt_project.yml').write_text('name: shop\nprofile: shop\n' + project_yml)
    (tmp_path / 'models' / 'orders.sql').write_text('select 1 as id')
    (tmp_path / 'models' / 'claims' / 'claims.sql').write_text(
        config_call + 'select id from {{ ref("orders") }}'
    )
    if properties:
        (tmp_path / 'models' / 'claims' / 'claims.yml').write_text(properties)
    project = dbt.read_project(tmp_path)
    assert project is not None
    nodes = files_manifest(project, list, vars=given)['nodes']
    assert sorted(k.rsplit('.', 1)[1] for k in nodes) == (['claims', 'orders'] if read else ['orders'])


_TWO_MODELS = """\
{%- set using_incremental = var('shop__incremental', false) -%}
{{
    config(
        enabled=var('data_model', 'v1') == var('data_model_override', 'v2'),
        materialized='incremental' if using_incremental else 'table',
        partition_by={'field': 'day', 'data_type': 'date'}
            if target.type not in ('spark', 'databricks') else ['day'],
        cluster_by=['id'],
        incremental_strategy='merge' if target.type in ('bigquery', 'spark') else 'delete+insert'
    )
}}
select 1 as id
"""


@pytest.mark.parametrize(('given', 'built'), [({}, False), ({'data_model': 'v2'}, True)])
def test_enabled_is_decided_by_its_own_argument(tmp_path: Path, given: dict[str, Any], built: bool) -> None:
    """dbt enables a model by the value of config()'s ``enabled`` argument: the other arguments,
    which may read the adapter or a name the file sets before the call (as Fivetran's packages
    do, enabling one of two versions of a model by a var), do not make it unknown."""
    from konstruct.inputs.dbt_commit import files_manifest

    (tmp_path / 'models').mkdir()
    (tmp_path / 'dbt_project.yml').write_text('name: shop\nprofile: shop\n')
    (tmp_path / 'models' / 'orders.sql').write_text('select 1 as id')
    (tmp_path / 'models' / 'orders_v2.sql').write_text(_TWO_MODELS)
    project = dbt.read_project(tmp_path)
    assert project is not None
    kept: list[str] = []
    nodes = files_manifest(project, list, unsure=kept, vars=given)['nodes']
    assert sorted(k.rsplit('.', 1)[1] for k in nodes) == (['orders', 'orders_v2'] if built else ['orders'])
    assert kept == []


@pytest.mark.parametrize(
    ('config_call', 'given', 'read', 'unsure'),
    [
        # A var dbt_project.yml sets to a template is dbt's to render: the model is kept, and said
        # to be, unless the var is given.
        (_CLAIMS, {}, True, ['claims']),
        (_CLAIMS, {'claims_enabled': False}, False, []),
        (_CLAIMS, {'claims_enabled': True}, True, []),
        # A var given as a template is dbt's to render too.
        (_CLAIMS, {'claims_enabled': "{{ env_var('CLAIMS') }}"}, True, ['claims']),
        # A macro nothing defines is kept and named, whatever the vars given.
        ('{{ config(enabled=no_such_macro()) }}\n', {'claims_enabled': True}, True, ['claims']),
    ],
)
def test_a_model_whose_enabled_needs_a_var_given_is_kept_without_it(
    tmp_path: Path, config_call: str, given: dict[str, Any], read: bool, unsure: list[str]
) -> None:
    from konstruct.inputs.dbt_commit import files_manifest

    (tmp_path / 'models').mkdir()
    (tmp_path / 'dbt_project.yml').write_text(
        'name: shop\nprofile: shop\nvars:\n  claims_enabled: "{{ env_var(\'CLAIMS\') }}"\n'
    )
    (tmp_path / 'models' / 'orders.sql').write_text('select 1 as id')
    (tmp_path / 'models' / 'claims.sql').write_text(config_call + 'select id from {{ ref("orders") }}')
    project = dbt.read_project(tmp_path)
    assert project is not None
    kept: list[str] = []
    nodes = files_manifest(project, list, unsure=kept, vars=given)['nodes']
    assert sorted(k.rsplit('.', 1)[1] for k in nodes) == (['claims', 'orders'] if read else ['orders'])
    assert kept == unsure


@pytest.mark.parametrize(
    ('config_call', 'read'),
    [
        # A hook is often a string that holds a template: the }} inside it does not end the call,
        # so the call gives no enabled.
        ('{{\n  config(\n    materialized="table",\n    post_hook="{{ no_such_macro() }}"\n  )\n}}\n', True),
        ("{{ config(post_hook='{{ expose(chains = \\'[\"a\"]\\') }}') }}\n", True),
        # An enabled after such a string is the call's own.
        ('{{ config(post_hook="{{ no_such_macro() }}", enabled=false) }}\n', False),
        # A config() in the string of another call, or of a statement, is text, not a call.
        ('{{ config(post_hook="{{ config(enabled=false) }}") }}\n', True),
        ('{% set note = "{{ config(enabled=false) }}" %}\n', True),
    ],
)
def test_a_template_in_a_config_string_does_not_end_the_call(
    tmp_path: Path, config_call: str, read: bool
) -> None:
    """A model whose config() has a hook written as a template, as most of a large project's models
    do, is not one whose enabled Konstruct cannot tell: whether dbt enables it is decided."""
    from konstruct.inputs.dbt_commit import files_manifest

    (tmp_path / 'models').mkdir()
    (tmp_path / 'dbt_project.yml').write_text('name: shop\nprofile: shop\n')
    (tmp_path / 'models' / 'orders.sql').write_text('select 1 as id')
    (tmp_path / 'models' / 'claims.sql').write_text(config_call + 'select id from {{ ref("orders") }}')
    project = dbt.read_project(tmp_path)
    assert project is not None
    kept: list[str] = []
    nodes = files_manifest(project, list, unsure=kept)['nodes']
    assert sorted(k.rsplit('.', 1)[1] for k in nodes) == (['claims', 'orders'] if read else ['orders'])
    assert kept == []


@pytest.mark.parametrize(
    ('jinja', 'expected'),
    [
        # Inside a tag a string is a string, so neither its %} or }} ends the tag nor its {# starts
        # a comment: the config() after it is read (dbt disables both).
        ("{% set s = '%}{#' %}{# real #}\n{{ config(enabled=false) }}\n", 'left out'),
        ("{{ '}}{#' }} {# note #} {{ config(enabled=false) }}\n", 'left out'),
        ('{% set s = "%}{#" %} {{ config(enabled=false) }} {% set t = "#}" %}\n', 'left out'),
        ('{{ config(post_hook="{{ x }}{#", enabled=false) }}{# c #}\n', 'left out'),
        # A tag's opening and closing may carry the + whitespace marker, as they may the -.
        ('{{+ config(enabled=false) }}\n', 'left out'),
        ('{{- config(enabled=false) -}}\n', 'left out'),
        ('{%+ raw %}{{ config(enabled=false) }}{%+ endraw %}\n', 'kept'),
        ('{%+ if false %}{{ config(enabled=false) }}{%+ endif %}\n', 'unsure'),
        # A do or set statement calls config() as an expression does.
        ('{% do config(enabled=false) %}\n', 'left out'),
        ('{%- do config(enabled=false) -%}\n', 'left out'),
        ('{% set x = config(enabled=false) %}\n', 'left out'),
        # A string config() reads that is not a hook is not rendered: what it holds does not matter.
        ("{{ config(materialized='{# x') }}\n{{ config(enabled=false) }}\n", 'left out'),
        # A config() that is part of a larger expression may not run (dbt disables this one).
        ('{{ config(enabled=false) if true else none }}\n', 'unsure'),
        # dbt fails on Jinja that does not close, and on a hook that does not, even in a model
        # it would disable: Konstruct reads no further, keeps the model and says so.
        ('{% if (x %}\n{{ config(enabled=false) }}\n', 'unsure'),
        ('{{ (1 }}\n{{ config(enabled=false) }}\n', 'unsure'),
        ('{{ ) }}\n{{ config(enabled=false) }}\n', 'unsure'),
        ("{{ 'a }}\n{{ config(enabled=false) }}\n", 'unsure'),
        ('{# open\n{{ config(enabled=false) }}\n', 'unsure'),
        ('{% raw %}\n{{ config(enabled=false) }}\n', 'unsure'),
        ('{{ config(enabled=false\n', 'unsure'),
        ('{{ config(post_hook="{{ log(1) }} {# x") }}{# c #}{{ config(enabled=false) }}\n', 'unsure'),
        ('{{ config(post_hook=["{# x"], enabled=false) }}\n', 'unsure'),
    ],
)
def test_a_model_s_jinja_is_read_as_jinja_s_lexer_reads_it(tmp_path: Path, jinja: str, expected: str) -> None:
    """Whether dbt (1.12, with dbt-duckdb) disables a model, read from its config() calls as Jinja
    reads the template: comments, raw blocks, strings and brackets in one pass. Where the template
    or a hook does not close, dbt fails, and Konstruct keeps the model and names it rather than
    keeping it silently."""
    assert _whether_dbt_enables(tmp_path, jinja) == expected


def _whether_dbt_enables(root: Path, jinja: str) -> str:
    """Whether Konstruct reads that dbt enables the model ``claims``, whose SQL starts with
    ``jinja``, in a project read from its files: ``kept``, ``left out``, or ``unsure`` where it
    keeps the model and names it in the warning."""
    from konstruct.inputs.dbt_commit import files_manifest

    (root / 'models').mkdir()
    (root / 'dbt_project.yml').write_text('name: shop\nprofile: shop\n')
    (root / 'models' / 'orders.sql').write_text('select 1 as id')
    (root / 'models' / 'claims.sql').write_text(jinja + 'select id from {{ ref("orders") }}')
    project = dbt.read_project(root)
    assert project is not None
    kept: list[str] = []
    nodes = files_manifest(project, list, unsure=kept)['nodes']
    found = 'unsure' if kept == ['claims'] else 'kept' if 'model.shop.claims' in nodes else 'left out'
    assert found != 'unsure' or 'model.shop.claims' in nodes
    return found


_DISABLES = '{{ config(enabled=false) }}'


@pytest.mark.parametrize(
    ('jinja', 'expected'),
    [
        # A set with a filter and no = opens a block that endset closes, whatever its strings and
        # brackets hold. dbt keeps each of these four; Konstruct read the = and left them out.
        pytest.param(
            "{% set x | replace('=', '') %}a{% endset %}{% if false %}" + _DISABLES + '{% endif %}\n',
            'unsure',
            id='filter string with = (dbt keeps, was left out)',
        ),
        pytest.param(
            '{% set x | default("a=b") %}a{% endset %}{% for i in [] %}' + _DISABLES + '{% endfor %}\n',
            'unsure',
            id='filter string with = in for (dbt keeps, was left out)',
        ),
        pytest.param(
            '{% set x | truncate(length=3) %}abc{% endset %}{% if false %}' + _DISABLES + '{% endif %}\n',
            'unsure',
            id='filter keyword argument (dbt keeps, was left out)',
        ),
        pytest.param(
            '{% set x | default(1 == 1) %}a{% endset %}{% if false %}' + _DISABLES + '{% endif %}\n',
            'unsure',
            id='filter comparison (dbt keeps, was left out)',
        ),
        # A set with = assigns and opens nothing: dbt disables each, as Konstruct did and does.
        pytest.param("{% set x = 'a' %}" + _DISABLES + '\n', 'left out', id='assign (dbt leaves out)'),
        pytest.param('{% set x = 1 == 1 %}' + _DISABLES + '\n', 'left out', id='assign comparison'),
        pytest.param('{% set x, y = 1, 2 %}' + _DISABLES + '\n', 'left out', id='assign tuple'),
        pytest.param('{% set x %}a=b{% endset %}' + _DISABLES + '\n', 'left out', id='block body with ='),
        # An end with no block open fails in dbt; Konstruct kept and named it, and still does.
        pytest.param('{% endif %}' + _DISABLES + '\n', 'unsure', id='endif alone (dbt fails)'),
        pytest.param('{% endset %}' + _DISABLES + '\n', 'unsure', id='endset alone (dbt fails)'),
        pytest.param(
            '{% for i in [1] %}{% endfor %}{% endfor %}' + _DISABLES + '\n',
            'unsure',
            id='endfor extra (dbt fails)',
        ),
    ],
)
def test_a_set_with_a_filter_opens_a_block_by_its_tokens(tmp_path: Path, jinja: str, expected: str) -> None:
    """Whether a ``set`` statement opens a block is read from its tokens, as Jinja parses it: an
    ``=`` outside its strings and brackets assigns, and without one the statement opens a block
    that ``endset`` closes, so a config() after that block is outside it and one inside the block
    after it is inside one. An end with no block open leaves the count of open blocks untrusted:
    the model is kept and named, never read as outside every block."""
    assert _whether_dbt_enables(tmp_path, jinja) == expected


@pytest.mark.parametrize(
    ('jinja', 'expected'),
    [
        # dbt's config() takes one dict in place of keywords, and config.set(name, value) calls it
        # with {name: value}. dbt disables each of these six; Konstruct kept them without a word.
        pytest.param("{{ config({'enabled': false}) }}\n", 'left out', id='dict (dbt leaves out, was kept)'),
        pytest.param(
            '{{ config({"enabled": false, "materialized": "table"}) }}\n',
            'left out',
            id='dict of two (dbt leaves out, was kept)',
        ),
        pytest.param(
            "{{ config({'enabled': false}, ) }}\n", 'left out', id='dict and comma (dbt leaves out, was kept)'
        ),
        pytest.param(
            "{{ config.set('enabled', false) }}\n", 'left out', id='config.set (dbt leaves out, was kept)'
        ),
        pytest.param(
            "{% do config.set('enabled', false) %}\n",
            'left out',
            id='do config.set (dbt leaves out, was kept)',
        ),
        pytest.param(
            "{{ config({'enabled': var('flag', false)}) }}\n",
            'left out',
            id='dict rendered (dbt leaves out, was kept)',
        ),
        pytest.param(
            "{{ config({'post-hook': 'select 1', 'enabled': false}) }}\n",
            'left out',
            id='dict with a hook (dbt leaves out, was kept)',
        ),
        # A name's value is not read: the model is kept and named (dbt disables it; was kept).
        pytest.param(
            "{% set cfg = {'enabled': false} %}{{ config(cfg) }}\n",
            'unsure',
            id='name (dbt leaves out, was kept)',
        ),
        # dbt fails on a dict with keywords; Konstruct kept the model without a word.
        pytest.param(
            "{{ config({'enabled': false}, materialized='table') }}\n",
            'unsure',
            id='dict and keyword (dbt fails, was kept)',
        ),
        # dbt keeps each of these, as Konstruct did and does.
        pytest.param("{{ config({'enabled': true}) }}\n", 'kept', id='dict enabling (dbt keeps)'),
        pytest.param("{{ config({'materialized': 'table'}) }}\n", 'kept', id='dict without enabled'),
        pytest.param("{{ config.set('enabled', true) }}\n", 'kept', id='config.set enabling (dbt keeps)'),
        pytest.param("{{ config.set('materialized', 'table') }}\n", 'kept', id='config.set other'),
        pytest.param(
            "{{ config({'enabled': false}) }}{{ config(enabled=true) }}\n", 'kept', id='later keyword wins'
        ),
        pytest.param("{{ config.get('enabled') }}" + _DISABLES + '\n', 'left out', id='config.get reads'),
        # In a block it may not run: dbt keeps this one, Konstruct keeps it and says so.
        pytest.param(
            "{% if false %}{{ config.set('enabled', false) }}{% endif %}\n",
            'unsure',
            id='config.set in if (dbt keeps, was kept)',
        ),
    ],
)
def test_a_config_given_a_dict_or_config_set_is_read(tmp_path: Path, jinja: str, expected: str) -> None:
    """A config() given one dict literal, and config.set(name, value), give what config() given
    the same keywords does, as dbt reads them; a config() given a name, or a dict and keywords,
    keeps the model and names it, as what it gives is not known."""
    assert _whether_dbt_enables(tmp_path, jinja) == expected


@pytest.mark.parametrize(
    ('jinja', 'expected'),
    [
        (
            "{{ config({'enabled': false, 'materialized': 'view'}) }}",
            {'enabled': False, 'materialized': 'view'},
        ),
        ("{{ config({'post-hook': 'grant'}) }}", {'post_hook': 'grant'}),
        ("{% do config.set('schema', 'x') %}", {'schema': 'x'}),
        ("{{ config({'enabled': var('x')}, ) }}", {}),
        ('{{ config({1: 2}) }}', {}),
        ("{{ config({'a': 1} ~ {}) }}", {}),
        ("{{ config({'my key': 1}) }}", {}),
    ],
)
def test_a_config_dict_is_read_as_keywords(jinja: str, expected: dict[str, object]) -> None:
    """The literal values a config() dict or config.set() gives are read as its keywords' are."""
    from konstruct.inputs.dbt_commit import _config_call

    assert _config_call(jinja) == expected


@pytest.mark.parametrize(
    ('jinja', 'expected'),
    [
        # dbt fails on the first (the outer call is given the inner one's empty string) and leaves
        # out the second; Konstruct kept and named both, and still does: the inner call is read as
        # part of the outer one, which may not run.
        pytest.param('{{ config(config(enabled=false)) }}\n', 'unsure', id='nested (dbt fails)'),
        pytest.param(
            '{{ config(materialized=config(enabled=false)) }}\n',
            'unsure',
            id='nested keyword (dbt leaves out)',
        ),
        pytest.param(
            '{{ config(materialized=config(schema="x")) }}' + _DISABLES + '\n',
            'left out',
            id='nested without enabled (dbt leaves out)',
        ),
    ],
)
def test_a_config_inside_another_is_part_of_it(tmp_path: Path, jinja: str, expected: str) -> None:
    """A config() inside the brackets of another is part of the outer call's arguments, not a call
    of its own: where the outer call gives enabled, the model is kept and named."""
    assert _whether_dbt_enables(tmp_path, jinja) == expected


_SNAPSHOT_BODY = 'select 1 as id'


@pytest.mark.parametrize(
    ('text', 'expected'),
    [
        pytest.param('{% snapshot s %}select 1 as id{% endsnapshot %}', [('s', _SNAPSHOT_BODY)], id='plain'),
        # dbt's block extractor finds a tag that opens with {% or {%-, not {%+: dbt finds no
        # snapshot in the first, and fails on the second, which never closes (Konstruct found s
        # in both).
        pytest.param(
            '{%+ snapshot s %}select 1 as id{% endsnapshot %}', [], id='plus open (dbt: none, was s)'
        ),
        pytest.param(
            '{% snapshot s %}select 1 as id{%+ endsnapshot %}', [], id='plus close (dbt fails, was s)'
        ),
        # Nor a raw block opened with {%+: dbt finds the snapshot inside it (Konstruct found none).
        pytest.param(
            '{%+ raw %}{% snapshot r %}select 1 as id{% endsnapshot %}{%+ endraw %}',
            [('r', _SNAPSHOT_BODY)],
            id='plus raw (dbt: r, was none)',
        ),
        # The name is the first after snapshot, and endsnapshot may be followed by one (dbt finds
        # a and s; Konstruct found neither).
        pytest.param(
            '{% snapshot a() %}select 1 as id{% endsnapshot %}',
            [('a', _SNAPSHOT_BODY)],
            id='call (dbt: a, was none)',
        ),
        pytest.param(
            '{% snapshot s %}select 1 as id{% endsnapshot x %}',
            [('s', _SNAPSHOT_BODY)],
            id='end named (dbt: s, was none)',
        ),
        # A - marker trims the whitespace beside it from the body, as dbt keeps it.
        pytest.param(
            '{%- snapshot s -%}\n select 1 as id {# c #}\n {%- endsnapshot -%}',
            [('s', 'select 1 as id {# c #}')],
            id='minus (dbt: s)',
        ),
        # dbt fails on each of these; the blocks closed before are kept.
        pytest.param('{% snapshot %}select 1 as id{% endsnapshot %}', [], id='nameless (dbt fails)'),
        pytest.param(
            '{% snapshot outer %}{% snapshot inner %}select 1 as id{% endsnapshot %}',
            [],
            id='nested (dbt fails, was outer)',
        ),
        pytest.param(
            '{% if true %}{% snapshot s %}select 1 as id{% endsnapshot %}{% endif %}',
            [],
            id='in if (dbt fails, was s)',
        ),
        pytest.param(
            '{% snapshot a %}select 1 as id{% endsnapshot %}{% snapshot b %}select 1 as id',
            [('a', _SNAPSHOT_BODY)],
            id='unclosed (dbt fails)',
        ),
        # Not in a string, a comment or a raw block (dbt finds s alone in each).
        pytest.param(
            "{{ '{% snapshot q %}x{% endsnapshot %}' }}{% snapshot s %}select 1 as id{% endsnapshot %}",
            [('s', _SNAPSHOT_BODY)],
            id='quoted (dbt: s)',
        ),
        pytest.param(
            '{# {% snapshot c %}{% endsnapshot %} #}{% snapshot s %}select 1 as id{% endsnapshot %}',
            [('s', _SNAPSHOT_BODY)],
            id='commented (dbt: s)',
        ),
        pytest.param(
            '{% raw %}{% snapshot r %}{% endsnapshot %}{% endraw %}{% snapshot s %}select 1 as id{% endsnapshot %}',
            [('s', _SNAPSHOT_BODY)],
            id='raw (dbt: s)',
        ),
        pytest.param(
            "{{ {'a': {'b': 1}} }}{% snapshot s %}select 1 as id{% endsnapshot %}",
            [('s', _SNAPSHOT_BODY)],
            id='brackets in an expression (dbt: s)',
        ),
        pytest.param(
            '{% snapshot a %}select 1 as id{% endsnapshot %}{% snapshot b %}select 1 as id{% endsnapshot %}',
            [('a', _SNAPSHOT_BODY), ('b', _SNAPSHOT_BODY)],
            id='two (dbt: a, b)',
        ),
    ],
)
def test_a_snapshot_block_is_found_as_dbt_finds_it(text: str, expected: list[tuple[str, str]]) -> None:
    """A snapshot block is found by the rules of dbt's own block extractor, which differ from
    Jinja's lexer: not in a string, a comment or a raw block, and only in a tag that opens with
    ``{%`` or ``{%-``; its body is the text between its tags as dbt keeps it."""
    from konstruct.inputs.dbt_commit import _snapshots

    assert _snapshots(text) == expected


@pytest.mark.timing
@pytest.mark.parametrize(
    ('unit', 'nested'),
    [
        # Each call opens a string that the next one's escaped quote closes and reopens.
        ("{{ config('\\'", ''),
        ('{{ config(materialized="table",\n', ''),
        ('{% if x %}{{ config(materialized="table") }}{# a comment #}', ''),
        ('{% x {{ {# ', ''),
        ('{% snapshot s %}{# ', ''),
        ('{% snapshot s %}', ''),
        ('{% snapshot s %}{{ config(post_hook="{{ x }}") }}{% endsnapshot %}{% raw %}{#{% endraw %}', ''),
        ('{% set s = "%}{#" %}{# c #}{{ "}}" }}{% do config(enabled=false) %}', ''),
        ("{{ config({'enabled': false, 'post-hook': 'select 1'}) }}{% do config.set('a', 1) %}", ''),
        # Each call is inside the brackets of the one before, which the same number of brackets
        # closes after the last.
        ('config(', ')'),
        ('config(materialized=', ')'),
        ("config.set('a', ", ')'),
        ("config({'a': ", '})'),
    ],
)
@pytest.mark.parametrize('reader', ['_config_calls', '_snapshots', '_config_call', '_config_rendered'])
def test_config_calls_are_read_in_time_linear_in_the_text(unit: str, nested: str, reader: str) -> None:
    """Reading the config() calls, their arguments or the snapshot blocks of a file reads it
    once: each call, comment, raw block and tag is read from where the one before it ends, one
    that does not close ends the reading, and a call inside another's brackets is read as part of
    it. Across eight times the text, linear is 8 and quadratic 64: the bound sits between them."""
    import time

    from konstruct.inputs import dbt_commit

    def read(text: str) -> object:
        if reader == '_config_rendered':
            return dbt_commit._config_rendered(text, lambda _: 'x', ('materialized', 'schema', 'a'))
        return getattr(dbt_commit, reader)(text)

    def best(copies: int) -> float:
        # Nested units are one expression: n calls, each inside the brackets of the one before.
        text = '{{ ' + unit * copies + nested * copies + ' }}' if nested else unit * copies
        timings = []
        for _ in range(3):
            began = time.process_time()
            read(text)
            timings.append(time.process_time() - began)
        return min(timings)

    # The smaller text is made large enough to take 20 ms, so that its reading is a measurement
    # rather than noise.
    copies = 1_000
    while copies < 256_000 and best(copies) < 0.02:
        copies *= 2
    small, large = best(copies), best(8 * copies)
    # A reading that stops at the first unit that does not close takes microseconds at any length,
    # which noise would swamp: 50 ms is far below what a quadratic reading of the larger text takes.
    assert large < max(24 * small, 0.05), (unit, copies, small, large)


def test_a_var_given_as_a_template_is_not_known(tmp_path: Path) -> None:
    """dbt renders the text of a var given with --vars or [dbt] vars as Jinja, as it renders one in
    dbt_project.yml, so Konstruct's sandbox does not take the template's text for its value: the
    var is left out of what var() gives, over what dbt_project.yml sets, and named as templated."""
    from konstruct.inputs.dbt_commit import files_manifest
    from konstruct.inputs.jinja import project_vars, templated_vars

    (tmp_path / 'models').mkdir()
    (tmp_path / 'dbt_project.yml').write_text(
        'name: shop\nprofile: shop\nvars: {claims_enabled: false, b: 1}\n'
    )
    given = {'claims_enabled': "{{ env_var('CLAIMS') }}", 'a': ['{% if x %}y{% endif %}'], 'c': 2}
    assert project_vars(tmp_path, 'shop', (), given) == {'b': 1, 'c': 2}
    assert templated_vars(tmp_path, 'shop', (), given) == {'claims_enabled', 'a'}
    (tmp_path / 'models' / 'orders.sql').write_text('select 1 as id')
    (tmp_path / 'models' / 'claims.sql').write_text(_CLAIMS + 'select id from {{ ref("orders") }}')
    project = dbt.read_project(tmp_path)
    assert project is not None
    kept: list[str] = []
    nodes = files_manifest(project, list, unsure=kept, vars=given)['nodes']
    assert sorted(k.rsplit('.', 1)[1] for k in nodes) == ['claims', 'orders'] and kept == ['claims']
    assert sorted(files_manifest(project, list)['nodes']) == ['model.shop.orders']


def test_a_source_reads_the_vars_given(tmp_path: Path) -> None:
    """A source's schema written as a template reads the vars given, over the project's."""
    from konstruct.inputs.dbt_commit import files_manifest

    (tmp_path / 'models').mkdir()
    (tmp_path / 'dbt_project.yml').write_text('name: shop\nprofile: shop\nvars: {raw: raw_eu}\n')
    (tmp_path / 'models' / 'sources.yml').write_text(
        "sources:\n  - name: app\n    schema: \"{{ var('raw', 'raw') }}\"\n    tables: [{name: orders}]\n"
    )
    project = dbt.read_project(tmp_path)
    assert project is not None
    assert files_manifest(project, list)['sources']['source.shop.app.orders']['schema'] == 'raw_eu'
    given = files_manifest(project, list, vars={'raw': 'raw_us'})
    assert given['sources']['source.shop.app.orders']['schema'] == 'raw_us'


@pytest.mark.parametrize(
    ('declared', 'unique_id'),
    [
        ('not_null', 'test.fp.not_null_m_id.f85dad0930'),
        ("{not_null: {error_if: '>5'}}", 'test.fp.not_null_m_id.e93a932ded'),
        ("{not_null: {arguments: {where: 'id > 0', enabled: true}}}", 'test.fp.not_null_m_id.4be67441ba'),
        ('{not_null: {severity: warn, tags: [x], meta: {k: v}}}', 'test.fp.not_null_m_id.c37e0784e3'),
    ],
)
def test_a_test_read_from_files_keeps_its_id(tmp_path: Path, declared: str, unique_id: str) -> None:
    """A test's id in the manifest made from a project's files hashes what is written beside its
    name as Konstruct read it before it read every config dbt allows there as config, so the ids
    in a graph do not change. dbt's own id hashes otherwise (``test.fp.not_null_m_id.41ed50364b``
    for each of these, by dbt 1.12), and neither form is dbt's."""
    from konstruct.inputs.dbt_commit import files_manifest

    (tmp_path / 'models').mkdir()
    (tmp_path / 'dbt_project.yml').write_text('name: fp\nprofile: fp\n')
    (tmp_path / 'models' / 'm.sql').write_text('select 1 as id')
    (tmp_path / 'models' / 'schema.yml').write_text(
        f'models:\n  - name: m\n    columns:\n      - name: id\n        data_tests: [{declared}]\n'
    )
    project = dbt.read_project(tmp_path)
    assert project is not None
    assert [k for k in files_manifest(project, list)['nodes'] if k.startswith('test.')] == [unique_id]


def test_a_project_profiles_file_that_is_a_link_is_not_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The project's own profiles.yml is read only as a regular file of the project: a link to a
    file elsewhere on the machine would put what it holds (here, its target's name) in a review
    that anyone who can open a pull request reads."""
    monkeypatch.delenv('DBT_TARGET', raising=False)
    monkeypatch.delenv('DBT_PROFILES_DIR', raising=False)
    monkeypatch.setenv('HOME', str(tmp_path / 'home'))
    outside = tmp_path / 'outside' / 'secret.yml'
    outside.parent.mkdir()
    outside.write_text('probe:\n  target: SECRETVALUE42\n')
    project_dir = tmp_path / 'project'
    project_dir.mkdir()
    (project_dir / 'dbt_project.yml').write_text("name: probe\nversion: '1.0'\nprofile: probe\n")
    (project_dir / 'profiles.yml').symlink_to(outside)
    project = dbt.read_project(project_dir)
    assert project is not None
    assert project_dir / 'profiles.yml' not in dbt.profile_paths(project)
    assert dbt.target_name(project) == dbt.DEFAULT_TARGET
    (project_dir / 'profiles.yml').unlink()
    (project_dir / 'profiles.yml').write_text('probe:\n  target: staging\n')
    assert dbt.target_name(project) == 'staging'


def test_the_target_environment_holds_the_profiles_file_dbt_profiles_dir_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A profiles.yml in ``DBT_PROFILES_DIR``, outside the repository, decides the target a model is
    read for, so a reading kept for one such file is not used for another."""
    monkeypatch.delenv('DBT_TARGET', raising=False)
    monkeypatch.setenv('HOME', str(tmp_path / 'home'))
    profiles = tmp_path / 'profiles'
    profiles.mkdir()
    (profiles / 'profiles.yml').write_text('probe:\n  target: dev\n')
    monkeypatch.setenv('DBT_PROFILES_DIR', str(profiles))
    before = dbt.target_environment(tmp_path / 'project')
    (profiles / 'profiles.yml').write_text('probe:\n  target: prod\n')
    assert dbt.target_environment(tmp_path / 'project') != before


@pytest.mark.parametrize('trusted', [False, True])
def test_a_project_s_paths_never_lead_outside_it(tmp_path: Path, trusted: bool) -> None:
    """A dbt project's model, seed, snapshot, macro and test paths are its own folders: one that
    is absolute or climbs out with ``..`` is dropped with a warning, trusted or not, so the build
    never walks a folder elsewhere on the machine."""
    from konstruct.engine.build import build
    from konstruct.engine.config import load_config

    outside = tmp_path / 'outside'
    (outside / 'deep').mkdir(parents=True)
    (outside / 'deep' / 'secret.sql').write_text('select 1 as secret\n')
    root = tmp_path / 'project'
    (root / 'models').mkdir(parents=True)
    (root / 'models' / 'one.sql').write_text('select 1 as one\n')
    (root / 'dbt_project.yml').write_text(
        f"name: shop\nmodel-paths: [models, '{outside.as_posix()}']\nseed-paths: ['../outside']\n"
        "macro-paths: ['models/../../outside/deep']\n"
    )
    project = dbt.read_project(root)
    assert project is not None
    assert project.source_paths == [root / 'models', root / 'snapshots', root / 'tests']
    config = load_config(root, trusted=trusted)
    config.override(run_dbt=False, warehouses=False)
    graph = build(config).graph
    paths = [f['path'] for f in graph.meta['watched_files']] + graph.meta['watched']
    assert 'models/one.sql' in paths
    assert not [p for p in paths if p.startswith('..') or Path(p).is_absolute()], paths
    for setting, entry in (
        ('model-paths', outside.as_posix()),
        ('seed-paths', '../outside'),
        ('macro-paths', 'models/../../outside/deep'),
    ):
        assert f'dbt: shop: {setting} names {entry}, outside the project, so it is not read' in graph.warnings


def test_an_untrusted_build_watches_no_folder_a_link_leads_outside(tmp_path: Path) -> None:
    """A folder of the project that is a symbolic link elsewhere (its macros, an installed
    package's macros) is not walked for the files to watch while the project is untrusted, so
    nothing about the files there reaches graph.json; a trusted project watches them, as dbt
    reads them."""
    from konstruct.engine.build import build
    from konstruct.engine.config import load_config

    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / 'secret.sql').write_text('select 1 as secret\n')
    root = tmp_path / 'project'
    (root / 'models').mkdir(parents=True)
    (root / 'models' / 'one.sql').write_text('select 1 as one\n')
    (root / 'dbt_project.yml').write_text('name: shop\n')
    (root / 'macros').symlink_to(outside, target_is_directory=True)
    (root / 'dbt_packages' / 'pkg').mkdir(parents=True)
    (root / 'dbt_packages' / 'pkg' / 'macros').symlink_to(outside, target_is_directory=True)
    for trusted in (False, True):
        config = load_config(root, trusted=trusted)
        config.override(run_dbt=False, warehouses=False)
        graph = build(config).graph
        paths = [f['path'] for f in graph.meta['watched_files']]
        assert 'models/one.sql' in paths
        # A file is recorded by its real path.
        assert ('../outside/secret.sql' in paths) is trusted, paths


def test_the_macros_konstruct_does_not_know_are_found_in_linear_time() -> None:
    """Each tag's closer is looked for once: a model of many openers with no closer, such as one
    whose comment holds them, is read in one pass rather than one pass for each opener."""
    template = (
        'select id, {{ fivetran_utils.m(id) }} from {{ source("raw", "orders") }}\n'
        + '{# '
        + '{%' * 60_000
        + ' #}'
    )
    started = cpu_seconds()
    found = dbt.unknown_macros(template, 'shop', [])
    assert cpu_seconds() - started < 1
    assert found == ['fivetran_utils.m']


def test_the_macros_konstruct_does_not_know_are_read_from_tags_alone() -> None:
    """Only what Jinja runs is read: a call in a comment, or in a tag that never closes, is not."""
    template = (
        '{# {{ commented.out() }} #}{% set x = local.ok() %}'
        '{{ pkg.first(x) }}{{ x.method() }} {% if pkg.second() %}{% endif %}{{ never.closed('
    )
    assert dbt.unknown_macros(template, 'shop', []) == ['local.ok', 'pkg.first', 'pkg.second']

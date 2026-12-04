"""dbt's semantic layer (MetricFlow) read as the project's business terms."""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
from typing import Any

import duckdb
import pytest

from konstruct import Project, QueryError
from konstruct.core.graph import Graph

from .conftest import dbt_executable

WAREHOUSE = """
create schema raw;
create table raw.orders (
    order_id int primary key, customer_id int, status varchar, price decimal(10, 2), quantity int,
    ordered_at date
);
create table raw.campaigns (campaign_id int primary key, revenue decimal(10, 2));
"""
MODELS = {
    # The model the semantic model reads: amount is computed here, so it has a formula of its own.
    'stg_orders': (
        'select order_id, customer_id, status, ordered_at, price * quantity as amount from raw.orders'
    ),
    'orders': 'select order_id, customer_id, status, ordered_at, amount from main.stg_orders',
    # Revenue another way: the returned orders left out, where the metric keeps completed ones.
    'finance': (
        'select customer_id, sum(price * quantity) as revenue from raw.orders '
        "where status <> 'returned' group by customer_id"
    ),
    # Revenue as the metric defines it.
    'agreed': (
        'select customer_id, sum(price * quantity) as revenue from raw.orders '
        "where status = 'completed' group by customer_id"
    ),
    # A column named like the metric that has nothing to do with it.
    'marketing': 'select campaign_id, revenue from raw.campaigns',
}
SEMANTIC_MODEL: dict[str, Any] = {
    'name': 'orders',
    'original_file_path': 'models/semantic.yml',
    'depends_on': {'nodes': ['model.shop.orders']},
    'primary_entity': None,
    'defaults': {'agg_time_dimension': 'ordered_at'},
    'entities': [
        {'name': 'order', 'type': 'primary', 'expr': 'order_id'},
        {'name': 'customer', 'type': 'foreign', 'expr': 'customer_id'},
    ],
    'dimensions': [
        {'name': 'status', 'type': 'categorical'},
        # A column only some models have: a filter on it reads nothing where the model lacks it.
        {'name': 'is_completed', 'type': 'categorical'},
        {'name': 'ordered_at', 'type': 'time', 'type_params': {'time_granularity': 'day'}},
    ],
    'measures': [
        {'name': 'order_total', 'agg': 'sum', 'expr': 'amount', 'description': 'Every order, priced.'},
        {'name': 'order_count', 'agg': 'count_distinct', 'expr': 'order_id'},
        {'name': 'customer_count', 'agg': 'count_distinct', 'expr': 'customer_id'},
        {'name': 'big_orders', 'agg': 'sum', 'expr': 'case when amount > 100 then 1 else 0 end'},
    ],
}


def _where(*templates: str) -> dict[str, Any]:
    return {'where_filters': [{'where_sql_template': t} for t in templates]}


METRICS = {
    'revenue': {
        'label': 'Revenue',
        'description': 'What completed orders brought in.',
        'type': 'simple',
        'type_params': {'measure': {'name': 'order_total'}},
        'filter': _where("{{ Dimension('order__status') }} = 'completed'"),
    },
    'orders_placed': {'type': 'simple', 'type_params': {'measure': {'name': 'order_count'}}},
    'customers': {'type': 'simple', 'type_params': {'measure': {'name': 'customer_count'}}},
    'average_order_value': {
        'type': 'ratio',
        'type_params': {
            'numerator': {'name': 'revenue'},
            'denominator': {
                'name': 'orders_placed',
                'filter': _where("{{ Dimension('order__status') }} = 'completed'"),
            },
        },
    },
    'revenue_per_customer': {
        'type': 'derived',
        'type_params': {
            'expr': 'revenue / buyers',
            'metrics': [{'name': 'revenue'}, {'name': 'customers', 'alias': 'buyers'}],
        },
    },
    'recent_revenue': {
        'type': 'simple',
        'type_params': {'measure': {'name': 'order_total'}},
        'filter': _where("{{ TimeDimension('metric_time', 'month') }} >= '2024-01-01'"),
    },
    'mystery': {
        'type': 'simple',
        'type_params': {'measure': {'name': 'order_total'}},
        'filter': _where("{{ Metric('revenue', group_by=['customer']) }} > 10"),
    },
    'running_revenue': {
        'type': 'cumulative',
        'type_params': {'measure': {'name': 'order_total'}, 'window': {'count': 7, 'granularity': 'day'}},
    },
}


def make_project(
    root: Path,
    metrics: dict[str, Any] | None = None,
    definitions: str | None = None,
    *,
    measures: list[dict[str, Any]] | None = None,
    models: dict[str, str] | None = None,
    semantic_models: dict[str, Any] | None = None,
    tests: dict[str, Any] | None = None,
) -> Project:
    write_project(
        root,
        metrics,
        definitions,
        measures=measures,
        models=models,
        semantic_models=semantic_models,
        tests=tests,
    )
    project = Project(root)
    project.build(run_dbt=False)
    return project


def write_project(
    root: Path,
    metrics: dict[str, Any] | None = None,
    definitions: str | None = None,
    *,
    measures: list[dict[str, Any]] | None = None,
    models: dict[str, str] | None = None,
    semantic_models: dict[str, Any] | None = None,
    tests: dict[str, Any] | None = None,
    name: str = 'shop',
) -> None:
    """A dbt project named ``name`` in ``root``, whose relations are in the database ``shop``
    whatever its name, as two projects of one repository can be."""
    root.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(str(root / 'shop.duckdb'))
    con.execute(WAREHOUSE)
    con.close()
    nodes: dict[str, dict[str, Any]] = {}
    for model, sql in {**MODELS, **(models or {})}.items():
        nodes[f'model.{name}.{model}'] = {
            'resource_type': 'model',
            'unique_id': f'model.{name}.{model}',
            'name': model,
            'package_name': name,
            'original_file_path': f'models/{model}.sql',
            'path': f'{model}.sql',
            'relation_name': f'shop.main.{model}',
            'database': 'shop',
            'schema': 'main',
            'alias': model,
            'raw_code': sql,
            'compiled_code': sql,
            'language': 'sql',
            'depends_on': {'nodes': [], 'macros': []},
            'config': {'materialized': 'table'},
            'columns': {},
            'checksum': {'checksum': model},
        }
    for test, given in (tests or {}).items():
        model_id = f'model.{name}.{given["model"]}'
        nodes[model_id]['columns'][given['column']] = {'name': given['column']}
        nodes[f'test.{name}.{test}'] = {
            'resource_type': 'test',
            'unique_id': f'test.{name}.{test}',
            'name': test,
            'package_name': name,
            'original_file_path': 'models/schema.yml',
            'config': {'severity': 'error'},
            'depends_on': {'nodes': [f'model.{name}.{given["model"]}'], 'macros': []},
            'attached_node': f'model.{name}.{given["model"]}',
            'column_name': given['column'],
            'test_metadata': {'name': given['test'], 'kwargs': {'column_name': given['column']}},
        }
    semantic: dict[str, Any] = {
        f'semantic_model.{name}.orders': {
            **SEMANTIC_MODEL,
            'depends_on': {'nodes': [f'model.{name}.orders']},
            'measures': [*SEMANTIC_MODEL['measures'], *(measures or [])],
        }
    }
    for key, model_ in (semantic_models or {}).items():
        semantic[f'semantic_model.{name}.{key}'] = model_
    manifest = {
        'metadata': {'adapter_type': 'duckdb', 'project_name': name},
        'nodes': nodes,
        'sources': {},
        'exposures': {},
        'semantic_models': semantic,
        'metrics': {
            f'metric.{name}.{metric_name}': {
                'name': metric_name,
                'original_file_path': 'models/metrics.yml',
                **metric,
            }
            for metric_name, metric in (METRICS if metrics is None else metrics).items()
        },
    }
    (root / 'dbt_project.yml').write_text(f'name: {name}\nprofile: shop\n')
    (root / 'target').mkdir()
    (root / 'target' / 'manifest.json').write_text(json.dumps(manifest))
    if definitions:
        (root / 'definitions.yml').write_text(definitions)


@pytest.fixture(scope='module')
def shop(tmp_path_factory: pytest.TempPathFactory) -> Project:
    return make_project(tmp_path_factory.mktemp('metricflow'))


def defines(graph: Graph, name: str) -> list[tuple[str, str | None]]:
    term = next(n for n in graph.nodes.values() if n.kind == 'term' and n.name == name)
    return sorted(
        (graph.label(graph.nodes[e.target]), e.attrs.get('role')) for e in graph.out_edges(term.id, 'defines')
    )


def attrs(graph: Graph, name: str) -> dict[str, Any]:
    return next(n for n in graph.nodes.values() if n.kind == 'term' and n.name == name).attrs


def test_each_metric_and_unnamed_measure_is_a_term(shop: Project) -> None:
    terms = {n.name: n for n in shop.graph.nodes.values() if n.kind == 'term'}
    assert sorted(terms) == [
        'Revenue',
        'average_order_value',
        'big_orders',
        'customers',
        'mystery',
        'order_total',
        'orders_placed',
        'recent_revenue',
        'revenue_per_customer',
        'running_revenue',
    ]
    revenue = terms['Revenue']
    assert revenue.origins == ['dbt']
    assert revenue.path == 'models/metrics.yml'
    assert revenue.description == 'What completed orders brought in.'
    assert revenue.attrs['synonyms'] == ['revenue']
    assert revenue.attrs['declared_in'] == 'dbt semantic layer'
    # Declared by the project, never approved.
    assert 'status' not in revenue.attrs and 'owner' not in revenue.attrs
    assert revenue.attrs['dbt_metric'] == {
        'name': 'revenue',
        'type': 'simple',
        'measure': 'order_total',
        'semantic_model': 'orders',
        'model': 'model.shop.orders',
        'agg': 'sum',
        'expr': 'amount',
        # The grains it can be asked for at: its semantic model's entities and dimensions.
        'dimensions': ['order_id', 'customer_id', 'status', 'ordered_at'],
        # The time dimension it is aggregated by: its semantic model's default.
        'time': {'dimension': 'ordered_at', 'column': 'ordered_at', 'granularity': 'day'},
    }
    # A ratio or a derived metric is aggregated by the time dimension its inputs share.
    assert terms['revenue_per_customer'].attrs['dbt_metric']['time']['dimension'] == 'ordered_at'
    assert terms['order_total'].path == 'models/semantic.yml'
    assert terms['order_total'].description == 'Every order, priced.'


def test_formulas_are_composed_to_the_model_columns(shop: Project) -> None:
    graph = shop.graph
    assert attrs(graph, 'Revenue')['formula'] == 'SUM(orders.amount)'
    assert attrs(graph, 'Revenue')['metric_expression'] == 'SUM(shop.main.orders.amount)'
    assert attrs(graph, 'orders_placed')['formula'] == 'COUNT(DISTINCT orders.order_id)'
    # A ratio's inputs carry their filters into their aggregates.
    assert attrs(graph, 'average_order_value')['formula'] == (
        "(SUM(CASE WHEN orders.status = 'completed' THEN orders.amount END)) / "
        "NULLIF((COUNT(DISTINCT CASE WHEN orders.status = 'completed' THEN orders.order_id END)), 0)"
    )
    # A derived metric divides as a ratio does: by NULLIF(denominator, 0), so a group with none has
    # no value rather than a division error.
    assert attrs(graph, 'revenue_per_customer')['formula'] == (
        "(SUM(CASE WHEN orders.status = 'completed' THEN orders.amount END)) / "
        'NULLIF((COUNT(DISTINCT orders.customer_id)), 0)'
    )
    assert attrs(graph, 'big_orders')['formula'] == 'SUM(CASE WHEN orders.amount > 100 THEN 1 ELSE 0 END)'
    # A cumulative metric has no formula the model alone states.
    assert 'formula' not in attrs(graph, 'running_revenue')


def test_filters_are_rendered_to_the_columns_they_name(shop: Project) -> None:
    graph = shop.graph
    assert attrs(graph, 'Revenue')['filters'] == ["orders.status = 'completed'"]
    assert attrs(graph, 'recent_revenue')['filters'] == [
        "DATE_TRUNC('MONTH', orders.ordered_at) >= '2024-01-01'"
    ]
    # A filter on another metric names no column; it is kept as written and not checked.
    assert 'filters' not in attrs(graph, 'mystery')
    assert attrs(graph, 'mystery')['unread_filters'] == [
        "{{ Metric('revenue', group_by=['customer']) }} > 10"
    ]
    assert any("filter \"{{ Metric('revenue'" in w and 'not checked' in w for w in graph.warnings)


def test_a_term_holds_only_the_column_its_measure_reads(shop: Project) -> None:
    graph = shop.graph
    assert defines(graph, 'Revenue') == [('orders.amount', None), ('orders.status', 'input')]
    assert defines(graph, 'order_total') == [('orders.amount', None)]
    # A count reads its column; the column does not hold it.
    assert defines(graph, 'orders_placed') == [('orders.order_id', 'input')]
    assert defines(graph, 'big_orders') == [('orders.amount', 'input')]
    assert defines(graph, 'average_order_value') == [
        ('orders.amount', 'input'),
        ('orders.order_id', 'input'),
        ('orders.status', 'input'),
    ]
    # Columns named like the metric elsewhere are not bound.
    bound = {graph.label(graph.nodes[e.target]) for e in graph.edges if e.kind == 'defines'}
    assert not bound & {'finance.revenue', 'agreed.revenue', 'marketing.revenue', 'stg_orders.amount'}


def test_a_model_computing_the_metric_with_another_filter_is_a_conflict(shop: Project) -> None:
    found = [c for c in shop.conflicts().conflicts if c.a.metric]
    assert [(c.a.label, c.b.label) for c in found] == [('orders.amount (Revenue)', 'finance.revenue')]
    conflict = found[0]
    assert conflict.a.column == shop.graph.nodes['model.shop.orders#amount'].id
    assert conflict.reason == "are bound to the business term 'Revenue'"
    assert conflict.a.path == 'models/metrics.yml'
    assert conflict.a.composed == 'SUM(orders.price * orders.quantity)'
    differences = {(d.kind, d.detail, d.side, d.path) for d in conflict.differences}
    assert ('filter', "WHERE: orders.status = 'completed'", 'a', 'models/metrics.yml') in differences
    assert ('filter', "WHERE: orders.status <> 'returned'", 'b', 'models/finance.sql') in differences
    # The model that computes it as the metric does is no conflict, and neither is the campaigns'.
    labels = {side for c in shop.conflicts().conflicts for side in (c.a.label, c.b.label)}
    assert 'marketing.revenue' not in labels


def test_check_sql_applies_a_metrics_filters_and_formula(shop: Project) -> None:
    missing = shop.check_sql('select customer_id, sum(amount) as revenue from main.orders group by 1')
    assert [(f.rule, f.term, f.detail) for f in missing.findings] == [
        ('missing-filter', 'Revenue', "without orders.status = 'completed'")
    ]
    kept = shop.check_sql(
        "select customer_id, sum(amount) as revenue from main.orders where status = 'completed' group by 1"
    )
    assert kept.findings == []
    other = shop.check_sql(
        "select customer_id, sum(amount * 0.9) as revenue from main.orders where status = 'completed' group by 1"
    )
    assert [(f.rule, f.term) for f in other.findings] == [('formula-differs', 'Revenue')]
    # Reading the metric's column for another question needs none of its filters.
    assert (
        shop.check_sql('select customer_id, sum(amount) as order_total from main.orders group by 1').findings
        == []
    )
    assert shop.check_sql('select sum(amount) as gross from main.orders').findings == []


def test_define_and_explain_show_the_semantic_layer(shop: Project) -> None:
    found = shop.define('revenue')
    [term] = found.terms
    assert (term.name, term.source, term.formula, term.status) == (
        'Revenue',
        'dbt semantic layer',
        'SUM(orders.amount)',
        'draft',
    )
    assert term.filters == ["orders.status = 'completed'"]
    by_column = shop.define('orders.amount')
    assert sorted(t.name for t in by_column.terms) == ['Revenue', 'mystery', 'order_total', 'recent_revenue']
    explained = shop.explain('orders.amount')
    assert sorted((t['name'], t['role']) for t in explained.terms) == [
        ('Revenue', 'holds'),
        ('average_order_value', 'input'),
        ('big_orders', 'input'),
        ('mystery', 'holds'),
        ('order_total', 'holds'),
        ('recent_revenue', 'holds'),
        ('revenue_per_customer', 'input'),
        ('running_revenue', 'input'),
    ]
    assert {t['source'] for t in explained.terms} == {'dbt semantic layer'}


def test_metric_lists_each_metric_once(shop: Project) -> None:
    names = [m.name for m in shop.metric().metrics if not m.proposed]
    assert len(names) == len(set(names))
    revenue = shop.metric('revenue').metrics[0]
    assert (revenue.source, revenue.formula) == ('dbt semantic layer', 'SUM(orders.amount)')


def test_a_term_of_definitions_yml_wins_over_the_semantic_layer(tmp_path: Path) -> None:
    project = make_project(
        tmp_path,
        definitions=(
            'version: 1\nterms:\n  - name: Revenue\n    definition: Ours.\n    columns: [finance.revenue]\n'
        ),
    )
    term = project.graph.nodes['term.revenue']
    assert term.origins == ['definitions']
    assert any("simple 'revenue' has the name of a term already defined" in w for w in project.graph.warnings)
    # The metric is the term's, with none of the dbt metric's filters, nor its template unrendered.
    assert all(m.source != 'dbt semantic layer' for m in project.metric('revenue').metrics)
    compiled = project.compile_metric('revenue')
    assert compiled.metric == 'Revenue' and compiled.filters == []
    assert not any('{{' in r.reason or 'order__status' in r.reason for r in compiled.refused)


def test_a_metric_whose_place_a_term_that_is_no_measure_takes_says_so(tmp_path: Path) -> None:
    project = make_project(
        tmp_path, definitions='version: 1\nterms:\n  - name: Revenue\n    definition: Ours.\n'
    )
    # The term holds no column, so it is no metric; dbt's metric of its name is not one either.
    for ask in (project.metric, project.compile_metric):
        with pytest.raises(QueryError) as raised:
            ask('revenue')
        message = str(raised.value)
        assert 'did you mean' not in message
        assert message == (
            "'revenue' is the project's own term 'Revenue' (definitions.yml), which takes the place of dbt's "
            "metric 'revenue' (models/metrics.yml) and is no measure, so neither is a metric: give the term "
            '`kind: measure` and the column that holds it, or rename the term to use the dbt metric'
        )


def test_a_filter_still_a_template_refuses_the_sql(shop: Project) -> None:
    compiled = shop.compile_metric('mystery')
    assert compiled.sql is None
    assert any('dbt template' in r.reason for r in compiled.refused)


def test_a_metric_of_an_installed_package_is_marked_with_it(tmp_path: Path) -> None:
    metrics = {**METRICS, 'their_revenue': {**METRICS['orders_placed'], 'package_name': 'metrics_package'}}
    graph = make_project(tmp_path, metrics).graph
    assert attrs(graph, 'their_revenue')['dbt_metric']['package'] == 'metrics_package'
    # The project's own metrics carry no package.
    assert 'package' not in attrs(graph, 'orders_placed')['dbt_metric']


def test_entities_and_names_no_semantic_model_gives(tmp_path: Path) -> None:
    project = make_project(
        tmp_path,
        metrics={
            'known': {
                'type': 'simple',
                'type_params': {'measure': {'name': 'order_total'}},
                'filter': _where("{{ Entity('customer') }} IS NOT NULL", "{{ Dimension('order__status') }}"),
            },
            'unknown': {
                'type': 'simple',
                'type_params': {'measure': {'name': 'order_total'}},
                'filter': _where("{{ Dimension('order__colour') }} = 'red'"),
            },
            'templated': {
                'type': 'simple',
                'type_params': {'measure': {'name': 'order_total'}},
                'filter': _where("{{ env_var('HOME') }} = 'x'"),
            },
        },
    )
    graph = project.graph
    assert attrs(graph, 'known')['filters'] == ['NOT orders.customer_id IS NULL', 'orders.status']
    assert attrs(graph, 'unknown')['unread_filters'] == ["{{ Dimension('order__colour') }} = 'red'"]
    # Nothing of the environment reaches a filter: the sandbox renders env_var as nothing.
    assert attrs(graph, 'templated')['unread_filters'] == ["{{ env_var('HOME') }} = 'x'"]


def test_the_gate_compares_a_changed_column_with_the_metric(shop: Project) -> None:
    from konstruct.analysis.conflicts import find_conflicts

    touched = find_conflicts(shop.graph, touching={'model.shop.finance#revenue'}).conflicts
    assert [c.a.label for c in touched if c.a.metric] == ['orders.amount (Revenue)']
    untouched = find_conflicts(shop.graph, touching={'model.shop.agreed#revenue'}).conflicts
    assert not [c for c in untouched if c.a.metric]


def test_what_differs_only_by_grain_or_placement_is_no_finding(tmp_path: Path) -> None:
    project = make_project(
        tmp_path,
        metrics={
            'mean_amount': {
                'type': 'ratio',
                'type_params': {'numerator': {'name': 'total'}, 'denominator': {'name': 'amounts'}},
            },
            'total': {'type': 'simple', 'type_params': {'measure': {'name': 'order_total'}}},
            'revenue': {'type': 'simple', 'type_params': {'measure': {'name': 'order_total'}}},
            'amounts': {'type': 'simple', 'type_params': {'measure': {'name': 'amount_count'}}},
            'completed_mean': {
                'type': 'ratio',
                'type_params': {
                    'numerator': {
                        'name': 'total',
                        'filter': _where("{{ Dimension('order__status') }} = 'completed'"),
                    },
                    'denominator': {
                        'name': 'amounts',
                        'filter': _where("{{ Dimension('order__status') }} = 'completed'"),
                    },
                },
            },
        },
        measures=[{'name': 'amount_count', 'agg': 'count', 'expr': 'amount'}],
        # Each order's amount, row by row: what the metric adds up, at another grain.
        models={'order_lines': 'select order_id, price * quantity * 1.1 as revenue from raw.orders'},
    )
    # AVG(x) is SUM(x) / COUNT(x), by the identity test; a count of a column that may be NULL is
    # not a count of rows, and is no more than a note.
    assert project.check_sql('select avg(amount) as mean_amount from main.orders').findings == []
    for query in (
        'select count(*) as amounts from main.orders',
        'select count(order_id) as amounts from main.orders',
    ):
        assert [(f.rule, f.severity) for f in project.check_sql(query).findings] == [
            ('formula-differs', 'info')
        ]
    # The metric's filter written into each aggregate is the query's WHERE written elsewhere.
    assert (
        project.check_sql(
            "select sum(amount) / count(amount) as completed_mean from main.orders where status = 'completed'"
        ).findings
        == []
    )
    compared = sorted(c.b.label for c in project.conflicts().conflicts if c.a.metric)
    assert compared == ['agreed.revenue', 'finance.revenue']


def test_labels_that_differ_in_punctuation_are_two_terms(tmp_path: Path) -> None:
    project = make_project(
        tmp_path,
        metrics={
            'revenue': {
                'label': 'Revenue',
                'type': 'simple',
                'type_params': {'measure': {'name': 'order_total'}},
            },
            'revenue_pct': {
                'label': 'Revenue %',
                'type': 'ratio',
                'type_params': {'numerator': {'name': 'revenue'}, 'denominator': {'name': 'revenue'}},
            },
        },
    )
    terms = {n.name: n for n in project.graph.nodes.values() if n.kind == 'term'}
    assert terms['revenue_pct'].attrs['synonyms'] == ['Revenue %']
    assert 'Revenue' in terms
    assert not [w for w in project.graph.warnings if 'already defined' in w]


def _chain(n: int, expr: str, aliases: list[str]) -> dict[str, Any]:
    """A simple metric ``base`` and ``n`` derived metrics, each reading the one before it once for
    each alias."""
    metrics: dict[str, Any] = {
        'base': {'type': 'simple', 'type_params': {'measure': {'name': 'order_total'}}}
    }
    previous = 'base'
    for i in range(n):
        metrics[f'm{i:04d}'] = {
            'type': 'derived',
            'type_params': {'expr': expr, 'metrics': [{'name': previous, 'alias': a} for a in aliases]},
        }
        previous = f'm{i:04d}'
    return metrics


def test_a_metric_reading_its_input_twice_at_each_level_stays_small(tmp_path: Path) -> None:
    import time

    started = time.perf_counter()
    project = make_project(tmp_path, _chain(16, 'x + y', ['x', 'y']))
    # Each level doubles the formula: past the bound there is none, and a warning says so.
    assert time.perf_counter() - started < 20
    graph = project.graph
    assert attrs(graph, 'm0000')['formula'] == '(SUM(orders.amount)) + (SUM(orders.amount))'
    assert 'formula' not in attrs(graph, 'm0015')
    [warned] = [w for w in graph.warnings if 'SQL nodes, more than the 4000' in w]
    first = warned.split("derived '")[1].split("'")[0]
    assert 'formula' not in attrs(graph, first)
    assert 'formula' in attrs(graph, f'm{int(first[1:]) - 1:04d}')
    stated = [n for n in graph.nodes.values() if n.kind == 'term' and n.attrs.get('formula')]
    assert max(len(n.attrs['formula']) for n in stated) < 100_000


def test_a_long_chain_of_metrics_and_a_cycle_have_no_formula(tmp_path: Path) -> None:
    metrics = _chain(1000, 'x * 1', ['x'])
    metrics |= {
        'a': {'type': 'derived', 'type_params': {'expr': 'b + 1', 'metrics': [{'name': 'b'}]}},
        'b': {
            'type': 'derived',
            'type_params': {'expr': 'a + base', 'metrics': [{'name': 'a'}, {'name': 'base'}]},
        },
        'r': {'type': 'ratio', 'type_params': {'numerator': {'name': 'r'}, 'denominator': {'name': 'base'}}},
        'on_a': {'type': 'derived', 'type_params': {'expr': 'a', 'metrics': [{'name': 'a'}]}},
    }
    project = make_project(tmp_path, metrics)
    graph = project.graph
    assert attrs(graph, 'm0000')['formula'] == '(SUM(orders.amount)) * 1'
    # Nested deeper than Konstruct states: no formula, and nothing raised.
    assert 'formula' not in attrs(graph, 'm0999')
    [warned] = [w for w in graph.warnings if 'levels deep, more than the 120' in w]
    first = warned.split("derived '")[1].split("'")[0]
    assert 'formula' in attrs(graph, f'm{int(first[1:]) - 1:04d}')
    for name in ('a', 'b', 'r', 'on_a'):
        assert 'formula' not in attrs(graph, name)
    assert {w.split(': ')[2] for w in graph.warnings if 'made of itself' in w} == {
        "derived 'a'",
        "derived 'b'",
        "ratio 'r'",
    }


def test_a_placeholder_no_name_gave_is_not_read(tmp_path: Path) -> None:
    forged = {
        'forged': "__konstruct_ref_9999__ = 'a'",
        'built': "{{ '__konstruct_ref_' ~ 9999 ~ '__' }} = 'a'",
    }
    project = make_project(
        tmp_path,
        {
            name: {
                'type': 'simple',
                'type_params': {'measure': {'name': 'order_total'}},
                'filter': _where(text),
            }
            for name, text in forged.items()
        },
    )
    for name, text in forged.items():
        assert attrs(project.graph, name)['unread_filters'] == [text]
        assert 'filters' not in attrs(project.graph, name)


@pytest.mark.parametrize(
    'template',
    [
        "{{ Dimension('order__status') }} = '{{ var('region', 'eu') }}'",
        "{{ Dimension('order__status') }} = '{{ env_var('HOME', 'x') }}'",
        "{{ Dimension('order__status') }} = '{{ run_query('select 1') }}'",
        "{{ adapter.get_relation('a', 'b', 'c') }} = 1",
        "{{ dbt_utils.star('x') }} = 1",
        "{{ Dimension('order__status') }} = '{{ shop_macro() }}'",
        "{{ Dimension('order__status') }} = '{{ nothing_defined }}'",
        "{{ Dimension('order__status') }} = '{{ ''.__class__ }}'",
        "{% for i in range(20000) %}{{ Dimension('order__status') }} = 'a' AND {% endfor %}1 = 1",
        ' AND '.join(["{{ Dimension('order__status') }} = 'a'"] * 200),
    ],
)
def test_a_filter_renders_with_only_the_semantic_layers_functions(tmp_path: Path, template: str) -> None:
    write_project(
        tmp_path,
        {
            'm': {
                'type': 'simple',
                'type_params': {'measure': {'name': 'order_total'}},
                'filter': _where(template),
            }
        },
    )
    # A package's macro and the project's own: neither is seen by a filter.
    for macros in (tmp_path / 'macros', tmp_path / 'dbt_packages' / 'dbt_utils' / 'macros'):
        macros.mkdir(parents=True)
        (macros / 'm.sql').write_text(
            '{% macro shop_macro() %}completed{% endmacro %}{% macro star(x) %}status{% endmacro %}'
        )
    (tmp_path / 'dbt_project.yml').write_text('name: shop\nprofile: shop\nvars:\n  region: eu\n')
    project = Project(tmp_path)
    project.build(run_dbt=False)
    assert attrs(project.graph, 'm')['unread_filters'] == [template]
    assert 'filters' not in attrs(project.graph, 'm')


def test_a_semi_additive_measure_has_no_formula_and_holds_no_column(tmp_path: Path) -> None:
    project = make_project(
        tmp_path,
        {
            'balance': {'type': 'simple', 'type_params': {'measure': {'name': 'balance'}}},
            'balance_share': {
                'type': 'ratio',
                'type_params': {'numerator': {'name': 'balance'}, 'denominator': {'name': 'orders_placed'}},
            },
            'orders_placed': {'type': 'simple', 'type_params': {'measure': {'name': 'order_count'}}},
        },
        measures=[
            {
                'name': 'balance',
                'agg': 'sum',
                'expr': 'amount',
                'non_additive_dimension': {'name': 'ordered_at', 'window_choice': 'max'},
            },
            {
                'name': 'unattached_balance',
                'agg': 'sum',
                'expr': 'amount',
                'non_additive_dimension': {'name': 'ordered_at', 'window_choice': 'min'},
            },
        ],
    )
    graph = project.graph
    for name in ('balance', 'balance_share', 'unattached_balance'):
        assert 'formula' not in attrs(graph, name)
    assert defines(graph, 'balance') == [('orders.amount', 'input')]
    assert defines(graph, 'unattached_balance') == [('orders.amount', 'input')]


def test_a_measures_own_time_dimension_is_metric_time(tmp_path: Path) -> None:
    project = make_project(
        tmp_path,
        {
            'recent': {
                'type': 'simple',
                'type_params': {'measure': {'name': 'by_shipping'}},
                'filter': _where("{{ TimeDimension('metric_time', 'day') }} >= '2024-01-01'"),
            }
        },
        measures=[
            {'name': 'by_shipping', 'agg': 'sum', 'expr': 'amount', 'agg_time_dimension': 'shipped_at'}
        ],
        models={
            'orders': 'select order_id, customer_id, status, ordered_at, ordered_at + 1 as shipped_at, amount from main.stg_orders'
        },
    )
    assert attrs(project.graph, 'recent')['filters'] == [
        "DATE_TRUNC('DAY', orders.shipped_at) >= '2024-01-01'"
    ]


def test_an_ossie_metric_of_the_same_name_wins(tmp_path: Path) -> None:
    write_project(tmp_path)
    (tmp_path / 'shop.ossie.yaml').write_text(
        'version: "0.2.0.dev0"\n'
        'name: shop\n'
        'datasets:\n'
        '  - name: orders\n'
        '    source: shop.main.orders\n'
        '    fields:\n'
        '      - {name: amount, expression: {sql: amount}}\n'
        'metrics:\n'
        '  - {name: Revenue, expression: {sql: SUM(orders.amount)}}\n'
    )
    project = Project(tmp_path)
    project.build(run_dbt=False)
    term = project.graph.nodes['term.revenue']
    assert 'dbt' not in term.origins
    assert any("simple 'revenue' has the name of a term already defined" in w for w in project.graph.warnings)


@pytest.fixture(scope='module')
def two_projects(tmp_path_factory: pytest.TempPathFactory) -> Project:
    """Two dbt projects of one repository, each declaring revenue over relations of the same names
    (``shop.main.orders`` in both), each with a model of its own that computes it another way."""
    root = tmp_path_factory.mktemp('two')
    write_project(root / 'east', name='east')
    write_project(
        root / 'west',
        {
            **METRICS,
            # West's revenue leaves out returns, as west's finance does.
            'revenue': {
                **METRICS['revenue'],
                'filter': _where("{{ Dimension('order__status') }} <> 'returned'"),
            },
        },
        name='west',
        models={
            'finance': (
                'select customer_id, sum(price * quantity) as revenue from raw.orders '
                "where status <> 'returned' group by customer_id"
            ),
            'agreed': (
                'select customer_id, sum(price * quantity) as revenue from raw.orders '
                "where status <> 'returned' group by customer_id"
            ),
        },
    )
    project = Project(root)
    project.build(run_dbt=False)
    return project


def test_each_project_declares_its_own_terms(two_projects: Project) -> None:
    graph = two_projects.graph
    revenue = sorted((n.id, n.attrs['dbt_project']) for n in graph.nodes.values() if n.name == 'Revenue')
    assert revenue == [('term.revenue.east', 'east'), ('term.revenue.west', 'west')]
    assert not [w for w in graph.warnings if 'already defined' in w]
    # Each holds its own project's column.
    assert [e.target for e in graph.out_edges('term.revenue.east', 'defines') if not e.attrs.get('role')] == [
        'model.east.orders#amount'
    ]


def test_a_metric_is_compared_only_within_its_project(two_projects: Project) -> None:
    found = [(c.a.column, c.b.column) for c in two_projects.conflicts().conflicts if c.a.metric]
    # West's finance agrees with west's metric; east's finance does not agree with east's, and
    # neither project's metric is compared with the other's models, which would disagree.
    assert found == [('model.east.orders#amount', 'model.east.finance#revenue')]
    [conflict] = [c for c in two_projects.conflicts().conflicts if c.a.metric]
    assert conflict.a.composed == 'SUM(orders.price * orders.quantity)'


def test_check_sql_compares_a_query_with_the_metric_of_its_own_project(two_projects: Project) -> None:
    found = two_projects.check_sql(
        "select customer_id, sum(amount * 0.9) as revenue from main.orders where status = 'completed' group by 1"
    ).findings
    assert [(f.rule, f.term) for f in found] == [('formula-differs', 'Revenue')]
    # The query reads one project's orders, so the other's metric, with another filter, is not
    # required of it.
    project = 'east' if '(east/models/metrics.yml)' in found[0].message else 'west'
    kept = "where status <> 'returned'" if project == 'west' else "where status = 'completed'"
    assert two_projects.check_sql(f'select sum(amount) as revenue from main.orders {kept}').findings == []


CUSTOMERS: dict[str, Any] = {
    'customers': {
        'name': 'customers',
        'original_file_path': 'models/semantic.yml',
        'depends_on': {'nodes': ['model.shop.cust']},
        'primary_entity': None,
        'defaults': None,
        'entities': [{'name': 'customer', 'type': 'primary', 'expr': 'customer_id'}],
        'dimensions': [{'name': 'tier', 'type': 'categorical'}],
        'measures': [],
    }
}


def test_a_ratio_of_row_counts_of_two_semantic_models_has_no_formula(tmp_path: Path) -> None:
    # SUM(1) over SUM(1) does not say whose rows each counts: a query of one table's rows is not it.
    customers = copy.deepcopy(CUSTOMERS)
    customers['customers']['measures'] = [{'name': 'customer_rows', 'agg': 'sum', 'expr': '1'}]
    project = make_project(
        tmp_path,
        {
            'n_orders': {'type': 'simple', 'type_params': {'measure': {'name': 'order_rows'}}},
            'n_customers': {'type': 'simple', 'type_params': {'measure': {'name': 'customer_rows'}}},
            'orders_per_customer': {
                'type': 'ratio',
                'type_params': {'numerator': {'name': 'n_orders'}, 'denominator': {'name': 'n_customers'}},
            },
            'revenue_per_customer': {
                'type': 'ratio',
                'type_params': {'numerator': {'name': 'revenue'}, 'denominator': {'name': 'n_customers'}},
            },
            'revenue': {'type': 'simple', 'type_params': {'measure': {'name': 'order_total'}}},
            'revenue_per_order': {
                'type': 'ratio',
                'type_params': {'numerator': {'name': 'revenue'}, 'denominator': {'name': 'n_orders'}},
            },
        },
        measures=[{'name': 'order_rows', 'agg': 'sum', 'expr': '1'}],
        semantic_models=customers,
        models={
            'cust': 'select campaign_id as customer_id, cast(revenue as varchar) as tier from raw.campaigns'
        },
    )
    for name in ('orders_per_customer', 'revenue_per_customer'):
        assert 'formula' not in attrs(project.graph, name), name
        assert 'metric_expression' not in attrs(project.graph, name), name
    # Of one semantic model's rows, the count is of those rows.
    assert (
        attrs(project.graph, 'revenue_per_order')['formula'] == '(SUM(orders.amount)) / NULLIF((SUM(1)), 0)'
    )


@pytest.fixture(scope='module')
def tiers(tmp_path_factory: pytest.TempPathFactory) -> Project:
    """Revenue of gold customers: a filter on a dimension of another semantic model, which the
    metric reaches through the customer entity."""
    return make_project(
        tmp_path_factory.mktemp('tiers'),
        {
            'gold_revenue': {
                'type': 'simple',
                'type_params': {'measure': {'name': 'order_total'}},
                'filter': _where("{{ Dimension('customer__tier') }} = 'gold'"),
            }
        },
        semantic_models=CUSTOMERS,
        models={
            'cust': 'select campaign_id as customer_id, cast(revenue as varchar) as tier from raw.campaigns',
            'gold': (
                'select o.customer_id, sum(o.amount) as gold_revenue from main.orders o '
                "join main.cust c on o.customer_id = c.customer_id where c.tier = 'gold' group by 1"
            ),
            'allrev': 'select customer_id, sum(amount) as gold_revenue from main.orders group by 1',
        },
    )


def test_a_filter_through_an_entity_joins_the_other_semantic_model(tiers: Project) -> None:
    term = attrs(tiers.graph, 'gold_revenue')
    assert term['filters'] == ["cust.tier = 'gold'"]
    assert term['joins'] == ['orders.customer_id = cust.customer_id']
    # The primary entity's column is one row of its model per value.
    assert tiers.graph.nodes['model.shop.cust#customer_id'].attrs['semantic_key'] is True
    # The model that joins the customers as the metric does is no conflict; the one that keeps every
    # customer is.
    found = [
        (c.b.label, sorted(d.kind for d in c.differences)) for c in tiers.conflicts().conflicts if c.a.metric
    ]
    assert found == [('allrev.gold_revenue', ['filter', 'join'])]
    correct = tiers.check_sql(
        'select o.customer_id, sum(o.amount) as gold_revenue from main.orders o join main.cust c '
        "on o.customer_id = c.customer_id where c.tier = 'gold' group by 1"
    )
    assert correct.findings == []
    missing = tiers.check_sql('select customer_id, sum(amount) as gold_revenue from main.orders group by 1')
    assert [f.rule for f in missing.findings] == ['missing-filter']


def test_a_rollup_of_the_metric_at_another_grain_is_no_conflict(tmp_path: Path) -> None:
    project = make_project(
        tmp_path,
        {'revenue': {'type': 'simple', 'type_params': {'measure': {'name': 'order_total'}}}},
        models={
            'daily': 'select ordered_at, sum(amount) as revenue from main.orders group by 1',
            'monthly': (
                "select date_trunc('month', ordered_at) as month, round(sum(revenue), 2) as revenue "
                'from main.daily group by 1'
            ),
            'per_customer': (
                'select customer_id, cast(coalesce(sum(amount), 0) as decimal(18, 2)) as revenue '
                'from main.orders group by 1'
            ),
            # Not a rollup: the completed orders only.
            'completed': "select ordered_at, sum(amount) as revenue from main.orders where status = 'completed' group by 1",
        },
    )
    found = {c.b.label: c for c in project.conflicts().conflicts if c.a.metric}
    # The metric at another grain: listed with --all as a grain pair, never as a likely conflict.
    for label in ('daily.revenue', 'monthly.revenue', 'per_customer.revenue'):
        if label in found:
            assert (found[label].kind, found[label].confident) == ('grain', False), label
    assert 'monthly.revenue' in found
    assert found['completed.revenue'].kind == 'measure'
    assert [d.kind for d in found['completed.revenue'].differences] == ['filter']
    for conflict in project.conflicts().conflicts:
        # A wrapper that keeps the value is no other aggregation.
        assert not [d for d in conflict.differences if d.kind == 'aggregation' and 'none' in d.detail]


def test_a_metric_against_another_formula_at_another_grain_is_a_measure_pair(tmp_path: Path) -> None:
    # A constant factor, or rows of another source added by a union, is another number at any
    # grain, not the metric rolled up.
    project = make_project(
        tmp_path,
        {'revenue': {'type': 'simple', 'type_params': {'measure': {'name': 'order_total'}}}},
        models={
            'pence': 'select customer_id, sum(amount) * 100 as revenue from main.orders group by 1',
            'net': 'select customer_id, sum(amount) / 1.2 as revenue from main.orders group by 1',
            'doubled': 'select ordered_at, round(sum(amount) * 2, 2) as revenue from main.orders group by 1',
            'merged': (
                'select customer_id, sum(amount) as revenue from (select customer_id, amount from main.orders '
                'union all select customer_id, price as amount from raw.orders) x group by 1'
            ),
            'daily': 'select ordered_at, sum(amount) as revenue from main.orders group by 1',
            'monthly': (
                "select date_trunc('month', ordered_at) as month, sum(revenue) * 100 as revenue "
                'from main.daily group by 1'
            ),
        },
    )
    found = {c.b.label: c for c in project.conflicts().conflicts if c.a.metric}
    for label in ('pence.revenue', 'net.revenue', 'doubled.revenue', 'merged.revenue', 'monthly.revenue'):
        assert found[label].kind == 'measure', label
        assert [d.kind for d in found[label].differences] == ['formula'], label
    if 'daily.revenue' in found:
        assert found['daily.revenue'].kind == 'grain'


@pytest.fixture(scope='module')
def counts(tmp_path_factory: pytest.TempPathFactory) -> Project:
    """Counts and averages a query can write other ways."""
    completed = _where("{{ Dimension('order__status') }} = 'completed'")
    return make_project(
        tmp_path_factory.mktemp('counts'),
        {
            'customer_orders': {'type': 'simple', 'type_params': {'measure': {'name': 'with_customer'}}},
            'total': {'type': 'simple', 'type_params': {'measure': {'name': 'order_total'}}},
            'rows': {'type': 'simple', 'type_params': {'measure': {'name': 'row_count'}}},
            'mean_over_rows': {
                'type': 'ratio',
                'type_params': {'numerator': {'name': 'total'}, 'denominator': {'name': 'rows'}},
            },
            'amounts': {'type': 'simple', 'type_params': {'measure': {'name': 'amount_count'}}},
            'quantities': {'type': 'simple', 'type_params': {'measure': {'name': 'quantity_count'}}},
            'completed_orders': {
                'type': 'simple',
                'type_params': {'measure': {'name': 'order_rows'}},
                'filter': completed,
            },
            'big_order_count': {'type': 'simple', 'type_params': {'measure': {'name': 'big'}}},
            'completed_mean': {'type': 'simple', 'type_params': {'measure': {'name': 'completed_amount'}}},
            'completed_rows': {
                'type': 'simple',
                'type_params': {'measure': {'name': 'row_count'}},
                'filter': completed,
            },
            'distinct_completed': {
                'type': 'simple',
                'type_params': {'measure': {'name': 'order_count'}},
                'filter': completed,
            },
            'done_orders': {
                'type': 'simple',
                'type_params': {'measure': {'name': 'order_rows'}},
                'filter': _where("{{ Dimension('order__is_completed') }}"),
            },
            'buyers': {'type': 'simple', 'type_params': {'measure': {'name': 'customer_count'}}},
        },
        measures=[
            {'name': 'with_customer', 'agg': 'count', 'expr': 'customer_id'},
            {'name': 'order_rows', 'agg': 'count', 'expr': 'order_id'},
            {'name': 'row_count', 'agg': 'count', 'expr': '1'},
            {'name': 'amount_count', 'agg': 'count', 'expr': 'amount'},
            {'name': 'quantity_count', 'agg': 'count', 'expr': 'quantity'},
            {'name': 'big', 'agg': 'sum', 'expr': 'case when amount > 100 then 1 else 0 end'},
            {
                'name': 'completed_amount',
                'agg': 'average',
                'expr': "case when status = 'completed' then amount end",
            },
        ],
        models={
            'orders': (
                'select order_id, customer_id, status, ordered_at, amount, quantity, '
                "status = 'completed' as is_completed from main.stg_orders"
            ),
            'stg_orders': (
                'select order_id, customer_id, status, ordered_at, quantity, price * quantity as amount '
                'from raw.orders'
            ),
        },
        tests={'quantity_not_null': {'model': 'orders', 'column': 'quantity', 'test': 'not_null'}},
    )


@pytest.mark.parametrize(
    ('query', 'column'),
    [
        ('select count(*) as customer_orders from main.orders', 'orders.customer_id'),
        # The order is the primary entity, never NULL; the customer may be.
        ('select count(order_id) as customer_orders from main.orders', 'orders.customer_id'),
        # The amount is NULL where the raw order's price is: its quantity has a not_null test.
        ('select avg(amount) as mean_over_rows from main.orders', 'orders.price'),
        ('select count(*) as amounts from main.orders', 'orders.price'),
    ],
)
def test_a_count_of_a_column_that_may_be_null_is_not_a_count_of_rows(
    counts: Project, query: str, column: str
) -> None:
    [finding] = counts.check_sql(query).findings
    assert finding.rule == 'formula-differs'
    assert finding.message.endswith(f'the same unless {column} is NULL')


def test_a_count_of_a_column_known_not_to_be_null_counts_rows(counts: Project) -> None:
    # A not_null test, or the primary entity.
    assert counts.check_sql('select count(*) as quantities from main.orders').findings == []
    assert counts.check_sql('select count(quantity) as rows from main.orders').findings == []
    assert counts.check_sql('select count(order_id) as rows from main.orders').findings == []


def test_equivalent_forms_of_a_count_and_an_average_are_the_same(counts: Project) -> None:
    assert (
        counts.check_sql('select count_if(amount > 100) as big_order_count from main.orders').findings == []
    )
    assert (
        counts.check_sql(
            "select avg(if(status = 'completed', amount, null)) as completed_mean from main.orders"
        ).findings
        == []
    )


def test_a_filter_clause_applies_the_filter(counts: Project) -> None:
    for metric, condition in (('completed_orders', "status = 'completed'"), ('done_orders', 'is_completed')):
        for counted in (
            f'count(*) filter (where {condition})',
            f'sum(case when {condition} then 1 else 0 end)',
        ):
            for query in (
                f'select customer_id, {counted} as {metric} from main.orders group by 1',
                f'with c as (select customer_id, coalesce({counted}, 0) as {metric} from main.orders group by 1) '
                f'select customer_id, {metric} from c',
            ):
                assert counts.check_sql(query).findings == [], query


@pytest.mark.parametrize(
    'query',
    [
        'select customer_id, sum(price * quantity) as revenue from raw.orders group by 1',
        'select sum(price) as revenue from raw.orders',
        'select sum(amount) as revenue from main.stg_orders',
    ],
)
def test_a_query_upstream_of_the_metric_is_checked_against_it(shop: Project, query: str) -> None:
    # Revenue keeps the completed orders: a query of the rows it is made of needs that too.
    assert 'missing-filter' in [f.rule for f in shop.check_sql(query).findings]


def test_the_model_a_metrics_semantic_model_reads_is_not_checked_against_it(tmp_path: Path) -> None:
    # The semantic model reads facts, whose revenue is each order's: the model's own SQL computes
    # the column the metric adds up, not another definition of it.
    facts = {
        'name': 'facts',
        'original_file_path': 'models/semantic.yml',
        'depends_on': {'nodes': ['model.shop.facts']},
        'primary_entity': None,
        'defaults': None,
        'entities': [{'name': 'customer', 'type': 'primary', 'expr': 'customer_id'}],
        'dimensions': [],
        'measures': [{'name': 'facts_revenue', 'agg': 'sum', 'expr': 'revenue'}],
    }
    sql = 'select customer_id, sum(price * quantity) as revenue from raw.orders group by 1'
    project = make_project(
        tmp_path,
        {'facts_revenue': {'type': 'simple', 'type_params': {'measure': {'name': 'facts_revenue'}}}},
        semantic_models={'facts': facts},
        models={'facts': sql},
    )
    assert [f for f in project.check_sql(sql).findings if f.term == 'facts_revenue'] == []


def test_a_ratio_divides_as_a_double_where_integers_divide_to_an_integer(shop: Project) -> None:
    from konstruct.inputs.dbt import semantic_layer
    from konstruct.semantics.metricflow import terms

    manifest = json.loads((shop.root / 'target' / 'manifest.json').read_text())
    layer = semantic_layer(manifest, lambda item: item.get('original_file_path'))
    by_dialect = {
        dialect: {t.metric: t.formula for t in terms(shop.graph, layer, dialect, frozenset())[0]}[
            'average_order_value'
        ]
        for dialect in ('postgres', 'duckdb')
    }
    assert by_dialect['postgres'] == (
        "CAST((SUM(CASE WHEN orders.status = 'completed' THEN orders.amount END)) AS DOUBLE PRECISION) / "
        "NULLIF((COUNT(DISTINCT CASE WHEN orders.status = 'completed' THEN orders.order_id END)), 0)"
    )
    assert str(by_dialect['duckdb']).startswith('(SUM(')


def test_check_sql_shows_the_brackets_a_formula_needs(shop: Project) -> None:
    [finding] = shop.check_sql(
        "select sum(amount * (1 - order_id)) as revenue from main.orders where status = 'completed'"
    ).findings
    assert 'as SUM(orders.amount * (1 - orders.order_id)),' in finding.message


SEMANTIC_YAML = """\
semantic_models:
  - name: orders
    model: ref('orders')
    defaults:
      agg_time_dimension: ordered_at
    entities:
      - {name: order, type: primary, expr: order_id}
      - {name: customer, type: foreign, expr: customer_id}
    dimensions:
      - {name: status, type: categorical}
      - name: ordered_at
        type: time
        type_params: {time_granularity: day}
    measures:
      - {name: order_total, agg: sum, expr: amount, description: 'Every order, priced.'}
      - {name: order_count, agg: count_distinct, expr: order_id, create_metric: true}
      - name: balance
        agg: sum
        expr: amount
        non_additive_dimension: {name: ordered_at, window_choice: max}
  - name: customers
    model: ref('customers')
    entities:
      - {name: customer, type: primary, expr: customer_id}
    dimensions:
      - {name: tier, type: categorical}

metrics:
  - name: revenue
    label: Revenue
    description: What completed orders brought in.
    type: simple
    type_params:
      measure: order_total
    filter: "{{ Dimension('order__status') }} = 'completed'"
  - name: gold_revenue
    type: simple
    type_params:
      measure:
        name: order_total
        filter:
          - "{{ Dimension('customer__tier') }} = 'gold'"
  - name: average_order_value
    type: ratio
    type_params:
      numerator: revenue
      denominator:
        name: order_count
        filter: "{{ Dimension('order__status') }} = 'completed'"
  - name: revenue_per_order
    type: derived
    type_params:
      expr: rev / cnt
      metrics:
        - {name: revenue, alias: rev}
        - name: order_count
          alias: cnt
  - name: running_revenue
    type: cumulative
    type_params:
      measure: order_total
      cumulative_type_params: {window: 7 days}

exposures:
  - name: weekly_report
    type: dashboard
    owner: {name: Finance, email: finance@example.com}
    depends_on:
      - ref('orders')
      - ref('customers')
"""


@pytest.mark.dbt
def test_the_semantic_layer_is_read_from_yaml_as_dbt_reads_it(tmp_path: Path) -> None:
    """A build from the project's files at a commit (without the semantic layer dbt's manifest has
    today) gives the semantic layer and the exposures the manifest gives."""
    import subprocess

    from konstruct.core import jsonio
    from konstruct.inputs import dbt as dbt_input
    from konstruct.inputs.dbt_commit import manifest_at

    executable = dbt_executable()
    if executable is None:
        pytest.skip('dbt is not installed')
    root = tmp_path / 'shop'
    (root / 'models').mkdir(parents=True)
    (root / 'dbt_project.yml').write_text('name: shop\nprofile: shop\nversion: "1.0"\nconfig-version: 2\n')
    (root / 'profiles.yml').write_text(
        'shop:\n  target: dev\n  outputs:\n    dev:\n      type: duckdb\n      path: shop.duckdb\n'
    )
    models = {
        'orders': "select 1 as order_id, 2 as customer_id, 'completed' as status, "
        "date '2024-01-01' as ordered_at, 10.0 as amount",
        'customers': "select 2 as customer_id, 'gold' as tier",
        'metricflow_time_spine': "select date '2024-01-01' as date_day",
    }
    for name, sql in models.items():
        (root / 'models' / f'{name}.sql').write_text(sql)
    (root / 'models' / 'semantic.yml').write_text(SEMANTIC_YAML)
    (root / 'models' / 'time_spine.yml').write_text(
        'models:\n  - name: metricflow_time_spine\n    time_spine:\n      standard_granularity_column: date_day\n'
        '    columns:\n      - name: date_day\n        granularity: day\n'
    )
    env = {**os.environ, 'DBT_PROFILES_DIR': str(root), 'DBT_SEND_ANONYMOUS_USAGE_STATS': 'false'}
    subprocess.run([executable, 'parse', '--quiet'], cwd=root, env=env, check=True)
    manifest = json.loads((root / 'target' / 'manifest.json').read_text())
    project = dbt_input.read_project(root)
    assert project is not None
    # Today's manifest without the sections the YAML declares: what a commit's files must give.
    bare = {k: v for k, v in manifest.items() if k not in ('semantic_models', 'metrics', 'exposures')}
    at = manifest_at(bare, None, project, list).manifest

    def layer(given: dict[str, Any]) -> dict[str, Any]:
        sections = {k: given.get(k) or {} for k in ('semantic_models', 'metrics')}
        read = dbt_input.semantic_layer(sections, lambda item: item.get('original_file_path'))
        # dbt 1.12 labels a metric with its name where it has no label, which is no label.
        for metric in read['metrics']:
            metric['label'] = None if metric['label'] == metric['name'] else metric['label']
        return read

    mine, theirs = layer(at), layer(manifest)
    assert [m['name'] for m in mine['metrics']] == [m['name'] for m in theirs['metrics']]
    for a, b in zip(mine['metrics'], theirs['metrics'], strict=True):
        assert a == b, a['name']
    assert mine == theirs
    assert layer(manifest)['metrics']
    [exposure] = at['exposures'].values()
    assert sorted(exposure['depends_on']['nodes']) == sorted(
        manifest['exposures']['exposure.shop.weekly_report']['depends_on']['nodes']
    )

    def terms_of(path: Path) -> dict[str, Any]:
        built = Project(path)
        built.build(run_dbt=False, warehouses=False)
        graph = built.graph
        found: dict[str, Any] = {
            n.id: (
                n.name,
                n.attrs.get('formula'),
                n.attrs.get('filters'),
                sorted(e.target for e in graph.out_edges(n.id, 'defines')),
            )
            for n in graph.nodes.values()
            if n.kind in ('term', 'exposure')
        }
        found.update(
            {
                f'feeds {e.source}': e.target
                for e in graph.edges
                if e.kind == 'feeds' and e.target.startswith('exposure.')
            }
        )
        return found

    with_manifest = terms_of(root)
    jsonio.write_text(root / 'target' / 'manifest.json', jsonio.dumps(at))
    assert terms_of(root) == with_manifest
    assert {name for name, *_ in with_manifest.values() if isinstance(name, str)} >= {
        'Revenue',
        'weekly_report',
        'order_count',
    }


def test_verify_conflicts_runs_a_metric_at_the_other_sides_grain(tmp_path: Path) -> None:
    from konstruct.analysis.conflict_data import conflicts_on_data

    project = make_project(tmp_path)
    con = duckdb.connect(str(tmp_path / 'shop.duckdb'))
    con.execute(
        "insert into raw.orders values (1, 10, 'completed', 5, 2, '2024-01-01'), "
        "(2, 10, 'placed', 3, 1, '2024-01-02'), (3, 11, 'returned', 4, 1, '2024-01-03'), "
        "(4, 12, 'completed', 1, 1, '2024-01-04')"
    )
    con.close()
    conflicts = project.conflicts()
    chosen = [c for c in conflicts.conflicts if c.a.metric]
    conflicts.conflicts = chosen
    found = conflicts_on_data(
        project.graph, project.root, tmp_path / 'shop.duckdb', conflicts=conflicts, every=True
    )
    [pair] = found.pairs
    assert pair.skipped is None, pair.skipped
    # Revenue per customer, as the metric gives it from the completed orders, against finance's,
    # which keeps every order that is not returned: customer 10 has 10 and 13.
    assert (pair.term, pair.key, pair.matched, pair.differ) == ('Revenue', 'customer_id', 2, 1)
    assert pair.agrees is False


RATIOS = {
    'revenue': {'type': 'simple', 'label': 'Revenue', 'type_params': {'measure': {'name': 'order_total'}}},
    'orders_n': {'type': 'simple', 'label': 'Orders', 'type_params': {'measure': {'name': 'order_count'}}},
    'completed_n': {
        'type': 'simple',
        'type_params': {'measure': {'name': 'order_count'}},
        'filter': _where("{{ Dimension('order__status') }} = 'completed'"),
    },
    'aov': {
        'type': 'ratio',
        'label': 'Average order value',
        'type_params': {'numerator': {'name': 'revenue'}, 'denominator': {'name': 'orders_n'}},
    },
    'per_completed': {
        'type': 'ratio',
        'type_params': {'numerator': {'name': 'revenue'}, 'denominator': {'name': 'completed_n'}},
    },
}


def test_a_ratio_divides_by_no_zero_as_metricflow_does(tmp_path: Path) -> None:
    """MetricFlow divides a ratio by NULLIF(denominator, 0): a customer with no completed order has
    no revenue per completed order, where dividing by zero would give infinity or fail."""
    project = make_project(tmp_path, metrics=RATIOS)
    con = duckdb.connect(str(tmp_path / 'shop.duckdb'))
    con.execute(
        "insert into raw.orders values (1, 10, 'completed', 5, 2, '2024-01-01'), "
        "(2, 11, 'placed', 3, 1, '2024-01-02')"
    )
    con.execute('create table main.stg_orders as ' + MODELS['stg_orders'])
    con.execute('create table main.orders as ' + MODELS['orders'])
    expression = attrs(project.graph, 'per_completed')['metric_expression'].replace('shop.', '')
    rows = con.execute(f'select customer_id, {expression} from main.orders group by 1 order by 1').fetchall()
    con.close()
    assert rows == [(10, 10.0), (11, None)]


@pytest.mark.parametrize('denominator', ['nullif(count(distinct order_id), 0)', 'count(distinct order_id)'])
def test_check_sql_reads_a_ratio_divided_by_nullif_as_the_metric(tmp_path: Path, denominator: str) -> None:
    """A ratio written as MetricFlow writes it, over NULLIF(denominator, 0), is the metric's formula,
    as is one without, whose groups each have a row to count."""
    project = make_project(tmp_path, metrics=RATIOS)
    sql = (
        f'select customer_id, sum(amount) / {denominator} as average_order_value from main.orders group by 1'
    )
    assert [f for f in project.check_sql(sql).findings if f.term == 'Average order value'] == []


def test_verify_conflicts_says_why_a_grain_with_a_null_key_compares_totals(tmp_path: Path) -> None:
    from konstruct.analysis.conflict_data import conflicts_on_data

    project = make_project(tmp_path)
    con = duckdb.connect(str(tmp_path / 'shop.duckdb'))
    # An order of no customer: MetricFlow gives its revenue a group of its own, which no key matches.
    con.execute(
        "insert into raw.orders values (1, 10, 'completed', 5, 2, '2024-01-01'), "
        "(2, null, 'completed', 3, 1, '2024-01-02')"
    )
    con.close()
    conflicts = project.conflicts()
    conflicts.conflicts = [c for c in conflicts.conflicts if c.a.metric]
    [pair] = conflicts_on_data(
        project.graph, project.root, tmp_path / 'shop.duckdb', conflicts=conflicts, every=True
    ).pairs
    assert pair.key is None
    assert pair.unkeyed == 'customer_id is NULL on a row of orders.amount (Revenue)'
    assert pair.summary().startswith(
        'no column identifies the rows of both (customer_id is NULL on a row of orders.amount (Revenue)), '
        'so only the totals are compared'
    )


def test_a_metric_conflict_leads_the_findings(tmp_path: Path) -> None:
    # The project's own metric against a model that computes it another way is the first thing a
    # new user is shown, in one sentence that says what differs, before the data is read.
    project = make_project(tmp_path)
    [first, *rest] = project.findings().findings
    assert first.kind == 'conflict'
    assert first.subjects == ['orders.amount (Revenue)', 'finance.revenue']
    # What the SQL of each says, and how to see whether the numbers differ: nothing yet says they do.
    assert first.text == (
        "the dbt metric 'Revenue' (models/metrics.yml) keeps only the rows where orders.status = 'completed'; "
        "finance.revenue, named like it, keeps only the rows where orders.status <> 'returned'"
    )
    assert (first.action, first.command) == (
        'check whether the numbers differ on the data',
        'konstruct verify --conflicts',
    )
    assert [f.kind for f in rest][-1] == 'reach'
    con = duckdb.connect(str(tmp_path / 'shop.duckdb'))
    con.execute(
        "insert into raw.orders values (1, 10, 'completed', 5, 2, '2024-01-01'), "
        "(2, 10, 'placed', 3, 1, '2024-01-02')"
    )
    con.close()
    run = project.verify_conflicts(warehouse=tmp_path / 'shop.duckdb', every=True)
    assert any(p.term == 'Revenue' and p.agrees is False for p in run.pairs)
    [first, *_] = project.findings().findings
    assert first.subjects == ['orders.amount (Revenue)', 'finance.revenue']
    assert '; on the data, ' in first.text


def test_a_metric_conflict_names_the_aggregation_that_differs(tmp_path: Path) -> None:
    # A month's MRR as the largest daily value against the metric's sum of every day's: the
    # aggregation is the difference, whatever else differs.
    project = make_project(
        tmp_path,
        models={
            'monthly': (
                'select customer_id, max(price * quantity) as revenue from raw.orders '
                "where status = 'completed' and ordered_at <= current_date group by customer_id"
            )
        },
    )
    [first] = [f for f in project.findings().findings if 'monthly.revenue' in f.subjects]
    assert first.text == (
        "the dbt metric 'Revenue' (models/metrics.yml) takes the SUM; monthly.revenue, named like it, takes the MAX"
    )
    assert first.command == 'konstruct verify --conflicts'
    assert 'two ways' not in first.text and 'differ' not in first.text


def test_a_measure_of_a_column_its_model_lacks_is_warned_of_and_a_finding(tmp_path: Path) -> None:
    project = make_project(
        tmp_path,
        metrics={
            'total_revenue': {
                'label': 'Total Revenue',
                'type': 'simple',
                'type_params': {'measure': {'name': 'revenue_total'}},
            },
            'orders_placed': {'type': 'simple', 'type_params': {'measure': {'name': 'order_count'}}},
        },
        # Neither column is one of orders': the semantic model was written for another model.
        measures=[
            {'name': 'revenue_total', 'agg': 'sum', 'expr': 'total_amount'},
            {'name': 'invoices', 'agg': 'count_distinct', 'expr': 'coalesce(invoice_id, order_id)'},
        ],
    )
    warned = [w for w in project.graph.warnings if 'does not have' in w]
    assert warned == [
        "dbt: models/metrics.yml: simple 'total_revenue': its expression 'total_amount' reads "
        'total_amount, which orders does not have; it has no formula',
        "dbt: models/semantic.yml: measure 'invoices': its expression 'coalesce(invoice_id, order_id)' "
        'reads invoice_id, which orders does not have; it has no formula',
    ]
    [found] = [f for f in project.findings().findings if f.kind == 'definition']
    assert found.text == (
        "the dbt metric 'Total Revenue' (models/metrics.yml) reads total_amount, which orders does "
        'not have, so it has no formula; 1 more term of the semantic layer reads a column its model lacks'
    )
    assert found.command == "konstruct define 'Total Revenue'"
    shown = str(project.define('Total Revenue'))
    assert 'formula      none: it reads total_amount, which its model does not have' in shown


@pytest.mark.parametrize(
    'sql',
    [
        # A star over a relation the graph does not know: the columns are its YAML's and the one named.
        'select *, 1 as one from ext.unknown_orders',
        'select o.*, s.status as s2 from ext.unknown_orders o join main.stg_orders s on s.order_id = o.order_id',
        'select * from ext.unknown_orders',
    ],
)
def test_a_measure_of_a_model_whose_columns_are_not_all_known_does_not_lack_one(
    tmp_path: Path, sql: str
) -> None:
    project = make_project(
        tmp_path,
        metrics={'revenue': {'type': 'simple', 'type_params': {'measure': {'name': 'order_total'}}}},
        models={'orders': sql},
        tests={'orders_id_unique': {'model': 'orders', 'column': 'order_id', 'test': 'unique'}},
    )
    assert [w for w in project.graph.warnings if 'does not have' in w] == []
    assert all(not n.attrs.get('lacking_columns') for n in project.graph.nodes.values() if n.kind == 'term')
    assert [f for f in project.findings().findings if f.kind == 'definition'] == []


def test_a_metric_pair_that_differs_only_in_grain_is_no_finding(tmp_path: Path) -> None:
    project = make_project(
        tmp_path,
        # Revenue per customer of the completed orders: the metric at another grain.
        models={
            'finance': (
                'select customer_id, sum(amount) as revenue from main.orders '
                "where status = 'completed' group by customer_id"
            )
        },
    )
    assert not [f for f in project.findings().findings if f.kind == 'conflict']


def test_a_count_of_a_computed_key_counts_rows(tmp_path: Path) -> None:
    project = make_project(
        tmp_path,
        {'order_rows': {'type': 'simple', 'type_params': {'measure': {'name': 'keys'}}}},
        measures=[{'name': 'keys', 'agg': 'count', 'expr': 'order_id'}],
        # A surrogate key: the primary entity, so never NULL, though its formula does not show it.
        models={
            'orders': (
                'select md5(cast(order_id as varchar)) as order_id, customer_id, status, ordered_at, amount '
                'from main.stg_orders'
            )
        },
    )
    assert project.check_sql('select count(*) as order_rows from main.orders').findings == []
    assert (
        project.check_sql('select customer_id, count(*) as order_rows from main.orders group by 1').findings
        == []
    )


NEWER_SPEC_YAML = """\
models:
  - name: orders
    semantic_model:
      enabled: true
    agg_time_dimension: ordered_at
    columns:
      - name: order_id
        entity: {type: primary, name: order}
      - name: customer_id
        entity: {type: foreign, name: customer}
      - name: status
        dimension: {type: categorical}
      - name: ordered_at
        granularity: day
        dimension: {type: time}
    metrics:
      - name: revenue
        label: Revenue
        type: simple
        agg: sum
        expr: amount
        filter: "{{ Dimension('order__status') }} = 'completed'"
      - name: order_count
        type: simple
        agg: count_distinct
        expr: order_id
  - name: metricflow_time_spine
    time_spine:
      standard_granularity_column: date_day
    columns:
      - name: date_day
        granularity: day

metrics:
  - name: average_order_value
    type: ratio
    numerator: revenue
    denominator: order_count
  - name: running_revenue
    type: cumulative
    input_metric: revenue
"""


@pytest.mark.dbt
def test_the_newer_specs_semantic_layer_is_read_from_yaml_as_dbt_reads_it(tmp_path: Path) -> None:
    """dbt's newer spec, a semantic model declared in its model's own entry and the metrics over it
    beside it: read from the YAML as dbt's manifest gives it."""
    import subprocess

    from konstruct.inputs import dbt as dbt_input
    from konstruct.inputs.dbt_commit import manifest_at

    executable = dbt_executable()
    if executable is None:
        pytest.skip('dbt is not installed')
    root = tmp_path / 'shop'
    (root / 'models').mkdir(parents=True)
    (root / 'dbt_project.yml').write_text('name: shop\nprofile: shop\nversion: "1.0"\nconfig-version: 2\n')
    (root / 'profiles.yml').write_text(
        'shop:\n  target: dev\n  outputs:\n    dev:\n      type: duckdb\n      path: shop.duckdb\n'
    )
    (root / 'models' / 'orders.sql').write_text(
        "select 1 as order_id, 2 as customer_id, 'completed' as status, date '2024-01-01' as ordered_at, "
        '10.0 as amount'
    )
    (root / 'models' / 'metricflow_time_spine.sql').write_text("select date '2024-01-01' as date_day")
    (root / 'models' / 'orders.yml').write_text(NEWER_SPEC_YAML)
    env = {**os.environ, 'DBT_PROFILES_DIR': str(root), 'DBT_SEND_ANONYMOUS_USAGE_STATS': 'false'}
    done = subprocess.run([executable, 'parse', '--quiet'], cwd=root, env=env, check=False)
    if done.returncode != 0:
        pytest.skip("this dbt does not read the newer spec's semantic layer")
    manifest = json.loads((root / 'target' / 'manifest.json').read_text())
    project = dbt_input.read_project(root)
    assert project is not None
    bare = {k: v for k, v in manifest.items() if k not in ('semantic_models', 'metrics', 'exposures')}
    at = manifest_at(bare, None, project, list).manifest

    def layer(given: dict[str, Any]) -> dict[str, Any]:
        sections = {k: given.get(k) or {} for k in ('semantic_models', 'metrics')}
        read = dbt_input.semantic_layer(sections, lambda item: item.get('original_file_path'))
        for metric in read['metrics']:
            metric['label'] = None if metric['label'] == metric['name'] else metric['label']
        return read

    mine, theirs = layer(at), layer(manifest)
    assert [m['name'] for m in theirs['metrics']] == [
        'average_order_value',
        'order_count',
        'revenue',
        'running_revenue',
    ]
    for a, b in zip(mine['metrics'], theirs['metrics'], strict=True):
        assert a == b, a['name']
    assert mine['models'] == theirs['models']


def test_verify_conflicts_joins_a_dimension_outer_as_metricflow_does(tmp_path: Path) -> None:
    """A filter that keeps the rows with no customer (``tier IS NULL``) counts the orders the join
    to the customers' semantic model finds no row for, as MetricFlow's outer join does."""
    from konstruct.analysis.conflict_data import conflicts_on_data

    project = make_project(
        tmp_path,
        {
            'untiered_revenue': {
                'type': 'simple',
                'type_params': {'measure': {'name': 'order_total'}},
                'filter': _where("{{ Dimension('customer__tier') }} is null"),
            }
        },
        semantic_models=CUSTOMERS,
        models={
            'cust': 'select campaign_id as customer_id, cast(revenue as varchar) as tier from raw.campaigns',
            # As MetricFlow computes it, but doubled: a pair that differs, to run.
            'untiered': (
                'select sum(o.amount) * 2 as untiered_revenue from main.orders o '
                'left join main.cust c on o.customer_id = c.customer_id where c.tier is null'
            ),
        },
    )
    con = duckdb.connect(str(tmp_path / 'shop.duckdb'))
    con.execute(
        "insert into raw.orders values (1, 10, 'completed', 5, 2, '2024-01-01'), "
        "(2, 13, 'placed', 7, 1, '2024-01-02'), (3, 11, 'returned', 4, 1, '2024-01-03')"
    )
    con.execute('insert into raw.campaigns values (10, 1.0), (11, null)')
    con.close()
    conflicts = project.conflicts()
    conflicts.conflicts = [c for c in conflicts.conflicts if c.a.metric]
    found = conflicts_on_data(
        project.graph, project.root, tmp_path / 'shop.duckdb', conflicts=conflicts, every=True
    )
    [pair] = found.pairs
    # Order 2 has no customer row and order 3's customer no tier: 7 + 4 = 11, against 22.
    assert (pair.total_a, pair.total_b) == (11.0, 22.0)
    # Two joins to one semantic model join it once, on both.
    term = next(n for n in project.graph.nodes.values() if n.kind == 'term' and n.name == 'untiered_revenue')
    term.attrs['joins'] = [*term.attrs['joins'], 'cust.customer_id = orders.customer_id']
    [pair] = conflicts_on_data(
        project.graph, project.root, tmp_path / 'shop.duckdb', conflicts=conflicts, every=True
    ).pairs
    assert pair.skipped is None, pair.skipped
    assert (pair.total_a, pair.total_b) == (11.0, 22.0)


_SEMANTIC = (
    'semantic_models:\n'
    "  - {name: orders, model: ref('orders'), measures: [{name: total, agg: sum, expr: amount}]}\n"
    'metrics:\n'
    '  - {name: revenue, type: simple, type_params: {measure: total}}\n'
)


@pytest.mark.parametrize(
    ('project_yml', 'extra', 'models', 'metrics'),
    [
        # In the YAML: the entry's own config.
        (
            '',
            '  - {name: old, type: simple, config: {enabled: false}, type_params: {measure: total}}\n',
            ['orders'],
            ['revenue'],
        ),
        (
            'vars: {legacy: false}\n',
            '  - {name: old, type: simple, config: {enabled: "{{ var(\'legacy\') }}"}, type_params: {measure: total}}\n',
            ['orders'],
            ['revenue'],
        ),
        (
            '',
            '  - {name: old, type: simple, config: {enabled: "{{ var(\'legacy\', false) }}"}, type_params: {measure: total}}\n',
            ['orders'],
            ['revenue'],
        ),
        (
            'vars: {legacy: true}\n',
            '  - {name: old, type: simple, config: {enabled: "{{ var(\'legacy\', false) }}"}, type_params: {measure: total}}\n',
            ['orders'],
            ['old', 'revenue'],
        ),
        # In dbt_project.yml, by the project and the folders of the file, or for every one.
        (
            'metrics:\n  shop:\n    marts:\n      old:\n        +enabled: false\n',
            '  - {name: old, type: simple, type_params: {measure: total}}\n',
            ['orders'],
            ['revenue'],
        ),
        ('metrics:\n  +enabled: false\n', '', ['orders'], []),
        ('semantic-models:\n  shop:\n    marts:\n      +enabled: false\n', '', [], ['revenue']),
        # The entry's own config wins over the project's.
        (
            'metrics:\n  +enabled: false\n',
            '  - {name: old, type: simple, config: {enabled: true}, type_params: {measure: total}}\n',
            ['orders'],
            ['old'],
        ),
    ],
)
def test_a_semantic_model_or_metric_dbt_disables_is_not_read_at_a_commit(
    tmp_path: Path, project_yml: str, extra: str, models: list[str], metrics: list[str]
) -> None:
    from konstruct.inputs import dbt as dbt_input
    from konstruct.inputs.dbt_commit import manifest_at

    (tmp_path / 'models' / 'marts').mkdir(parents=True)
    (tmp_path / 'dbt_project.yml').write_text('name: shop\nprofile: shop\n' + project_yml)
    (tmp_path / 'models' / 'orders.sql').write_text('select 1 as id, 2 as amount')
    (tmp_path / 'models' / 'marts' / 's.yml').write_text(_SEMANTIC + extra)
    project = dbt_input.read_project(tmp_path)
    assert project is not None
    today = {
        'metadata': {'project_name': 'shop'},
        'nodes': {
            'model.shop.orders': {
                'resource_type': 'model',
                'name': 'orders',
                'package_name': 'shop',
                'original_file_path': 'models/orders.sql',
                'raw_code': 'select 1 as id, 2 as amount',
            }
        },
        'sources': {},
    }
    at = manifest_at(today, None, project, list).manifest
    assert [k.rsplit('.', 1)[1] for k in at.get('semantic_models') or {}] == models
    assert sorted(k.rsplit('.', 1)[1] for k in at.get('metrics') or {}) == metrics


@pytest.mark.parametrize(
    'counted',
    [
        "count(distinct case when status = 'completed' then order_id end)",
        "sum(case when status = 'completed' then 1 else 0 end)",
        "count(case when status = 'completed' then 1 end)",
    ],
)
def test_a_conditional_count_of_a_key_is_the_metrics_filtered_count(counts: Project, counted: str) -> None:
    # The order is the primary entity: a count of its distinct values is a count of rows.
    found = counts.check_sql(
        f'select customer_id, {counted} as distinct_completed from main.orders group by 1'
    )
    assert found.findings == []


def test_check_sql_reads_a_roll_up_through_and_leaves_another_concept_alone(tmp_path: Path) -> None:
    project = make_project(
        tmp_path,
        models={
            # Each day's revenue and orders, of every order: a roll-up of it needs the metric's filter.
            'daily': 'select ordered_at, sum(amount) as day_total, count(*) as day_orders from main.orders group by 1',
            'kept': (
                "select ordered_at, sum(amount) as day_total from main.orders where status = 'completed' "
                'group by 1'
            ),
            'sibling': 'select order_id, amount from main.stg_orders',
            # Another concept named like the metric: the campaigns' own revenue.
            'spend': 'select campaign_id, sum(revenue) as total from raw.campaigns group by 1',
        },
    )
    for query in (
        "select date_trunc('month', ordered_at) as month, sum(day_total) as revenue from main.daily group by 1",
        'select sum(day_orders) as revenue from main.daily',
        'select max(day_total) as revenue from main.daily',
        'select sum(amount) as revenue from main.sibling',
    ):
        assert 'missing-filter' in [f.rule for f in project.check_sql(query).findings], query
    # A sum of the daily sums of the completed orders is the metric at another grain.
    assert project.check_sql('select sum(day_total) as revenue from main.kept').findings == []
    # A relation that shares no source with the metric: a revenue of something else.
    assert project.check_sql('select sum(total) as revenue from main.spend').findings == []


def test_a_distinct_count_against_a_count_of_rows_is_a_note(counts: Project) -> None:
    # One customer's completed orders are one row each: the same only where no customer has two.
    [finding] = counts.check_sql(
        "select count(distinct case when status = 'completed' then customer_id end) as completed_rows "
        'from main.orders'
    ).findings
    assert (finding.rule, finding.severity) == ('formula-differs', 'info')
    assert finding.message.endswith('the same where no two of its rows have one orders.customer_id')


def test_a_count_of_rows_against_a_distinct_count_is_a_warning(counts: Project) -> None:
    # The metric counts each customer once; a count of their rows counts a customer per order.
    [finding] = counts.check_sql('select count(customer_id) as buyers from main.orders').findings
    assert (finding.rule, finding.severity) == ('formula-differs', 'warning')
    assert finding.message.endswith('the same where no two of its rows have one orders.customer_id')


@pytest.mark.parametrize('offset', [{'offset_window': '1 year'}, {'offset_to_grain': 'month'}])
def test_a_ratio_of_an_input_offset_in_time_has_no_formula(tmp_path: Path, offset: dict[str, Any]) -> None:
    """Same-store sales growth divides this period's revenue by last year's: an input offset in time
    is not the model's rows as they are, so the two inputs do not compose to revenue over revenue."""
    project = make_project(
        tmp_path,
        metrics={
            'revenue': {'type': 'simple', 'type_params': {'measure': {'name': 'order_total'}}},
            'growth': {
                'type': 'ratio',
                'type_params': {
                    'numerator': {'name': 'revenue'},
                    'denominator': {'name': 'revenue', **offset},
                },
            },
        },
    )
    [growth] = [n for n in project.graph.nodes.values() if n.kind == 'term' and n.name == 'growth']
    assert not growth.attrs.get('formula')


# orders reads stg_orders twice, the orders and the completed ones ranked: the metric's columns
# come from one reading of it.
TWICE = (
    'with p as (select * from main.stg_orders), r as (select order_id, row_number() over '
    "(partition by customer_id order by ordered_at) as n from main.stg_orders where status = 'completed') "
    'select p.order_id, p.customer_id, p.status, p.ordered_at, p.amount, r.n from p '
    'left join r on p.order_id = r.order_id'
)


@pytest.mark.parametrize(
    'sql',
    [
        "select count(case when status = 'failed' then order_id end) as failed_orders from main.stg_orders",
        "select count(case when status = 'failed' then order_id end) as failed_orders from main.orders",
        "select count(order_id) as failed_orders from main.orders where status = 'failed'",
        "select count(*) as failed_orders from main.stg_orders where status = 'failed'",
    ],
)
@pytest.mark.parametrize('key', ['order_id', 'cast(order_id as varchar) as order_id'])
def test_a_conditional_count_is_its_metric_from_a_model_that_reads_its_input_twice(
    tmp_path: Path, sql: str, key: str
) -> None:
    """Whether or not the key the metric counts is known never to be NULL where it is read from (a
    cast of it is not), it is at the metric's semantic model, its primary entity."""
    project = make_project(
        tmp_path,
        metrics={
            'failed_orders': {
                'type': 'simple',
                'label': 'Failed orders',
                'type_params': {'measure': {'name': 'failed'}},
            }
        },
        measures=[
            {'name': 'failed', 'agg': 'count', 'expr': "case when status = 'failed' then order_id end"}
        ],
        models={
            'orders': TWICE,
            'stg_orders': f'select {key}, customer_id, status, ordered_at, price * quantity as amount from raw.orders',
        },
    )
    assert [(f.rule, f.severity) for f in project.check_sql(sql).findings if f.severity != 'info'] == [], sql


@pytest.mark.parametrize(
    'sql',
    [
        'select count(order_id) as completed_orders from main.orders',
        'select count(*) as completed_orders from main.orders',
        'select count(order_id) as completed_orders from main.stg_orders',
    ],
)
def test_a_count_without_the_condition_its_metric_counts_under_lacks_it(tmp_path: Path, sql: str) -> None:
    """The metric counts the completed orders with a CASE in its measure, not a filter: a count of
    every order is the metric without that condition."""
    project = make_project(
        tmp_path,
        metrics={
            'completed_orders': {
                'type': 'simple',
                'label': 'Completed orders',
                'type_params': {'measure': {'name': 'done'}},
            }
        },
        measures=[
            {
                'name': 'done',
                'agg': 'count',
                'expr': "case when status = 'completed' then order_id else null end",
            }
        ],
    )
    [found] = [f for f in project.check_sql(sql).findings if f.rule == 'missing-filter']
    assert (found.term, found.severity) == ('Completed orders', 'warning')
    assert "status = 'completed'" in found.message


def test_a_filter_that_only_drops_null_values_or_groups_is_no_difference_of_an_average(
    tmp_path: Path,
) -> None:
    """An average skips the rows whose value is NULL, and a HAVING keeps or drops whole groups: a
    model's average with only those is the metric at another grain, and leads no finding."""
    project = make_project(
        tmp_path,
        metrics={'mean_amount': {'type': 'simple', 'type_params': {'measure': {'name': 'amount_mean'}}}},
        measures=[{'name': 'amount_mean', 'agg': 'average', 'expr': 'amount'}],
        models={
            'by_customer': (
                'select customer_id, avg(amount) as mean_amount from main.orders '
                'where amount is not null group by customer_id having count(*) >= 2'
            )
        },
    )
    pairs = [
        c for c in project.conflicts().conflicts if c.a.metric and 'by_customer.mean_amount' in c.b.label
    ]
    assert pairs and not any(c.confident for c in pairs)
    assert not [f for f in project.findings().findings if 'by_customer.mean_amount' in f.subjects]


@pytest.mark.parametrize(
    'condition',
    ['quantity is not null', 'price is not null and quantity is not null'],
)
def test_a_filter_that_only_drops_nulls_of_a_factor_is_no_difference_of_a_sum(
    tmp_path: Path, condition: str
) -> None:
    """``price * quantity`` is NULL wherever ``quantity`` is, so a sum of it skips those rows
    anyway: a filter that drops only them changes no sum and leads no finding."""
    project = make_project(
        tmp_path,
        metrics={
            'revenue': {
                'type': 'simple',
                'label': 'Revenue',
                'type_params': {'measure': {'name': 'order_total'}},
            }
        },
        models={
            'finance': (
                'select o.customer_id, sum(o.price * o.quantity) as revenue from raw.orders o '
                f'where {condition.replace("quantity", "o.quantity")} group by 1'
            ),
            'agreed': 'select 1 as x',
        },
    )
    pairs = [c for c in project.conflicts().conflicts if c.a.metric and 'finance.revenue' in c.b.label]
    assert pairs and not any(c.confident for c in pairs)
    assert not [f for f in project.findings().findings if 'finance.revenue' in f.subjects]


def test_a_filter_on_the_nulls_of_a_coalesced_factor_still_tells_a_sum_apart(tmp_path: Path) -> None:
    """``COALESCE(quantity, 1)`` has a value where ``quantity`` is NULL, so a filter that drops
    those rows drops values the sum would add."""
    project = make_project(
        tmp_path,
        metrics={
            'revenue': {
                'type': 'simple',
                'label': 'Revenue',
                'type_params': {'measure': {'name': 'order_total'}},
            }
        },
        models={
            'finance': (
                'select customer_id, sum(price * coalesce(quantity, 1)) as revenue from raw.orders '
                'where quantity is not null group by 1'
            ),
            'agreed': 'select 1 as x',
        },
    )
    pairs = [c for c in project.conflicts().conflicts if c.a.metric and 'finance.revenue' in c.b.label]
    assert any('quantity IS NOT NULL' in c.explanation() for c in pairs)


def test_a_metric_pair_says_what_the_formula_does_with_a_column_only_one_side_reads(tmp_path: Path) -> None:
    """The metric multiplies the price by the quantity, where the model adds up the price alone:
    the sentence says it multiplies by it, not that it adds it."""
    project = make_project(
        tmp_path,
        models={
            'finance': (
                "select customer_id, sum(price) as revenue from raw.orders where status = 'completed' group by 1"
            ),
            'agreed': 'select 1 as x',
        },
    )
    [pair] = [c for c in project.conflicts().conflicts if c.a.metric and c.b.label == 'finance.revenue']
    assert pair.explanation() == 'orders.amount (Revenue) also multiplies by orders.quantity'
    [first] = [f for f in project.findings().findings if 'finance.revenue' in f.subjects]
    assert 'the metric also multiplies by orders.quantity' in first.text


def test_a_metric_conflict_names_an_average_of_averages(tmp_path: Path) -> None:
    """Each customer's average order, averaged: the metric's average weighs every order alike,
    the model's every customer alike, whatever filter either has."""
    project = make_project(
        tmp_path,
        metrics={'mean_amount': {'type': 'simple', 'type_params': {'measure': {'name': 'amount_mean'}}}},
        measures=[{'name': 'amount_mean', 'agg': 'average', 'expr': 'amount'}],
        models={
            'per_customer': 'select customer_id, avg(amount) as customer_mean from main.orders group by 1',
            'summary': (
                'select avg(customer_mean) as mean_amount from main.per_customer where customer_id is not null'
            ),
        },
    )
    [first] = [f for f in project.findings().findings if 'summary.mean_amount' in f.subjects]
    assert first.text == (
        "the dbt metric 'mean_amount' (models/metrics.yml) takes the AVG of orders.amount; summary.mean_amount, "
        'named like it, takes the AVG of per_customer.customer_mean, itself an aggregate of other rows'
    )


def _completed(tmp_path: Path) -> Project:
    """Completed orders and their amount, each a metric whose count or sum is written under the
    condition status = 'completed'."""
    return make_project(
        tmp_path,
        metrics={
            'completed_orders': {
                'type': 'simple',
                'label': 'Completed orders',
                'type_params': {'measure': {'name': 'done'}},
            },
            'completed_amount': {
                'type': 'simple',
                'label': 'Completed amount',
                'type_params': {'measure': {'name': 'done_amount'}},
            },
        },
        measures=[
            {'name': 'done', 'agg': 'count', 'expr': "case when status = 'completed' then order_id end"},
            {
                'name': 'done_amount',
                'agg': 'sum',
                'expr': "case when status = 'completed' then amount else 0 end",
            },
        ],
        models={
            # A flag computed upstream from other columns.
            'flagged': (
                "select o.order_id, case when o.status in ('placed', 'shipped') then true else false end as is_open, "
                'case when o.ordered_at > p.ordered_at then true else false end as is_late '
                'from main.orders o join main.stg_orders p on p.customer_id = o.customer_id'
            ),
        },
    )


@pytest.mark.parametrize(
    'sql',
    [
        'select count(case when amount > 0 then order_id end) as completed_orders from main.orders',
        'select sum(case when not is_late then 1 else 0 end) as completed_orders from main.flagged',
        "select count(case when status = 'completed' then order_id end) as completed_orders from main.orders",
    ],
)
def test_a_count_under_a_condition_on_another_column_is_not_held_to_the_metrics(
    tmp_path: Path, sql: str
) -> None:
    """A query that counts under a condition of its own on another column chose its rows: one that
    keeps the same rows as the metric's by another column (an emergency visit is every visit not an
    admission, among the two kinds the model keeps) cannot be told from one that does not."""
    project = _completed(tmp_path)
    assert [f for f in project.check_sql(sql).findings if f.rule == 'missing-filter'] == []


def test_a_count_under_a_condition_of_its_own_is_held_only_to_the_metrics_conjuncts_on_its_columns(
    tmp_path: Path,
) -> None:
    """A metric counts the completed orders over 100 that were returned late; a model's flag says
    an order was returned late only of a completed order over 100. A query that counts by the flag
    applies the conjunct on the flag, and chose the rest of its rows by it, maybe the same rows as
    the metric's other conjuncts by another column."""
    project = make_project(
        tmp_path,
        metrics={
            'late_returns': {
                'type': 'simple',
                'label': 'Late returns',
                'type_params': {'measure': {'name': 'late'}},
            }
        },
        measures=[
            {
                'name': 'late',
                'agg': 'sum',
                'expr': "case when status = 'completed' and amount > 100 and is_late then 1 else 0 end",
            }
        ],
        models={
            'orders': (
                'select order_id, customer_id, status, ordered_at, amount, '
                "case when status = 'completed' and amount > 100 and ordered_at < '2024-01-01' then true "
                'else false end as is_late from main.stg_orders'
            )
        },
    )
    sql = 'select sum(case when is_late then 1 else 0 end) as late_returns from main.orders'
    assert [f for f in project.check_sql(sql).findings if f.rule == 'missing-filter'] == []
    unflagged = "select sum(case when status = 'returned' then 1 else 0 end) as late_returns from main.orders"
    [finding] = [f for f in project.check_sql(unflagged).findings if f.rule == 'missing-filter']
    assert "requires orders.status = 'completed'" in finding.message


@pytest.mark.parametrize(
    ('sql', 'other', 'verb'),
    [
        (
            "select count(case when status = 'cancelled' then order_id end) as completed_orders from main.orders",
            "orders.status = 'cancelled'",
            'Count',
        ),
        (
            "select sum(case when status = 'cancelled' then 1 else 0 end) as completed_orders from main.orders",
            "orders.status = 'cancelled'",
            'Count',
        ),
        (
            "select count(case when status in ('completed', 'returned') then order_id end) as completed_orders "
            'from main.orders',
            "orders.status IN ('completed', 'returned')",
            'Count',
        ),
        (
            "select sum(case when status <> 'returned' then 1 else 0 end) as completed_orders from main.orders",
            "orders.status <> 'returned'",
            'Count',
        ),
        (
            "select sum(case when status <> 'completed' then amount else 0 end) as completed_amount "
            'from main.orders',
            "orders.status <> 'completed'",
            'Sum',
        ),
    ],
)
def test_a_count_under_a_condition_on_the_metrics_column_is_held_to_the_metrics(
    tmp_path: Path, sql: str, other: str, verb: str
) -> None:
    """A query that counts under a condition of its own on a column the metric's condition reads
    keeps other rows than the metric's unless the conditions are the same, and is fixed by the
    metric's condition in place of its own: added beside it, the two may keep no row at all."""
    project = _completed(tmp_path)
    [finding] = [f for f in project.check_sql(sql).findings if f.rule == 'missing-filter']
    assert "requires orders.status = 'completed', which the query does not apply" in finding.message
    assert finding.message.endswith(f'it filters the same column with {other}')
    assert finding.fix == f"{verb} under orders.status = 'completed' in place of {other}."


def test_a_compiled_metric_has_its_rendered_filters_and_composed_formula(shop: Project) -> None:
    revenue = shop.compile_metric('Revenue')
    assert ' '.join((revenue.sql or '').split()) == (
        'SELECT SUM(orders.amount) AS revenue FROM shop.main.orders AS orders '
        "WHERE orders.status = 'completed'"
    )
    ratio = shop.compile_metric('average_order_value')
    assert ratio.compiled and 'NULLIF' in (ratio.sql or '')
    # A cumulative metric has no formula from the model alone, so no SQL claims to compute it.
    running = shop.compile_metric('running_revenue')
    assert not running.compiled and 'no formula' in running.refused[0].reason
    # A filter the build could not render is no condition SQL can hold: refused, never written.
    assert not shop.compile_metric('mystery').compiled

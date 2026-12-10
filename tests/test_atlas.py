"""The definition atlas: the features read from a definition, and a project's metrics set against
a small hand-made atlas (tests/fixtures/atlas/atlas.json), so none of it depends on the file the
package ships. The end-to-end run on the jaffle_shop example reads the shipped atlas."""

from __future__ import annotations

import gzip
import json
import os
import shutil
from pathlib import Path
from typing import Any

import pytest
import sqlglot

from konstruct import _core
from konstruct.analysis import atlas as atlas_module
from konstruct.analysis.atlas import AtlasError, benchmark, definitions, features, load
from konstruct.analysis.query import QueryError
from konstruct.engine.build import build
from konstruct.engine.config import load_config
from konstruct.interfaces.project import Project

ROOT = Path(__file__).parent.parent
FIXTURE = ROOT / 'tests' / 'fixtures' / 'atlas' / 'atlas.json'


def read(formula: str, **options: Any) -> dict[str, Any]:
    found = features(formula, name='m', **options)
    assert found is not None
    return found


def where(*conditions: str) -> list[tuple[str, Any]]:
    return [('WHERE', sqlglot.parse_one(c)) for c in conditions]


def test_a_name_is_a_concept_however_it_is_worded() -> None:
    assert _core.atlas_key('Number of orders') == _core.atlas_key('order count') == 'order count'
    assert _core.atlas_key('Total revenue') == _core.atlas_key('sales')
    assert _core.atlas_key('churn rate') == 'churn rate'
    assert _core.atlas_key('amount') == ''


def test_a_ratio_of_distinct_counts_has_its_numerator_and_denominator() -> None:
    found = read(
        "COUNT(DISTINCT CASE WHEN subs.status = 'cancelled' THEN subs.customer_id END) "
        '/ NULLIF(COUNT(DISTINCT subs.customer_id), 0)'
    )
    assert (found['a'], found['num'], found['den'], found['x']) == (
        'ratio',
        'count_distinct',
        'count_distinct',
        True,
    )
    assert found['f'] == ['num: status = cancelled']
    assert found['z'] == ['nullif', 'safe_divide']


def test_a_filter_on_the_route_is_a_condition_of_the_definition() -> None:
    found = read(
        'SUM(orders.amount)',
        filters=where("NOT orders.status IN ('Returned', 'cancelled')", 'orders.deleted_at IS NULL'),
    )
    assert found['f'] == ['deleted is null', 'status not in (cancelled, returned)']
    assert found['a'] == 'sum'


def test_the_same_formula_in_other_tables_has_the_same_fingerprint() -> None:
    first = read('SUM(a.amount * a.quantity)')
    second = read('SUM(b.quantity * b.amount)')
    assert first['v'] == second['v'] and first['v']
    assert read('SUM(a.amount)')['v'] != first['v']
    assert read('SUM(a.amount)', filters=where("a.status = 'x'"))['i'] != read('SUM(a.amount)')['i']


def test_a_formula_that_does_not_parse_has_no_features() -> None:
    assert features('SUM((', name='m') is None
    assert features(None, name='m') is None


def test_joins_and_grain_are_read_as_kinds_and_words() -> None:
    found = read('SUM(a.x)', joins=['left', 'inner'], grain=['order'])
    assert found['j'] == ['inner', 'left']
    assert found['g'] == ['order']
    # A grain that is not known is not the grain of nothing.
    assert read('SUM(a.x)', grain=None)['g'] is None


@pytest.fixture(scope='module')
def jaffle_project(tmp_path_factory: pytest.TempPathFactory) -> Project:
    """The example, read from its files (no dbt, no warehouse)."""
    root = tmp_path_factory.mktemp('atlas') / 'jaffle_shop'
    shutil.copytree(
        ROOT / 'examples' / 'jaffle_shop',
        root,
        ignore=shutil.ignore_patterns('target', 'logs', 'konstruct-out', '*.duckdb', '*.duckdb.wal'),
    )
    config = load_config(root, root / 'konstruct-out', trusted=True)
    config.override(run_dbt=False, warehouses=False, plugins=False)
    build(config)
    return Project(root, plugins=False)


def test_a_metric_is_set_against_the_variants_the_atlas_holds(jaffle_project: Project) -> None:
    result = jaffle_project.benchmark('order value', atlas=FIXTURE)
    found = next(m for m in result.metrics if m.name == 'order value')
    assert (found.concept, found.matched_by, found.projects, found.variant_count) == (
        'order value',
        'exact',
        5,
        2,
    )
    assert found.yours.variant is None and found.yours.projects == 0
    assert found.common.share == 0.6
    filters = [d for d in found.differences if d.kind == 'filter']
    assert [(d.side, d.projects_with, d.projects_of) for d in filters] == [('yours', 0, 5)]
    assert 'return_pending' in filters[0].detail
    assert found.nearest[0].url.startswith('https://github.com/example/shop-')
    assert all(n.link.startswith(n.url) for n in found.nearest)


def test_a_definition_of_the_common_variant_says_how_common_it_is(jaffle_project: Project) -> None:
    found = jaffle_project.benchmark('order amount', atlas=FIXTURE).metrics[0]
    assert (found.yours.variant, found.yours.projects, found.yours.share) == (1, 3, 0.6)
    assert [d.kind for d in found.differences] == ['join']


def test_metrics_without_a_concept_are_listed_apart(jaffle_project: Project) -> None:
    result = jaffle_project.benchmark(atlas=FIXTURE)
    assert {m.concept for m in result.metrics} == {'order value', 'order count'}
    assert 'customer lifetime value' in {n.lower() for n in result.unmatched}
    assert result.to_dict()['format_version'] == 1
    assert json.loads(json.dumps(result.to_dict()))['atlas']['projects'] == 5


def test_an_unknown_metric_and_a_bad_atlas_are_refused(jaffle_project: Project, tmp_path: Path) -> None:
    with pytest.raises(QueryError):
        jaffle_project.benchmark('no such metric at all', atlas=FIXTURE)
    bad = tmp_path / 'atlas.json'
    bad.write_text('{"format": 99}')
    with pytest.raises(AtlasError, match='format 99'):
        benchmark(jaffle_project, atlas=bad)
    with pytest.raises(AtlasError, match='cannot read'):
        load(tmp_path / 'missing.json')


def test_the_text_names_the_variants_the_differences_and_the_nearest_projects(
    jaffle_project: Project,
) -> None:
    text = str(jaffle_project.benchmark('order value', atlas=FIXTURE))
    assert 'Benchmark:' in text and 'Differs from the most common definition' in text
    assert 'Nearest public projects' in text and 'https://github.com/example/shop-' in text
    assert 'unlike any variant (0%)' in text
    assert 'konstruct benchmark NAME' in str(jaffle_project.benchmark(atlas=FIXTURE))


def test_the_shipped_atlas_benchmarks_the_example(jaffle_project: Project) -> None:
    result = jaffle_project.benchmark()
    assert result.atlas['projects'] >= 100
    assert result.atlas['definitions'] > 1000
    assert result.metrics, 'jaffle_shop defines metrics the public projects also define'
    for found in result.metrics:
        assert found.projects >= result.atlas['min_projects'] and found.variants
        assert all(n.url.startswith('https://github.com/') and n.licence for n in found.nearest)


def test_the_source_of_a_metric_is_compared_and_not_a_copy_of_it_downstream(jaffle_project: Project) -> None:
    rows = list(definitions(jaffle_project.graph, jaffle_project.metric('customer lifetime value').metrics))
    assert rows, 'a metric the example defines'
    assert {r['col'] for r in rows} == {'customers.customer_lifetime_value'}
    assert all(r['a'] != 'none' for r in rows)


def test_a_dimension_is_not_a_definition_of_a_metric(jaffle_project: Project) -> None:
    metrics = jaffle_project.metric().metrics
    assert all(r['a'] != 'none' for r in definitions(jaffle_project.graph, metrics))


def small(**changes: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        'format': 1,
        'projects': [{'u': 'https://github.com/o/r', 'c': 'abc', 'l': 'MIT', 'd': ''}],
        'concepts': [{'k': 'revenue', 'd': [{'p': 0, 'a': 'sum', 'num': 'sum'}]}],
    }
    return body | changes


def test_a_gzipped_atlas_is_read(jaffle_project: Project, tmp_path: Path) -> None:
    packed = tmp_path / 'atlas.json.gz'
    packed.write_bytes(gzip.compress(json.dumps(small()).encode()))
    assert jaffle_project.benchmark('order value', atlas=packed).atlas['projects'] == 1


@pytest.mark.parametrize(
    ('body', 'message'),
    [
        (small(concepts=[{'k': 'revenue', 'd': [{'p': 5, 'a': 'sum'}]}]), 'project'),
        (small(concepts=[{'k': 'revenue', 'd': [{'p': -1, 'a': 'sum'}]}]), 'project'),
        (small(concepts=[{'k': 'revenue', 'd': [{'a': 'sum'}]}]), 'project'),
        ({'format': 1, 'projects': []}, 'concepts'),
        ({'format': 1, 'concepts': []}, 'projects'),
        ({'format': 1, 'projects': {}, 'concepts': []}, 'projects'),
        ([], 'object'),
    ],
)
def test_an_atlas_of_the_wrong_shape_is_refused(
    jaffle_project: Project, tmp_path: Path, body: Any, message: str
) -> None:
    bad = tmp_path / 'atlas.json'
    bad.write_text(json.dumps(body))
    with pytest.raises(AtlasError, match=message):
        jaffle_project.benchmark('order value', atlas=bad)


def test_an_atlas_that_unpacks_to_too_much_is_refused(jaffle_project: Project, tmp_path: Path) -> None:
    # A small gzip of padding that would be a tree of millions of values if it were built.
    pad = b'{"projects":[],"concepts":[],"pad":[' + b'0,' * (10 << 20) + b'0]}'
    bomb = tmp_path / 'atlas.json.gz'
    bomb.write_bytes(gzip.compress(pad, 1))
    assert bomb.stat().st_size < atlas_module.MAX_BYTES
    with pytest.raises(AtlasError, match='decompressed'):
        jaffle_project.benchmark('order value', atlas=bomb)


@pytest.mark.parametrize('padding', ['definitions', 'projects', 'concepts', 'items'])
@pytest.mark.parametrize('compress', [False, True])
def test_an_atlas_of_empty_records_is_refused_before_it_is_built(
    jaffle_project: Project, tmp_path: Path, padding: str, compress: bool
) -> None:
    # Small as text, hundreds of megabytes once each record is built: the counts are the limit.
    many = ','.join(['{}'] * 100_000)
    text = {
        'definitions': '{"projects":[{}],"concepts":[{"k":"a","d":[' + many.replace('{}', '{"p":0}') + ']}]}',
        'projects': '{"projects":[' + many + '],"concepts":[]}',
        'concepts': '{"projects":[],"concepts":[' + many.replace('{}', '{"d":[]}') + ']}',
        'items': '{"projects":[{}],"concepts":[{"k":"a","d":[{"p":0,"f":['
        + ','.join(['""'] * 100)
        + ']}]}]}',
    }[padding].encode()
    assert len(text) < atlas_module.MAX_BYTES
    path = tmp_path / ('atlas.json.gz' if compress else 'atlas.json')
    path.write_bytes(gzip.compress(text, 1) if compress else text)
    with pytest.raises(AtlasError, match='more than'):
        jaffle_project.benchmark('order value', atlas=path)


def test_an_atlas_that_is_not_a_file_or_is_too_large_is_refused(
    jaffle_project: Project, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(AtlasError, match='not a regular file'):
        load('/dev/zero')
    fifo = tmp_path / 'atlas.fifo'
    os.mkfifo(fifo)
    with pytest.raises(AtlasError, match='not a regular file'):
        load(fifo)
    big = tmp_path / 'atlas.json'
    big.write_text(json.dumps(small()))
    monkeypatch.setattr(atlas_module, 'MAX_BYTES', 10)
    with pytest.raises(AtlasError, match='larger than'):
        load(big)

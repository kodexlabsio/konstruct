"""The facts of a world (konstruct/semantics/world_facts.py, made and compared by src/facts/).

The expected values were recorded from the Python this module was before the core made them: a
fact file an earlier version wrote, with digests, ids and keys, must compare against what this one
writes, so none of them may change.
"""

from __future__ import annotations

from typing import Any

from konstruct._core import world_evidence
from konstruct.core.graph import Graph, Node
from konstruct.semantics.world_facts import (
    MAX_CONDITION,
    Formulas,
    World,
    _bounded,
    condition_id,
    unique_keys,
    world_diff,
)


def _graph() -> tuple[Graph, dict[str, Node]]:
    """A source column, a model's column that passes it on, a measure over that one and two
    columns each derived from the other."""
    graph = Graph()
    graph.meta['dialect'] = 'duckdb'
    source = graph.add_node(Node(id='source.raw.t', kind='source', name='t', relation='raw.main.t'))
    staging = graph.add_node(Node(id='model.stg', kind='model', name='stg', relation='main.stg'))
    mart = graph.add_node(Node(id='model.mart', kind='model', name='mart'))
    columns = {
        'source': graph.add_column(source, 'amount', origin='sql'),
        'passes': graph.add_column(staging, 'amount', origin='sql'),
        'total': graph.add_column(mart, 'total', origin='sql', attrs={'expression': 'SUM(stg.amount) * 1.5'}),
        'cycle': graph.add_column(mart, 'cyc', origin='sql', attrs={'expression': 'x + 1'}),
        'other': graph.add_column(mart, 'cyc2', origin='sql', attrs={'expression': 'y'}),
    }
    graph.add_edge(columns['passes'].id, columns['source'].id, 'derived_from')
    attrs = {'transform': 'aggregate', 'flag': True, 'n': 3, 'z': 'é"'}
    graph.add_edge(columns['total'].id, columns['passes'].id, 'derived_from', attrs=attrs)
    graph.add_edge(columns['cycle'].id, columns['other'].id, 'derived_from')
    graph.add_edge(columns['other'].id, columns['cycle'].id, 'derived_from')
    return graph, columns


def test_a_column_has_the_digest_it_always_had() -> None:
    graph, columns = _graph()
    formulas = Formulas(graph)
    assert {name: formulas.digest(column) for name, column in columns.items()} == {
        'source': '31d248e274ab4bd079f6387db07994048bc6e5764b1ff1b6956e305afa50609e',
        # A column that only passes another on is that one.
        'passes': '31d248e274ab4bd079f6387db07994048bc6e5764b1ff1b6956e305afa50609e',
        'total': '0577029512f250148d4e83969dc97439f8ffd738541f540e0939b974c22f2faf',
        'cycle': '03d44016d4b7382cef16b40baeebad461c914e87dec9f16eeb20fdc45de59810',
        'other': '312f763d7e43d54e9aec1f0afafcfb746b69f28287b39f0cb5f999e2bf1f1f0c',
    }
    assert formulas.dialect == 'duckdb' and formulas.digests['model.stg#amount'] == formulas.digest(
        columns['source']
    )


def test_an_expression_that_is_not_text_is_still_digested() -> None:
    """An expression that is not text is written as JSON writes it, as before."""
    graph, columns = _graph()
    columns['total'].attrs['expression'] = 42
    digest = Formulas(graph).digest(columns['total'])
    assert len(digest) == 64 and digest != '0577029512f250148d4e83969dc97439f8ffd738541f540e0939b974c22f2faf'


def test_conditions_have_the_ids_and_bounds_they_always_had() -> None:
    assert condition_id('WHERE: x > 1') == 'a4a0bb5d717cd00a2a4c'
    assert condition_id('é') == '4a99557e4033c3539de2'
    assert _bounded('WHERE: x') == 'WHERE: x'
    assert _bounded('WHERE: ' + 'x' * (MAX_CONDITION - 7)) == 'WHERE: ' + 'x' * (MAX_CONDITION - 7)
    assert _bounded('WHERE: ' + 'x' * 2100) == "WHERE: KONSTRUCT_DIGEST('bc7b5d333dd624b455c0fdec03a645c6')"
    assert (
        _bounded('GROUP BY: ' + 'é' * 2001)
        == "GROUP BY: KONSTRUCT_DIGEST('a8a45856ee9ad9fc1eb6f5dd6883ba5b')"
    )


def test_evidence_keeps_its_kind_but_not_its_file_or_the_count_of_edges_verify_confirmed() -> None:
    found = world_evidence(
        [
            'term in definitions.yml',
            'key (models/schema.yml:12)',
            'konstruct verify: 3 of 4 lineage edges confirmed',
            'term in other.yml',
            'plain',
        ]
    )
    assert found == ['term', 'key', 'plain']


def test_metrics_that_share_a_name_and_all_their_facts_are_keyed_by_the_facts_and_a_count() -> None:
    first: dict[str, Any] = {'source': 's', 'entity': 'e', 'columns': ['a.x'], 'k': 1.5}
    second = {**first, 'k': 2}
    assert unique_keys('Rev', [first, second]) == [
        'Rev {"columns":["a.x"],"entity":"e","k":1.5,"source":"s"}',
        'Rev {"columns":["a.x"],"entity":"e","k":2,"source":"s"}',
    ]
    same = {'source': 's', 'entity': 'e', 'columns': ['a.x']}
    assert unique_keys('Rev', [same, dict(same)]) == [
        'Rev {"columns":["a.x"],"entity":"e","source":"s"} #0',
        'Rev {"columns":["a.x"],"entity":"e","source":"s"} #1',
    ]


def _metric(name: str, formula: str, columns: list[str], **facts: Any) -> dict[str, Any]:
    return {
        'name': name,
        'proposed': True,
        'formula': formula,
        'columns': columns,
        'definition': None,
        'rows': [],
        **facts,
    }


def test_the_same_metric_under_another_name_is_renamed_and_a_new_formula_is_changed() -> None:
    before = World(
        metrics={
            'revenue': _metric('revenue', 'SUM(a.x)', ['a.x']),
            'cost': _metric('cost', 'SUM(a.y)', ['a.y']),
            'gone': _metric('gone', 'SUM(b.z)', ['b.z']),
        }
    )
    after = World(
        metrics={
            'net revenue': _metric('net revenue', 'SUM(a.x)', ['a.x']),
            'cost': _metric('cost', 'SUM(a.y) * 2', ['a.y']),
            'fresh': _metric('fresh', 'SUM(c.w)', ['c.w']),
        }
    )
    changes = {(c.name, c.status): c for c in world_diff(before, after)}
    assert set(changes) == {
        ('cost', 'changed'),
        ('net revenue', 'renamed'),
        ('fresh', 'added'),
        ('gone', 'removed'),
    }
    assert changes['net revenue', 'renamed'].renamed_from == 'revenue'
    assert changes['net revenue', 'renamed'].fields == {}
    assert changes['cost', 'changed'].fields == {'formula': ('SUM(a.y)', 'SUM(a.y) * 2')}
    backward = {(c.name, c.status) for c in world_diff(after, before)}
    assert backward == {('revenue', 'renamed'), ('cost', 'changed'), ('fresh', 'removed'), ('gone', 'added')}


def test_conditions_compare_by_their_texts_not_their_ids() -> None:
    """Two worlds that name one condition by different ids differ in nothing."""
    first = World(
        metrics={'m': _metric('m', 'SUM(a.x)', ['a.x'], rows=['one'])}, conditions={'one': 'WHERE: x > 1'}
    )
    second = World(
        metrics={'m': _metric('m', 'SUM(a.x)', ['a.x'], rows=['two'])}, conditions={'two': 'WHERE: x > 1'}
    )
    assert world_diff(first, second) == []
    assert first.resolved(first.metrics['m'])['rows'] == ['WHERE: x > 1']
    other = World(
        metrics={'m': _metric('m', 'SUM(a.x)', ['a.x'], rows=['two'])}, conditions={'two': 'WHERE: x > 2'}
    )
    (change,) = world_diff(first, other)
    assert change.fields == {'rows': (['WHERE: x > 1'], ['WHERE: x > 2'])}

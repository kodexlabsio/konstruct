"""The facts of a world (konstruct/semantics/world_facts.py, made and compared by src/facts/).

The expected values were recorded from the Python this module was before the core made them: a
fact file an earlier version wrote, with digests, ids and keys, must compare against what this one
writes, so none of them may change.
"""

from __future__ import annotations

import datetime
import uuid
from dataclasses import dataclass
from typing import Any, NamedTuple

import pytest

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


def _passing(expression: Any) -> str:
    """The digest of a column named in Devanagari, computed by `expression`, that reads one column."""
    graph = Graph()
    graph.meta['dialect'] = 'duckdb'
    source = graph.add_node(Node(id='source.a', kind='source', name='a', relation='db.a'))
    model = graph.add_node(Node(id='model.m', kind='model', name='m', relation='db.m'))
    read = graph.add_column(source, 'कीमत', origin='sql')
    column = graph.add_column(model, 'कीमत', origin='sql', attrs={'expression': expression})
    graph.add_edge(column.id, read.id, 'derived_from', attrs={'w': expression})
    return Formulas(graph).digest(column)


def test_a_name_with_vowel_signs_is_not_a_bare_column_as_python_counted_words() -> None:
    """Python's \\w is a letter or a number, not a mark: these digests are the ones it gave."""
    assert _passing('"कीमत"') == '671317459d03969a1806ecfade21b7f5b8de076c97f9f841c6320fcfd52a6e1a'
    assert _passing('कीमत') == '280cf89f20cb0a22826f078da3699990a0ee58b5be2190a0ca7685884de65b2a'
    assert _passing('a.कि') == 'de45466b67c4a7605027d56053565ed9118a55ef144374f76df97e4892949c48'


def test_an_expression_that_is_not_text_has_the_digest_the_json_of_it_gave() -> None:
    assert _passing(42) == '51d689c0129417b7779e0d605152b843c2f29814907440057caeeb1e7fe8d715'
    assert _passing(1.5) == 'fde7c3f9868f9a1668c52f180763fa25820749dac99f816258ed8ec6a9d02b2a'
    assert _passing({'b': 1, 'a': 2}) == '366c33deaed0f2dcec9c21a43fc7c835dcb52ddee79927f83604330a98c25a1e'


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


def test_a_file_is_named_by_letters_and_numbers_not_marks_or_symbols() -> None:
    found = world_evidence(
        [
            'term in models/kpi\u0301.yml',
            'x in a\u00bd.sql',
            'x in ab.sql\u00bd',
            'x in a\u24b6.sql',
            'x in a\u203fb.md',
        ]
    )
    assert found == [
        'term in models/kpi\u0301.yml',
        'x',
        'x in ab.sql\u00bd',
        'x in a\u24b6.sql',
        'x in a\u203fb.md',
    ]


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


def test_keys_keep_a_lone_surrogate_and_read_any_sequence_of_metrics() -> None:
    metric = {'source': 's', 'entity': 'e', 'columns': ['a']}
    assert unique_keys('\ud800', ({**metric}, {**metric, 'source': 'z'})) == ['\ud800 (s)', '\ud800 (z)']
    assert unique_keys('\ud800', (metric,)) == ['\ud800']


def test_keys_made_of_all_the_facts_write_them_as_orjson_does() -> None:
    first = {'source': 's', 'entity': 'e', 'columns': ['a']}
    keys = unique_keys('Rev', [{**first, 'at': datetime.datetime(2024, 1, 2, 3, 4, 5)}, {**first, 'at': 1}])
    assert keys[0] == 'Rev {"at":"2024-01-02T03:04:05","columns":["a"],"entity":"e","source":"s"}'
    keys = unique_keys('Rev', [{**first, 'x': {True: 1, None: 2}}, {**first, 'x': 1}])
    assert keys[0] == 'Rev {"columns":["a"],"entity":"e","source":"s","x":{"null":2,"true":1}}'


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


class _Float(float):
    pass


class P(NamedTuple):
    a: int
    b: int


@dataclass
class _Hidden:
    shown: int = 1
    _kept_back: int = 2


def _key_with(value: Any) -> str:
    first = {'source': 's', 'entity': None, 'columns': ['a']}
    return unique_keys('m', [{**first, 'x': value}, {**first, 'x': 'o'}])[0]


def test_a_dataclass_field_with_a_leading_underscore_is_left_out_as_orjson_leaves_it() -> None:
    assert _key_with(_Hidden()) == 'm {"columns":["a"],"entity":null,"source":"s","x":{"shown":1}}'


def test_a_float_or_tuple_subclass_is_written_as_its_text_as_orjson_writes_it() -> None:
    assert _key_with(_Float(1.5)) == 'm {"columns":["a"],"entity":null,"source":"s","x":"1.5"}'
    assert _key_with(P(1, 2)) == 'm {"columns":["a"],"entity":null,"source":"s","x":"P(a=1, b=2)"}'
    assert _key_with((1, 2)) == 'm {"columns":["a"],"entity":null,"source":"s","x":[1,2]}'


def test_a_time_with_a_time_zone_is_refused_and_a_uuid_key_is_its_text() -> None:
    with pytest.raises(TypeError):
        _key_with(datetime.time(1, 2, tzinfo=datetime.UTC))
    assert _key_with(datetime.time(1, 2)) == 'm {"columns":["a"],"entity":null,"source":"s","x":"01:02:00"}'
    identity = uuid.UUID('12345678-1234-5678-1234-567812345678')
    assert _key_with({identity: 1}) == (
        'm {"columns":["a"],"entity":null,"source":"s","x":{"12345678-1234-5678-1234-567812345678":1}}'
    )


def test_an_expression_of_those_types_has_the_digest_the_json_of_it_gave() -> None:
    def digest(expression: Any) -> str:
        graph = Graph()
        graph.meta['dialect'] = 'duckdb'
        source = graph.add_node(Node(id='source.a', kind='source', name='a', relation='db.a'))
        model = graph.add_node(Node(id='model.m', kind='model', name='m', relation='db.m'))
        read = graph.add_column(source, 'c', origin='sql')
        column = graph.add_column(model, 'c', origin='sql', attrs={'expression': expression})
        graph.add_edge(column.id, read.id, 'derived_from', attrs={'w': 1})
        return Formulas(graph).digest(column)

    identity = uuid.UUID('12345678-1234-5678-1234-567812345678')
    assert digest(_Float(1.5)) == '9965badc40472ac2a438a92d636948f616cd5ff4c0becf064fc08d6c0a50f792'
    assert digest(P(1, 2)) == 'b960c66d17d06a72297068815547b1a3e7150f8ecb803d922a274c61ba0d0645'
    assert digest(_Hidden()) == '13093e6b43a1d5060a773d44ed78a973c38e4f0704964318c8af625965b9b8f7'
    assert digest({identity: 1}) == '606af3f56cfbb7c613284d637edd5e1d8dcc9ded7a7865edf942ca46ed8022cf'
    with pytest.raises(TypeError):
        digest(datetime.time(1, 2, tzinfo=datetime.UTC))

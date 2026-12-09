"""The questions of ``konstruct.analysis.query`` over a small graph made in code: the native core
fills the result classes, and these tests check what it fills against what the classes and
Python's own libraries say."""

from __future__ import annotations

import copy
import dataclasses
import difflib
import pickle
import random
import re
import string
import subprocess
import sys

import pytest

from konstruct.analysis import query
from konstruct.analysis.query import Item, QueryError
from konstruct.core.graph import RELATION_KINDS, Graph, Node


def small_graph() -> Graph:
    graph = Graph()
    raw = graph.add_node(Node('source.shop.raw_orders', 'source', 'raw_orders', relation='shop.raw.orders'))
    orders = graph.add_node(
        Node(
            'model.shop.orders',
            'model',
            'orders',
            relation='shop.main.orders',
            path='models/orders.sql',
            attrs={'entities': ['order']},
        )
    )
    customers = graph.add_node(
        Node('model.shop.customers', 'model', 'customers', relation='shop.main.customers')
    )
    for relation, names in (
        (raw, ['id', 'amount']),
        (orders, ['id', 'amount']),
        (customers, ['id', 'total']),
    ):
        for name in names:
            graph.add_column(relation, name, data_type='integer', description=f'{name} of {relation.name}')
    graph.add_edge(raw.id, orders.id, 'feeds')
    graph.add_edge(orders.id, customers.id, 'feeds')
    graph.add_edge(
        'model.shop.orders#amount', 'source.shop.raw_orders#amount', 'derived_from', transform='direct'
    )
    graph.add_edge(
        'model.shop.customers#total', 'model.shop.orders#amount', 'derived_from', transform='transformed'
    )
    graph.add_edge('model.shop.orders#id', 'model.shop.customers', 'feeds', role='reference')
    test = graph.add_node(Node('test.shop.not_null', 'test', 'not_null_orders_amount'))
    graph.add_edge(test.id, 'model.shop.orders#amount', 'tests')
    graph.add_node(
        Node(
            'term.revenue',
            'term',
            'Revenue',
            description='Money earned',
            attrs={'status': 'approved', 'synonyms': ['sales'], 'filters': ['paid']},
        )
    )
    graph.add_edge('term.revenue', 'model.shop.orders#amount', 'defines')
    return graph


def test_an_item_is_what_the_dataclass_makes() -> None:
    graph = small_graph()
    made = query.item(graph, graph.nodes['model.shop.orders#amount'], score=1.5, matched='words')
    by_hand = Item(
        id='model.shop.orders#amount',
        kind='column',
        label='orders.amount',
        name='amount',
        relation_kind='model',
        path='models/orders.sql',
        data_type='integer',
        description='amount of orders',
        score=1.5,
        matched='words',
    )
    assert made == by_hand
    assert hash(made) == hash(by_hand)
    assert made.to_dict() == by_hand.to_dict()
    assert repr(made) == repr(by_hand)
    assert dataclasses.asdict(made) == dataclasses.asdict(by_hand)
    assert dataclasses.replace(made, score=2.0).score == 2.0
    assert pickle.loads(pickle.dumps(made)) == made
    assert copy.copy(made) == made
    with pytest.raises(dataclasses.FrozenInstanceError):
        made.score = 3.0  # type: ignore[misc]


def test_an_item_refuses_a_field_it_does_not_have() -> None:
    graph = small_graph()
    with pytest.raises(TypeError, match='unexpected keyword argument'):
        query.item(graph, graph.nodes['model.shop.orders'], colour='red')


def test_an_impact_walk_names_what_it_reaches() -> None:
    graph = small_graph()
    direct = query.impact(graph, 'orders')
    assert set(direct.start) == {'model.shop.orders', 'model.shop.orders#id', 'model.shop.orders#amount'}
    assert direct.entities == {'order': ['orders']}
    assert [t.name for t in direct.terms] == ['Revenue']
    assert [c.label for c in direct.columns] == ['customers.total']
    assert [r.label for r in direct.relations] == ['customers']


def test_a_trace_of_a_column_says_which_columns_filter_its_relation() -> None:
    graph = small_graph()
    walk = query.trace(graph, 'customers.total')
    assert [c.label for c in walk.filtered_by] == ['orders.id']
    assert [c.label for c in walk.columns] == ['orders.amount', 'raw_orders.amount']
    assert query.trace(graph, 'customers.total', max_depth=0).columns == []


def test_a_path_says_which_way_each_step_goes() -> None:
    graph = small_graph()
    found = query.path(graph, 'raw_orders.amount', 'customers.total')
    assert found.found
    assert [s.direction for s in found.steps] == [None, 'backward', 'backward']
    assert [s.label for s in found.steps] == ['raw_orders.amount', 'orders.amount', 'customers.total']
    nowhere = query.path(graph, 'raw_orders', 'not_null_orders_amount')
    assert nowhere.start.label == 'raw_orders'


def test_a_reference_that_matches_nothing_says_what_it_may_have_meant() -> None:
    graph = small_graph()
    with pytest.raises(QueryError) as error:
        query.resolve_one(graph, 'custmers.totl')
    assert error.value.suggestions[0] == 'customers.total'
    assert error.value.hint == '`konstruct search custmers totl`'
    assert "nothing in the graph matches 'custmers.totl'; did you mean customers.total" in str(error.value)
    graph.add_node(Node('table.shop.orders', 'table', 'orders', relation='shop.main.orders'))
    graph.add_node(Node('seed.shop.orders', 'seed', 'orders_seed', relation='other.main.orders'))
    with pytest.raises(QueryError, match=re.escape("'main.orders' is ambiguous; use one of: ")):
        query.resolve_one(graph, 'main.orders')
    with pytest.raises(ValueError, match='n must be > 0'):
        query.suggest(graph, 'orders', limit=0)


def test_suggestions_are_those_difflib_chooses() -> None:
    graph = small_graph()
    rng = random.Random(4)
    names = ['orders', 'customers', 'raw_orders', 'orders.amount', 'customers.total']
    for _ in range(300):
        word = rng.choice(names)
        typed = ''.join(c if rng.random() > 0.2 else rng.choice(string.ascii_lowercase + '._') for c in word)
        needle = typed.strip().lower()
        relations = {n.relation or n.name: n for n in graph.nodes.values() if n.kind in RELATION_KINDS}
        labels = {graph.label(n).lower(): graph.label(n) for n in relations.values()}
        head, dot, tail = needle.rpartition('.')
        expected = [graph.label(n) for n in query.search_nodes(graph, typed, limit=10)]
        for match in difflib.get_close_matches(head if dot else needle, list(labels), n=3, cutoff=0.6):
            relation = next(n for n in relations.values() if graph.label(n).lower() == match)
            if dot:
                columns = {c.name.lower(): graph.label(c) for c in graph.columns_of(relation.id)}
                expected += [
                    columns[c] for c in difflib.get_close_matches(tail, list(columns), n=3, cutoff=0.6)
                ]
            expected.append(graph.label(relation))
        unique = list(dict.fromkeys(expected))
        unique.sort(key=lambda label: -difflib.SequenceMatcher(None, needle, label.lower()).ratio())
        assert query.suggest(graph, typed) == unique[:3], typed


def test_search_keeps_the_slice_a_negative_limit_makes() -> None:
    graph = small_graph()
    everything = query.search_nodes(graph, 'orders', limit=-1)
    assert [n.id for n in everything] == [n.id for n in query.search_nodes(graph, 'orders', limit=100)][:-1]
    assert query.search(graph, 'orders amount', 3).results[0].score is not None
    assert query.search(graph, 'orders', 5, kinds=['model']).results[0].id == 'model.shop.orders'


def test_list_names_files_only_in_a_graph_that_has_them() -> None:
    graph = small_graph()
    assert query.list_nodes(graph).kinds == ['model', 'seed', 'snapshot', 'source', 'table']
    graph.add_node(Node('file.parquet.x', 'file', 'x', relation='file.parquet.x'))
    listed = query.list_nodes(graph)
    assert 'file' in listed.kinds
    assert [i.kind for i in listed.items] == ['file', 'model', 'model', 'source']
    assert [i.label for i in query.list_nodes(graph, ['model', 'column', 'model']).items][:2] == [
        'customers',
        'orders',
    ]


def test_a_term_is_defined_by_name_synonym_or_column() -> None:
    graph = small_graph()
    for ref in ('revenue', ' REVENUE ', 'sales', 'term.revenue'):
        assert [t.name for t in query.define(graph, ref).terms] == ['Revenue']
    by_column = query.define(graph, 'orders.amount')
    assert by_column.column is not None
    assert by_column.column.label == 'orders.amount'
    assert by_column.terms[0].status == 'approved'
    assert by_column.terms[0].columns[0].label == 'orders.amount'
    with pytest.raises(QueryError, match='no term or column matches'):
        query.define(graph, 'revnue')
    graph.add_node(Node('table.shop.orders', 'table', 'orders', relation='other.main.orders'))
    with pytest.raises(QueryError, match=re.escape("'main.orders' is ambiguous; use one of: ")):
        query.define(graph, 'main.orders')


def test_describe_and_query_answer_for_each_kind_of_node() -> None:
    graph = small_graph()
    described = query.describe(graph, 'orders')
    assert [c.label for c in described.columns] == ['orders.id', 'orders.amount']
    assert described.tests == ['not_null_orders_amount']
    assert described.upstream == ['raw_orders (source)']
    assert described.downstream == ['customers (model)']
    assert [i.label for i in described.neighbours['upstream']] == ['raw_orders']
    assert query.describe(graph, 'revenue').defines == ['orders.amount']
    assert query.describe(graph, 'orders.amount').terms == ['Revenue (approved)']
    answer = query.query(graph, 'what breaks if I change orders amount')
    assert answer.impact is not None
    assert answer.matches[0].label in {'orders.amount', 'orders'}
    assert query.query(graph, 'zzzz').matches == []


def test_describe_finds_the_tests_on_the_columns_of_a_node_of_any_kind() -> None:
    graph = Graph()
    exposure = graph.add_node(Node('exposure.p.e', 'exposure', 'e'))
    graph.add_column(exposure, 'col')
    graph.add_node(Node('test.p.t', 'test', 'tt'))
    graph.add_edge('test.p.t', 'exposure.p.e#col', 'tests')
    described = query.describe(graph, 'exposure.p.e')
    assert described.tests == ['tt']
    assert described.columns == []


def test_an_item_has_every_field_in_its_dict_as_the_dataclass_has() -> None:
    graph = small_graph()
    made = query.item(graph, graph.nodes['model.shop.orders'])
    bare = Item(id=made.id, kind=made.kind, label=made.label, name=made.name)
    assert {k: v for k, v in vars(made).items() if k != 'path'} == {
        k: v for k, v in vars(bare).items() if k != 'path'
    }
    assert list(vars(made)) == [f.name for f in dataclasses.fields(Item)]


def test_a_lone_surrogate_is_a_lone_surrogate_in_the_hint_and_in_the_ranking() -> None:
    graph = small_graph()
    typed = 'x\udcff'
    with pytest.raises(QueryError) as error:
        query.resolve_one(graph, typed)
    assert error.value.hint == '`konstruct search x`'
    with pytest.raises(QueryError) as error:
        query.define(graph, typed)
    assert error.value.hint == '`konstruct search x\udcff`'
    assert '\ud7ff' not in str(error.value.hint)
    graph.add_node(Node('model.shop.s\udcff', 'model', 's\udcff', relation='shop.main.s\udcff'))
    graph.add_node(Node('model.shop.sab', 'model', 'sab', relation='shop.main.sab'))
    found = query.suggest(graph, 's\udcfe', limit=3)
    assert found[0] == graph.label(graph.nodes['model.shop.s\udcff'])
    assert all('\ud7ff' not in label for label in found)


def test_a_query_stops_walking_when_nothing_is_left_to_reach() -> None:
    # Run apart, with a time limit: a walk that went on for each step of the depth would not end.
    code = (
        'from tests.test_query_core import small_graph\n'
        'from konstruct.analysis import query\n'
        "found = query.query(small_graph(), 'orders', depth=100_000_000_000)\n"
        'print(len(found.edges), found.matches[0].label)\n'
    )
    done = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr[-300:]
    shallow = query.query(small_graph(), 'orders', depth=50)
    assert done.stdout.split() == [str(len(shallow.edges)), shallow.matches[0].label]


def test_columns_that_name_each_other_as_parent_have_the_label_the_graph_gives() -> None:
    graph = Graph()
    graph.add_node(Node('a#x', 'column', 'x', parent='b#y'))
    graph.add_node(Node('b#y', 'column', 'y', parent='a#x'))
    for node in graph.nodes.values():
        assert query.item(graph, node).label == graph.label(node)

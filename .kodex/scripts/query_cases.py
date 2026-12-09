"""The questions ``query_benchmark.py`` times and ``query_differential.py`` compares: each a name
and a function of a graph, for the jaffle_shop example and for the generated graph of
``query_graph.make_graph``."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from konstruct.analysis import query
from konstruct.core.graph import Graph

Case = tuple[str, Callable[[Graph], Any]]

JAFFLE: list[Case] = [
    ('impact of a column', lambda g: query.impact(g, 'stg_payments.amount')),
    ('impact of a model', lambda g: query.impact(g, 'stg_orders')),
    ('trace of a column', lambda g: query.trace(g, 'customer_ltv.lifetime_value')),
    ('path', lambda g: query.path(g, 'raw_payments', 'customer_dashboard')),
    ('search', lambda g: query.search(g, 'lifetime value', 5)),
    ('query', lambda g: query.query(g, 'what breaks if I change payment_method')),
    ('describe a model', lambda g: query.describe(g, 'orders')),
    ('describe a task', lambda g: query.describe(g, 'jaffle_shop_daily.build_customer_ltv')),
    ('list', lambda g: query.list_nodes(g)),
    ('define a term', lambda g: query.define(g, 'customer')),
    ('suggest', lambda g: query.suggest(g, 'custmers.amout')),
]

LARGE: list[Case] = [
    ('impact of a column', lambda g: query.impact(g, 'm0010.c00')),
    ('impact of a model', lambda g: query.impact(g, 'm0100')),
    ('impact of a wide model', lambda g: query.impact(g, 'm0010')),
    ('trace of a column', lambda g: query.trace(g, 'm2499.c00')),
    ('trace of a model', lambda g: query.trace(g, 'm2499')),
    ('path', lambda g: query.path(g, 'm0010.c00', 'm2499.c00')),
    ('search', lambda g: query.search(g, 'amount 5 of m0100', 20)),
    ('query', lambda g: query.query(g, 'what breaks if I change m0010')),
    ('describe a model', lambda g: query.describe(g, 'm2499')),
    ('describe a column', lambda g: query.describe(g, 'm1000.c03')),
    ('list', lambda g: query.list_nodes(g)),
    ('define a term', lambda g: query.define(g, 'revenue 40')),
    ('suggest', lambda g: query.suggest(g, 'm0100.c0')),
]

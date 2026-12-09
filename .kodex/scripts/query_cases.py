"""The questions ``query_benchmark.py`` times: each a name and a function of the module that
answers them and of a graph, for the jaffle_shop example and for the generated graph of
``query_graph.make_graph``."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from konstruct.core.graph import Graph

Case = tuple[str, Callable[[Any, Graph], Any]]
"""A name and a function of the module of questions (``konstruct.analysis.query``, or the
reference one) and a graph."""

JAFFLE: list[Case] = [
    ('impact of a column', lambda q, g: q.impact(g, 'stg_payments.amount')),
    ('impact of a model', lambda q, g: q.impact(g, 'stg_orders')),
    ('trace of a column', lambda q, g: q.trace(g, 'customer_ltv.lifetime_value')),
    ('path', lambda q, g: q.path(g, 'raw_payments', 'customer_dashboard')),
    ('search', lambda q, g: q.search(g, 'lifetime value', 5)),
    ('query', lambda q, g: q.query(g, 'what breaks if I change payment_method')),
    ('describe a model', lambda q, g: q.describe(g, 'orders')),
    ('describe a task', lambda q, g: q.describe(g, 'jaffle_shop_daily.build_customer_ltv')),
    ('list', lambda q, g: q.list_nodes(g)),
    ('define a term', lambda q, g: q.define(g, 'customer')),
    ('suggest', lambda q, g: q.suggest(g, 'custmers.amout')),
]

LARGE: list[Case] = [
    ('impact of a column', lambda q, g: q.impact(g, 'm0010.c00')),
    ('impact of a model', lambda q, g: q.impact(g, 'm0100')),
    ('impact of a wide model', lambda q, g: q.impact(g, 'm0010')),
    ('trace of a column', lambda q, g: q.trace(g, 'm2499.c00')),
    ('trace of a model', lambda q, g: q.trace(g, 'm2499')),
    ('path', lambda q, g: q.path(g, 'm0010.c00', 'm2499.c00')),
    ('search', lambda q, g: q.search(g, 'amount 5 of m0100', 20)),
    ('query', lambda q, g: q.query(g, 'what breaks if I change m0010')),
    ('describe a model', lambda q, g: q.describe(g, 'm2499')),
    ('describe a column', lambda q, g: q.describe(g, 'm1000.c03')),
    ('list', lambda q, g: q.list_nodes(g)),
    ('define a term', lambda q, g: q.define(g, 'revenue 40')),
    ('suggest', lambda q, g: q.suggest(g, 'm0100.c0')),
]

"""Check that the questions of ``konstruct.analysis.query`` answer as a reference version did.

    uv run .kodex/scripts/query_differential.py [--reference REF] [--count 3000] [--seed 1]

The reference is ``konstruct/analysis/query.py`` at the git revision ``REF`` (``origin/main`` by
default), loaded as a module of its own. It and the current module answer the same questions over
the jaffle_shop example (built with dbt, when it is installed) and over a generated graph of 50,000
columns: every question the golden and interface tests ask, and ``--count`` more built from the
graph's own ids, labels and names, with typos and random limits, depths and kinds. Each answer is
compared as plain data (``to_dict()``), as text (``str()``) and in the fields a renderer reads;
an error is compared by its type, message, suggestions and hint. Exits 1 on the first difference
it prints, after checking the rest.
"""

from __future__ import annotations

import argparse
import random
import sys
import tempfile
from pathlib import Path
from types import ModuleType
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from query_graph import jaffle_graph, load_reference, make_graph  # noqa: E402

from konstruct.analysis import query as current  # noqa: E402
from konstruct.core.graph import Graph  # noqa: E402


def settle(module: ModuleType, function: str, arguments: tuple[Any, ...], keywords: dict[str, Any]) -> Any:
    """The answer as comparable data, or the error it raised."""
    try:
        result = getattr(module, function)(*arguments, **keywords)
    except Exception as error:
        return (
            'error',
            type(error).__name__,
            str(error),
            getattr(error, 'suggestions', None),
            getattr(error, 'hint', None),
        )
    if isinstance(result, list):
        return ('list', [str(getattr(node, 'id', node)) for node in result])
    if not hasattr(result, 'to_dict'):
        return ('value', result)
    extra = {}
    for name in ('parents', 'owners', 'start', 'neighbours', 'reached_relations', 'total', 'found'):
        if hasattr(result, name):
            value = getattr(result, name)
            if name == 'neighbours' and isinstance(value, dict):
                value = {k: [i.to_dict() for i in v] for k, v in value.items()}
            elif name in ('neighbours', 'reached_relations'):
                value = [i.to_dict() for i in value]
            if name == 'start' and isinstance(value, list):
                # The ids a walk started from: as a set, since the reference listed the target twice.
                value = sorted(set(value))
            extra[name] = value.to_dict() if hasattr(value, 'to_dict') else value
    if hasattr(result, 'impact'):
        for name in ('impact', 'lineage'):
            walk = getattr(result, name)
            extra[name] = None if walk is None else (walk.parents, walk.owners, sorted(set(walk.start)))
    return ('result', result.to_dict(), str(result), extra)


def questions(
    graph: Graph, rng: random.Random, count: int
) -> list[tuple[str, tuple[Any, ...], dict[str, Any]]]:
    nodes = list(graph.nodes.values())
    relations = [n for n in nodes if n.kind in current.RELATION_KINDS]
    columns = [n for n in nodes if n.kind == 'column']
    terms = [n for n in nodes if n.kind == 'term']

    def typo(text: str) -> str:
        if len(text) < 3 or rng.random() < 0.8:
            return text
        at = rng.randrange(len(text))
        return text[:at] + rng.choice('xqz.#_ ') + text[at + 1 :]

    def reference() -> str:
        pick = rng.random()
        node = rng.choice(columns if pick < 0.5 else relations if pick < 0.8 else nodes)
        text = rng.choice([node.id, graph.label(node), node.name, graph.label(node).upper()])
        return typo(text)

    kinds_all = sorted({n.kind for n in nodes})
    words = [
        'revenue',
        'amount',
        'customer',
        'order',
        'orders',
        'payment',
        'what breaks if I change',
        'where does',
    ]
    words += [n.name for n in rng.sample(nodes, min(40, len(nodes)))]
    asked: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
    for _ in range(count):
        which = rng.randrange(10)
        depth = rng.choice([None, None, 0, 1, 2, 5])
        if which == 0:
            asked.append(('impact', (graph, reference()), {'max_depth': depth}))
        elif which == 1:
            asked.append(('trace', (graph, reference()), {'max_depth': depth}))
        elif which == 2:
            asked.append(('path', (graph, reference(), reference()), {}))
        elif which == 3:
            text = ' '.join(typo(rng.choice(words)) for _ in range(rng.randint(1, 4)))
            kinds = rng.sample(kinds_all, rng.randint(1, 2)) if rng.random() < 0.3 else None
            asked.append(('search', (graph, text), {'limit': rng.choice([0, 1, 5, 20, 50]), 'kinds': kinds}))
        elif which == 4:
            text = ' '.join(rng.choice(words) for _ in range(rng.randint(1, 6)))
            asked.append(
                ('query', (graph, text), {'limit': rng.choice([1, 3, 8]), 'depth': rng.choice([0, 1, 2])})
            )
        elif which == 5:
            asked.append(('describe', (graph, reference()), {}))
        elif which == 6:
            if terms and rng.random() < 0.6:
                term = rng.choice(terms)
                text = rng.choice([term.name, term.id, term.name.upper(), *term.attrs.get('synonyms', ['x'])])
            else:
                text = reference()
            asked.append(('define', (graph, text), {}))
        elif which == 7:
            kinds = rng.sample(kinds_all, rng.randint(1, 3)) if rng.random() < 0.5 else None
            asked.append(('list_nodes', (graph,), {'kinds': kinds}))
        elif which == 8:
            asked.append(('suggest', (graph, reference()), {'limit': rng.choice([1, 3, 5])}))
        else:
            asked.append(('resolve_one', (graph, reference()), {}))
    return asked


def jaffle_questions(graph: Graph) -> list[tuple[str, tuple[Any, ...], dict[str, Any]]]:
    """What the golden tests and the interface snapshots ask."""
    return [
        ('impact', (graph, 'stg_payments.amount'), {}),
        ('impact', (graph, 'stg_orders'), {}),
        ('trace', (graph, 'customer_ltv.lifetime_value'), {}),
        ('describe', (graph, 'orders'), {}),
        ('describe', (graph, 'jaffle_shop_daily.build_customer_ltv'), {}),
        ('path', (graph, 'raw_payments', 'customer_dashboard'), {}),
        ('list_nodes', (graph,), {}),
        ('search', (graph, 'lifetime value'), {'limit': 5}),
        ('query', (graph, 'what breaks if I change payment_method'), {}),
    ]


def compare(
    reference: ModuleType,
    name: str,
    graph: Graph,
    asked: list[Any],
    seen: dict[str, int],
    errors: dict[str, int],
) -> int:
    different = 0
    for function, arguments, keywords in asked:
        old = settle(reference, function, arguments, keywords)
        new = settle(current, function, arguments, keywords)
        seen[function] = seen.get(function, 0) + 1
        if new[0] == 'error':
            errors[function] = errors.get(function, 0) + 1
        if old != new:
            different += 1
            if different <= 5:
                shown = [a for a in arguments if not isinstance(a, Graph)]
                print(f'DIFFERENT on {name}: {function}{tuple(shown)} {keywords}')
                where = next(
                    (i for i, (a, b) in enumerate(zip(str(old), str(new), strict=False)) if a != b), 0
                )
                print('  reference:', str(old)[max(where - 200, 0) : where + 300])
                print('  current:  ', str(new)[max(where - 200, 0) : where + 300])
    return different


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--reference', default='origin/main')
    parser.add_argument('--count', type=int, default=3000)
    parser.add_argument('--seed', type=int, default=1)
    parser.add_argument('--columns', type=int, default=50_000)
    arguments = parser.parse_args()
    reference = load_reference(arguments.reference)
    rng = random.Random(arguments.seed)
    total = 0
    seen: dict[str, int] = {}
    errors: dict[str, int] = {}
    with tempfile.TemporaryDirectory(prefix='konstruct-diff-') as directory:
        graphs: list[tuple[str, Graph, list[Any]]] = []
        try:
            jaffle = jaffle_graph(Path(directory))
            graphs.append(
                ('jaffle_shop', jaffle, jaffle_questions(jaffle) + questions(jaffle, rng, arguments.count))
            )
        except SystemExit as stopped:
            print(f'jaffle_shop skipped: {stopped}')
        # Graphs a release wrote, as the compatibility corpus holds them: an orchestrated project
        # and the example, read from their files.
        newest = max(
            (d for d in (ROOT / 'tests' / 'compat').glob('v*') if d.is_dir()),
            key=lambda d: [int(part) for part in d.name[1:].split('.')],
        )
        for corpus in sorted(newest.glob('*/graph.json')):
            written = Graph.read(corpus)
            graphs.append(
                (f'{newest.name}/{corpus.parent.name}', written, questions(written, rng, arguments.count))
            )
        large = make_graph(models=max(arguments.columns // 20, 11), columns=20)
        graphs.append(('generated', large, questions(large, rng, arguments.count)))
        for name, graph, asked in graphs:
            different = compare(reference, name, graph, asked, seen, errors)
            total += different
            print(f'{name}: {len(asked)} questions, {different} different')
    print('by function:', dict(sorted(seen.items())))
    print('of which errors:', dict(sorted(errors.items())))
    sys.exit(1 if total else 0)


if __name__ == '__main__':
    main()

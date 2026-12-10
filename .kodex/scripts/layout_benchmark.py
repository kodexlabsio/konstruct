"""Time the terminal layout: the Python it replaced against the Rust core.

The old module is read from git (``v0.13.53``, the release before the port, by default, or any ref
that still holds ``konstruct/interfaces/layout.py`` as Python) into a temporary file and loaded
from there. Each job runs on generated input and is checked to give the same text from both before
it is timed (the best of ``--repeats`` runs):

* ``building``: lines made of a few styled runs each, as the renderers make them;
* ``plain table``: rows of columns for a pipe, as strings and as ``(text, role)`` pairs;
* ``terminal table``: the same rows fitted to a coloured 120-column terminal;
* ``tree``: a lineage tree on a terminal;
* ``sql``: statements of a few hundred tokens highlighted;
* ``wrap``: a long paragraph and formulas wrapped to a terminal.

Usage:
    uv run .kodex/scripts/layout_benchmark.py
    uv run .kodex/scripts/layout_benchmark.py --rows 50000 --ref v0.13.53
"""

from __future__ import annotations

import argparse
import importlib.util
import random
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from konstruct.interfaces import layout as new

ROOT = Path(__file__).resolve().parents[2]


def load_old(ref: str) -> Any:
    source = subprocess.run(
        ['git', 'show', f'{ref}:konstruct/interfaces/layout.py'],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    if '_core.layout' in source:
        sys.exit(f'{ref} already holds the Rust version; pass the ref before the port')
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / 'layout_old.py'
        path.write_text(source)
        spec = importlib.util.spec_from_file_location('layout_old', path)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        sys.modules['layout_old'] = module
        spec.loader.exec_module(module)
    return module


def best(work: Callable[[], Any], repeats: int) -> tuple[float, Any]:
    result = None
    times = []
    for _ in range(repeats):
        start = time.perf_counter()
        result = work()
        times.append(time.perf_counter() - start)
    return min(times), result


def rows_of(count: int) -> list[list[Any]]:
    rng = random.Random(7)
    kinds = ['model', 'seed', 'source', 'snapshot']
    return [
        [
            f'analytics.marts.orders_{i}',
            kinds[rng.randrange(4)],
            f'models/marts/orders_{i}.sql',
            str(rng.randrange(1000)),
            ('ok', 'ok') if i % 3 else ('stale', 'warn'),
            f'The orders mart number {i}, one row per order placed',
        ]
        for i in range(count)
    ]


def build(module: Any, count: int) -> list[Any]:
    out = []
    for i in range(count):
        line = module.Text(('model', 'subject'), ' ')
        line.append(f'analytics.marts.orders_{i}')
        line.append((f' ({i} columns)', 'dim'))
        line.append(module.Text(('ok', 'ok'), ' fresh'))
        out.append(line)
    return out


def tree_of(module: Any, count: int) -> Any:
    root = module.Branch(('orders', 'subject'), ['model'])
    layer = [root]
    made = 1
    while made < count:
        following = []
        for parent in layer:
            for _ in range(3):
                if made >= count:
                    break
                child = module.Branch(f'stg_customers_{made}.customer_id', [str(made), ('stale', 'warn')])
                parent.children.append(child)
                following.append(child)
                made += 1
        layer = following
    return root


SQL = (
    "SELECT o.id, COUNT(DISTINCT c.id) AS customers, SUM(CASE WHEN o.status = 'completed' THEN o.amount ELSE 0 END)"
    ' AS total, MAX(o.ordered_at) OVER (PARTITION BY c.id ORDER BY o.ordered_at ROWS BETWEEN UNBOUNDED PRECEDING AND '
    'CURRENT ROW) AS latest FROM analytics.orders AS o LEFT JOIN analytics.customers AS c ON c.id = o.customer_id '
    "WHERE o.ordered_at >= '2024-01-01' AND o.amount IS NOT NULL GROUP BY 1, c.id HAVING SUM(o.amount) > 100.5 "
) * 4


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--ref', default='v0.13.53')
    parser.add_argument('--rows', type=int, default=20000)
    parser.add_argument('--repeats', type=int, default=5)
    args = parser.parse_args()
    old = load_old(args.ref)
    rows = rows_of(args.rows)
    pipe = {m: m.Style() for m in (old, new)}
    terminal = {m: m.Style(colour=True, unicode=True, width=120) for m in (old, new)}

    def row(label: str, run: Callable[[Any], Any], same: Callable[[Any], Any]) -> None:
        t_old, a = best(lambda: run(old), args.repeats)
        t_new, b = best(lambda: run(new), args.repeats)
        assert same(a) == same(b), label
        print(f'{label:<34} old {t_old * 1000:9.1f} ms  new {t_new * 1000:9.1f} ms  {t_old / t_new:6.2f}x')

    def drawn(module: Any, lines: list[Any], style: Any) -> str:
        return style.render(lines)  # type: ignore[no-any-return]

    print(f'{args.rows} rows, best of {args.repeats}')
    row(
        'building 4-run lines',
        lambda m: build(m, args.rows),
        lambda lines: [line.plain for line in lines],
    )
    row(
        'plain table (6 columns)',
        lambda m: m.table(pipe[m], rows, right=[3], headers=['name', 'kind', 'path', 'n', 'status', 'about']),
        lambda lines: [line.plain for line in lines],
    )
    pairs = [[(c, 'dim') if isinstance(c, str) and i % 2 else c for i, c in enumerate(r)] for r in rows]
    row(
        'plain table (pair cells)',
        lambda m: m.table(
            pipe[m], pairs, right=[3], headers=['name', 'kind', 'path', 'n', 'status', 'about']
        ),
        lambda lines: [line.plain for line in lines],
    )
    row(
        'terminal table (colour, 120 cols)',
        lambda m: terminal[m].render(m.table(terminal[m], rows, right=[3], flex=5, drop=[2])),
        lambda text: text,
    )
    nodes = max(args.rows // 4, 100)
    row(
        f'tree of {nodes} nodes on a terminal',
        lambda m: terminal[m].render(m.tree(terminal[m], tree_of(m, nodes), flex=0)),
        lambda text: text,
    )
    row(
        'sql, 2,000 statements',
        lambda m: [m.sql(SQL) for _ in range(2000)],
        lambda found: [t.plain for t in found[:3]] + [str(t.parts[:5]) for t in found[:3]],
    )
    prose = ' '.join(f'word{i}' for i in range(4000))
    row(
        'wrap, 4,000 words x 200',
        lambda m: [m.paragraph(terminal[m], prose) for _ in range(200)],
        lambda found: [[t.plain for t in lines] for lines in found[:2]],
    )


if __name__ == '__main__':
    main()

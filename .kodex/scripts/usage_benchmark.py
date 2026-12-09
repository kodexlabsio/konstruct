"""Time the usage module's work: the Python it replaced against the Rust core.

The old module is read from git (``v0.13.52``, the release before the port, by default, or any ref that still holds
``konstruct/inputs/usage.py`` as Python) into a temporary file and loaded from there. Three jobs run
on generated input, each checked to give the same answer from both before it is timed:

* ``aggregate``: runs and distinct users per column of query-history rows, the parser a cheap
  lookup so that what is timed is the counting and not sqlglot;
* ``history``: the rows of a Databricks history split into texts shown and runs withheld;
* ``sql``: the five queries the readers send, built many times.

Usage:
    uv run .kodex/scripts/usage_benchmark.py
    uv run .kodex/scripts/usage_benchmark.py --rows 1000000 --ref v0.13.52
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

from konstruct.inputs import usage as new

ROOT = Path(__file__).resolve().parents[2]


def load_old(ref: str) -> Any:
    source = subprocess.run(
        ['git', 'show', f'{ref}:konstruct/inputs/usage.py'],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    if '_core.usage_aggregate' in source:
        sys.exit(f'{ref} already holds the Rust version; pass the ref before the port')
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / 'usage_old.py'
        path.write_text(source)
        spec = importlib.util.spec_from_file_location('usage_old', path)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        sys.modules['usage_old'] = module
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


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument('--rows', type=int, default=500_000)
    parser.add_argument('--texts', type=int, default=5_000, help='distinct query texts among the rows')
    parser.add_argument('--repeats', type=int, default=5)
    parser.add_argument('--ref', default='v0.13.52')
    args = parser.parse_args()
    old = load_old(args.ref)
    rng = random.Random(7)
    relations = [f'shop.mart.t{i}' for i in range(300)]
    columns = [f'c{i}' for i in range(40)]
    parsed = {
        f'select {i} from t': sorted(
            {(rng.choice(relations), rng.choice(columns)) for _ in range(rng.randint(2, 12))}
        )
        for i in range(args.texts)
    }
    texts = list(parsed)
    users = [f'user{i}@example.com' for i in range(800)]
    rows = [(rng.choice(texts), rng.choice([*users, None]), rng.randint(1, 20)) for _ in range(args.rows)]
    rows.append(('', 'ann', 1))

    def parse(text: str) -> list[tuple[str, str]]:
        if text.endswith('7 from t'):
            raise ValueError('cannot parse')
        return parsed[text] + parsed[text][:2]

    def counted(module: Any) -> list[tuple[str, str, int, int]]:
        return [
            (u.relation, u.column, u.queries, u.users) for u in module.aggregate_queries(iter(rows), parse)
        ]

    print(f'{args.rows:,} rows, {args.texts:,} distinct texts, best of {args.repeats}')
    results: list[tuple[str, float, float]] = []

    def compare(name: str, old_work: Callable[[], Any], new_work: Callable[[], Any]) -> None:
        old_time, old_result = best(old_work, args.repeats)
        new_time, new_result = best(new_work, args.repeats)
        assert old_result == new_result, f'{name}: the two disagree'
        results.append((name, old_time, new_time))

    compare('aggregate', lambda: counted(old), lambda: counted(new))

    history_rows = [
        (f'{text} /* {i % 50} */', user, runs) if i % 9 else ('<REDACTED>', user, runs)
        for i, (text, user, runs) in enumerate(rows)
    ]

    def history(module: Any) -> Any:
        found = module._history(history_rows, '<REDACTED>')
        return [(q.text, q.user, q.runs) for q in found.queries], found.redacted, found.notes

    compare('history', lambda: history(old), lambda: history(new))

    settings = new.UsageSettings(days=30, exclude_users=['dbt_svc', "O'Brien", 'airflow'], max_queries=5000)
    old_settings = old.UsageSettings(**vars(settings))

    def queries(module: Any, config: Any) -> list[str]:
        out = []
        for _ in range(20_000):
            out += [
                module.snowflake_sql(config),
                module.databricks_sql(config),
                module.bigquery_sql('acme', 'EU', config),
                module.snowflake_history_sql(config),
                module.databricks_history_sql(config),
            ]
        return out[-5:]

    compare('sql', lambda: queries(old, old_settings), lambda: queries(new, settings))
    print(f'{"job":<10}{"python":>12}{"core":>12}{"speedup":>10}')
    for name, old_time, new_time in results:
        print(f'{name:<10}{old_time * 1000:>10.1f}ms{new_time * 1000:>10.1f}ms{old_time / new_time:>9.1f}x')


if __name__ == '__main__':
    main()

"""Measure `konstruct heal`: the whole command on the plain SQL fixture and on a generated project.

It copies the fixture `tests/fixtures/heal_shop`, builds its graph and heals

    rename raw.orders.amount to total

with 3 twins of 300 rows. It then generates a project of N models (default 500) over the same raw
tables, in chains of 10 models of which the first of each chain reads `raw.orders.amount`, and heals the
same change there, printing the seconds of each phase of the command and what was healed.

Usage:
    uv run .kodex/scripts/heal_benchmark.py          # 500 generated models
    uv run .kodex/scripts/heal_benchmark.py 100
"""

from __future__ import annotations

import shutil
import sys
import tempfile
import time
from pathlib import Path

from konstruct import Project

FIXTURE = Path(__file__).resolve().parents[2] / 'tests' / 'fixtures' / 'heal_shop'
TEXT = 'rename raw.orders.amount to total'
CHAIN = 10


def generate(root: Path, models: int) -> None:
    (root / 'sql' / 'models').mkdir(parents=True)
    shutil.copy(FIXTURE / 'sql' / 'raw_schema.sql', root / 'sql' / 'raw_schema.sql')
    for i in range(models):
        name = f'analytics.m{i:04d}'
        if i % CHAIN == 0:
            body = (
                'SELECT o.customer_id, o.status, o.amount AS amount, o.order_date '
                'FROM raw.orders AS o WHERE o.amount > 0'
            )
        elif i % 2 == 0:
            body = (
                f'SELECT p.customer_id, p.status, SUM(p.amount) AS amount, MAX(p.order_date) AS order_date '
                f'FROM analytics.m{i - 1:04d} AS p GROUP BY p.customer_id, p.status'
            )
        else:
            body = (
                f'SELECT p.customer_id, p.status, p.amount + 1 AS amount, p.order_date '
                f'FROM analytics.m{i - 1:04d} AS p'
            )
        (root / 'sql' / 'models' / f'm{i:04d}.sql').write_text(
            f'CREATE TABLE {name} AS {body};\n', encoding='utf-8'
        )


def run(label: str, root: Path, work: Path) -> None:
    started = time.perf_counter()
    project = Project(root)
    project.build(run_dbt=False, warehouses=False)
    built = time.perf_counter() - started
    started = time.perf_counter()
    result = project.heal(TEXT, runs=3, rows=300, out=work / f'heal-{label}')
    whole = time.perf_counter() - started
    print(f'{label}: build {built:6.2f} s, heal and prove {whole:6.2f} s')
    print(
        f'  {len(result.healed)} healed, {len(result.unhealed)} not healed, '
        f'{result.checked} relations checked, {result.identical} identical, proved: {result.proved}'
    )
    for phase, seconds in sorted(getattr(result, 'seconds', {}).items()):
        print(f'  {phase:<14} {seconds:7.2f} s')


def main(models: int) -> None:
    work = Path(tempfile.mkdtemp(prefix='konstruct-heal-bench-'))
    try:
        shop = work / 'shop'
        shutil.copytree(FIXTURE, shop)
        run('fixture', shop, work)
        big = work / 'generated'
        generate(big, models)
        run(f'{models} models', big, work)
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == '__main__':
    main(int(sys.argv[1]) if len(sys.argv) > 1 else 500)

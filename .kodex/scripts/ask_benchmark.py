"""Measure what Konstruct adds to `konstruct ask` and `konstruct agent`: the answer guard's
throughput, and the time of everything Konstruct does in a run, with the model's turns replayed.

The guard is timed on a generated answer of ``WORDS`` words: prose with one reference to a computed
value, one number written by hand, one date and one year in every sentence, read by
``guard.check`` (references rendered, every other number refused or set aside), and the same
answer with every reference written out as a number, read by ``guard.trace`` against 1,000
values (each number matched to a value, or to a pair of values of one column).

The runs use the plain SQL fixture of the tests (``tests/fixtures/ask_shop``: data files, no dbt)
and a recorded conversation (``Replay``), so the model takes no time and what is measured is
Konstruct's own work: the tools, the queries checked and run read-only, the guard and its round,
the receipt and ask.json; and for ``agent``, the copies, the edits, the builds, the gate, the
checks and the metrics computed before and after, over two rounds.

Usage:
    uv run .kodex/scripts/ask_benchmark.py            # 36,000 words (the guard reads at most 2,000 references), 5 runs
    uv run .kodex/scripts/ask_benchmark.py 10000 --runs 3
"""

from __future__ import annotations

import argparse
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
SHOP = ROOT / 'tests' / 'fixtures' / 'ask_shop'
SENTENCE = (
    'In March 2026 the north region brought {ref} against 1,234.5 the month before, '
    'on 2026-03-14, as the approved definition counts it.'
)


def median(times: list[float]) -> float:
    return statistics.median(times)


def guard_numbers(words: int, runs: int) -> dict[str, float]:
    from konstruct.analysis import guard

    values = [(f'r{i // 10 + 1}.v[{i % 10 + 1}]', 1000.0 + i * 7.25) for i in range(1000)]
    per = len(SENTENCE.split())
    count = max(1, words // per)
    template = ' '.join(
        SENTENCE.format(ref=f'{{{{r{i % 100 + 1}.v[{i % 10 + 1}] | number:2}}}}') for i in range(count)
    )
    plain = ' '.join(SENTENCE.format(ref=f'{1000.0 + (i % 1000) * 7.25:,.2f}') for i in range(count))
    checked = guard.check(template, '', values)
    assert len(checked.references) == count and len(checked.refused) == count
    found: dict[str, float] = {'words': float(len(template.split())), 'characters': float(len(template))}
    for name, run in (
        ('check', lambda: guard.check(template, '', values)),
        ('trace', lambda: guard.trace(plain, values)),
    ):
        times = []
        for _ in range(runs):
            started = time.perf_counter()
            run()
            times.append(time.perf_counter() - started)
        found[name] = median(times)
    return found


def shop(directory: Path) -> Path:
    from konstruct import Project

    root = directory / 'shop'
    shutil.copytree(SHOP, root)
    environment = {**os.environ, 'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1'}
    base = ['git', '-c', 'user.name=b', '-c', 'user.email=b@localhost', '-c', 'commit.gpgsign=false']
    for args in (['init', '--quiet'], ['add', '--all'], ['commit', '--quiet', '-m', 'fixture']):
        subprocess.run([*base, *args], cwd=root, env=environment, check=True, capture_output=True)
    Project(root).build(run_dbt=False, warehouses=False)
    return root


def _turn(*blocks: dict[str, Any], stop: str = 'tool_use') -> dict[str, Any]:
    return {'content': list(blocks), 'stop_reason': stop, 'model': 'claude-opus-5-5', 'usage': {}}


def _use(id: str, name: str, given: dict[str, Any]) -> dict[str, Any]:
    return {'type': 'tool_use', 'id': id, 'name': name, 'input': given}


def _said(text: str) -> dict[str, Any]:
    return _turn({'type': 'text', 'text': text}, stop='end_turn')


def ask_run(root: Path) -> tuple[float, float, float]:
    from konstruct import Project
    from konstruct.interfaces.ask import ask
    from konstruct.interfaces.claude import Replay

    monthly = 'select month, revenue, orders from main.monthly_revenue order by month'
    client = Replay(
        [
            _turn(
                _use('a', 'define', {'ref': 'revenue'}),
                _use('b', 'run_metric_query', {'metric': 'order amount', 'purpose': 'total'}),
                _use('c', 'run_metric_query', {'sql': monthly, 'purpose': 'by month'}),
            ),
            _said('Revenue was £581.41 in February, up 88.5%, and order amount £2,339.76.'),
            _said(
                'Revenue was £{{r2.revenue[2] | number:2}} in February, up '
                '{{(r2.revenue[2] - r2.revenue[1]) / r2.revenue[1] | percent:1}}, and order amount '
                '£{{r1 | number:2}}.'
            ),
        ]
    )
    started = time.perf_counter()
    answer = ask(Project(root), 'What was revenue in February 2026?', client=client)
    total = time.perf_counter() - started
    assert answer.verified and answer.rounds == 1
    return total, answer.usage.tool_seconds, answer.usage.model_seconds


def agent_run(root: Path) -> tuple[float, float]:
    from konstruct import Project
    from konstruct.interfaces.agent import agent
    from konstruct.interfaces.claude import Replay

    failed = ("where status = 'settled'", "where status in ('settled', 'failed')")
    region = ('count(o.order_id) as orders', 'count(o.order_id) as orders, count(distinct o.order_id) as d')

    def edit(id: str, path: str, old: str, new: str) -> dict[str, Any]:
        return _use(id, 'edit_file', {'path': path, 'old_text': old, 'new_text': new})

    client = Replay(
        [
            _turn(edit('a', 'sql/stg_payments.sql', *failed), _use('b', 'run_gate', {})),
            _said('Counts failed payments.'),
            _turn(
                edit('c', 'sql/stg_payments.sql', failed[1], failed[0]),
                edit('d', 'sql/region_customers.sql', *region),
                _use('e', 'run_gate', {}),
            ),
            _said('Adds distinct orders per region.'),
        ]
    )
    started = time.perf_counter()
    change = agent(Project(root), 'Add distinct orders per region', client=client)
    total = time.perf_counter() - started
    assert change.passed and change.rounds == 1
    return total, change.verify_seconds


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n', 1)[0])
    parser.add_argument('words', nargs='?', type=int, default=36_000)
    parser.add_argument('--runs', type=int, default=5)
    args = parser.parse_args()
    found = guard_numbers(args.words, args.runs)
    print(f'answer: {found["words"]:,.0f} words, {found["characters"]:,.0f} characters')
    for name in ('check', 'trace'):
        seconds = found[name]
        print(
            f'guard.{name}: {seconds * 1000:,.1f} ms, {found["words"] / seconds:,.0f} words/s, '
            f'{found["characters"] / seconds / 1e6:,.1f} M characters/s'
        )
    with tempfile.TemporaryDirectory(prefix='konstruct-ask-benchmark-') as directory:
        asks, agents = [], []
        for index in range(args.runs):
            asks.append(ask_run(shop(Path(directory) / f'ask{index}')))
            agents.append(agent_run(shop(Path(directory) / f'agent{index}')))
    print(
        f'ask, 3 requests, 3 tool calls, 1 guard round: {median([a[0] for a in asks]):.2f} s in all, '
        f'tools {median([a[1] for a in asks]):.2f} s, model {median([a[2] for a in asks]):.3f} s (replayed)'
    )
    print(
        f'agent, 4 requests, 5 tool calls, 1 round: {median([a[0] for a in agents]):.2f} s in all, '
        f'verification {median([a[1] for a in agents]):.2f} s'
    )
    return 0


if __name__ == '__main__':
    sys.exit(main())

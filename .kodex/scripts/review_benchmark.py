"""Measure the pull request review: the meaning of a change, and its data effect on the seeds.

Generates the project tests/test_scale.py's make_project makes (dbt models in layers, each joining
two earlier ones), with the tables its first ten models read as dbt seeds of a few hundred rows
(tests/test_review.py's add_seeds) and a measure defined on a model three quarters of the way down,
commits it, then commits a change to that model's formula. After a build it times, in one process
and with no cache, as in CI:

* ``Project.review`` against the commit before (both worlds built, and the diff);
* ``Project.review_effect`` on the seeds (the review again, then the measured model and every model
  on its way built at both sides from the seeds, and compared).

Each is given as wall time and as CPU time (this process and the worker processes the builds
start), which a busy machine changes less.

Usage:
    uv run .kodex/scripts/review_benchmark.py                 # 2,000 models
    uv run .kodex/scripts/review_benchmark.py --models 500 --rows 1000
"""

from __future__ import annotations

import argparse
import os
import resource
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tests.test_review import _generated  # noqa: E402


def cpu() -> float:
    used = [resource.getrusage(who) for who in (resource.RUSAGE_SELF, resource.RUSAGE_CHILDREN)]
    return sum(u.ru_utime + u.ru_stime for u in used)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--models', type=int, default=2000)
    parser.add_argument('--rows', type=int, default=500, help='rows in each seed')
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='konstruct-review-') as work:
        os.environ['CI'] = 'true'  # no cache, as in the Action
        os.environ['XDG_CACHE_HOME'] = str(Path(work) / 'cache')
        project, _ = _generated(Path(work) / 'project', args.models, rows=args.rows)
        for name, run in (
            ('review', lambda: project.review('HEAD~1')),
            ('review_effect, seeds', lambda: project.review_effect('HEAD~1', seeds=True)),
        ):
            wall, used = time.perf_counter(), cpu()
            result = run()
            wall, used = time.perf_counter() - wall, cpu() - used
            changes = [
                (c.name, c.measured_at, c.effect.summary() if c.effect else None) for c in result.changes
            ]
            print(f'{name}: {wall:.1f} s wall, {used:.1f} s CPU; {changes}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

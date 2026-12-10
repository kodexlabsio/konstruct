"""Time the seed loader: the Python it replaced against the Rust core.

The old module is read from git (``v0.13.53``, the ref before the port, by default, or any
ref that still holds ``konstruct/analysis/seedfiles.py`` as Python) into a temporary file and
loaded from there. Three jobs run on a generated project, each checked to give the same answer
from both before it is timed:

* ``find``: the seeds of a graph of many seeds, each path checked and its file opened;
* ``read``: one large seed file read whole;
* ``load``: several large seed files read into a DuckDB connection, timed with the peak memory of
  the process, which is where the old module held each file whole.

Usage:
    uv run .kodex/scripts/seedfiles_benchmark.py
    uv run .kodex/scripts/seedfiles_benchmark.py --seeds 5000 --megabytes 64 --files 6
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import resource
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]


def load_old(ref: str) -> Any:
    source = subprocess.run(
        ['git', 'show', f'{ref}:konstruct/analysis/seedfiles.py'],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    if '_core.seedfiles' in source:
        sys.exit(f'{ref} already holds the Rust version; pass the ref before the port')
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / 'seedfiles_old.py'
        path.write_text(source)
        spec = importlib.util.spec_from_file_location('seedfiles_old', path)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        sys.modules['seedfiles_old'] = module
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


def project(folder: Path, seeds: int, megabytes: int, files: int) -> None:
    (folder / 'seeds').mkdir()
    for index in range(seeds):
        (folder / 'seeds' / f's{index}.csv').write_text('id,v\n1,x\n')
    row = b'123456,abcdefghijklmnopqrstuvwxyz,2024-01-01,19.99\n'
    block = row * 20_000
    for index in range(files):
        with (folder / f'big{index}.csv').open('wb') as out:
            out.write(b'id,name,day,amount\n')
            for _ in range(megabytes * 1024 * 1024 // len(block)):
                out.write(block)


def graph_of(folder: Path, seeds: int) -> Any:
    from konstruct.core.graph import Graph, Node

    graph = Graph()
    for index in range(seeds):
        graph.add_node(
            Node(
                f'seed.p.s{index}',
                'seed',
                f's{index}',
                relation=f'db.main.s{index}',
                path=f'seeds/s{index}.csv',
            )
        )
    return graph


def measure(which: str, ref: str, folder: Path, files: int) -> None:
    """Run in its own process: the time of one ``load_seeds`` and the process's peak memory."""
    import duckdb

    module = load_old(ref) if which == 'old' else sys.modules['konstruct.analysis.seedfiles']
    seeds = {f'db.main.big{i}': module.SeedFile(f'db.main.big{i}', f'big{i}.csv') for i in range(files)}
    con = duckdb.connect()
    start = time.perf_counter()
    tables, skipped = module.load_seeds(con, folder, seeds)
    elapsed = time.perf_counter() - start
    rows = sum(con.execute(f'SELECT count(*) FROM {t}').fetchone()[0] for t in tables.values())  # type: ignore[index]
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
    print(json.dumps({'seconds': elapsed, 'peak_mb': peak, 'rows': rows, 'skipped': skipped}))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--ref', default='v0.13.53')
    parser.add_argument('--seeds', type=int, default=3000)
    parser.add_argument('--megabytes', type=int, default=64)
    parser.add_argument('--files', type=int, default=4)
    parser.add_argument('--repeats', type=int, default=5)
    parser.add_argument('--measure', choices=['old', 'new'])
    parser.add_argument('--folder')
    args = parser.parse_args()
    from konstruct.analysis import seedfiles as new

    if args.measure:
        measure(args.measure, args.ref, Path(args.folder), args.files)
        return
    old = load_old(args.ref)
    with tempfile.TemporaryDirectory() as scratch:
        folder = Path(scratch).resolve()
        project(folder, args.seeds, args.megabytes, args.files)
        graph = graph_of(folder, args.seeds)
        print(f'{args.seeds} seeds, {args.files} files of {args.megabytes} MB, best of {args.repeats}')

        def old_found() -> Any:
            return old.seed_files(graph, folder)

        def new_found() -> Any:
            return new.seed_files(graph, folder)

        t_old, a = best(old_found, args.repeats)
        t_new, b = best(new_found, args.repeats)
        assert {k: (v.path, v.delimiter) for k, v in a.items()} == {
            k: (v.path, v.delimiter) for k, v in b.items()
        }
        print(f'find  old {t_old * 1000:8.1f} ms  new {t_new * 1000:8.1f} ms  {t_old / t_new:5.2f}x')

        t_old, a = best(lambda: old.read_seed(folder, 'big0.csv'), args.repeats)
        t_new, b = best(lambda: new.read_seed(folder, 'big0.csv'), args.repeats)
        assert a == b
        print(f'read  old {t_old * 1000:8.1f} ms  new {t_new * 1000:8.1f} ms  {t_old / t_new:5.2f}x')

        results = {}
        for which in ('old', 'new'):
            runs = []
            for _ in range(3):
                command = [
                    sys.executable,
                    __file__,
                    '--measure',
                    which,
                    '--ref',
                    args.ref,
                    '--folder',
                    str(folder),
                ]
                command += ['--files', str(args.files)]
                out = subprocess.run(command, check=True, capture_output=True, text=True).stdout
                runs.append(json.loads(out.strip().splitlines()[-1]))
            results[which] = min(runs, key=lambda r: r['seconds'])
        o, n = results['old'], results['new']
        assert (o['rows'], o['skipped']) == (n['rows'], n['skipped'])
        print(
            f'load  old {o["seconds"] * 1000:8.1f} ms {o["peak_mb"]:7.0f} MB peak  '
            f'new {n["seconds"] * 1000:8.1f} ms {n["peak_mb"]:7.0f} MB peak  {o["seconds"] / n["seconds"]:5.2f}x'
        )


if __name__ == '__main__':
    main()

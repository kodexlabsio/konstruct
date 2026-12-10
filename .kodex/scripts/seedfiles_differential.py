"""Compare the seed loader's Rust core with the Python it replaced, on generated input.

The old module is read from git (``v0.13.53`` by default, or any ref that still holds
``konstruct/analysis/seedfiles.py`` as Python) into a temporary file and loaded from there.
Hypothesis generates paths, graphs, options and file trees (links, hard links, FIFOs, folders);
each is given to both and the answers, errors included, must match.

Usage:
    uv run .kodex/scripts/seedfiles_differential.py [--ref v0.13.53] [--examples 3000]
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import duckdb
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from konstruct.analysis import seedfiles as new
from konstruct.core.graph import Graph, Node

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


PIECES = st.sampled_from(
    ['.', '..', 'seeds', 'a', 'b.csv', '.git', '.GIT', 'git~1', 'GIT~12', '.git.', '.git ', 'x:', ':', '/', '//',
     '\\', '\0', '‌', '﻿', '‪', 'C:', 'é', 'İ', '\u212a', '\u0661', '\udc80', '\ud800', '퟿', ' ',
     '~', 'git', '.csv', 'K']
)  # fmt: skip
PATHS = st.lists(PIECES, max_size=7).map(''.join)
SCALARS = st.one_of(
    st.none(),
    st.integers(),
    st.sampled_from([',', ';', '\t', '|', '', ';;', '\n', '\r', '\0', 'é', '\udc80', "'", '퟿']),
)
TYPES = st.one_of(
    st.sampled_from(['varchar', 'decimal(10,2)', ' int ', 'a); x', 'decimal ( 3 )', 'x(\u0661)', 'y(\x1c1)', '1a', '']),
    st.text(max_size=6),
    st.integers(),
)  # fmt: skip
COLUMN_TYPES = st.one_of(
    st.none(),
    st.integers(),
    st.dictionaries(st.one_of(st.text(max_size=4), st.integers()), TYPES, max_size=3),
)


def outcome(work: Any) -> tuple[str, Any]:
    try:
        return 'ok', work()
    except BaseException as error:
        return type(error).__name__, str(error)


def prepare(root: Path) -> None:
    (root / 'seeds').mkdir()
    (root / 'a').mkdir()
    (root / 'seeds' / 'a.csv').write_text('id,v\n1,x\n')
    (root / 'a' / 'b.csv').write_text('id;v\n1;y\n')
    (root / 'b.csv').write_text('id\n1\n')
    (root / 'twin.csv').hardlink_to(root / 'b.csv')
    (root / 'link.csv').symlink_to(root / 'b.csv')
    (root / 'dirlink').symlink_to(root / 'a', target_is_directory=True)
    os.mkfifo(root / 'fifo.csv')
    (root / '.git').mkdir()
    (root / '.git' / 'x.csv').write_text('id\n1\n')


def check(old: Any, ref: str, examples: int) -> None:
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder).resolve()
        prepare(root)
        paths = st.one_of(
            PATHS,
            st.sampled_from(
                ['seeds/a.csv', 'a/b.csv', 'b.csv', 'twin.csv', 'link.csv', 'dirlink/b.csv', 'fifo.csv', 'seeds',
                 'seeds/missing.csv', 'missing/x.csv', 'b.csv/x', './seeds//a.csv', 'a/./b.csv', '.git/x.csv']
            ),
        )  # fmt: skip

        @settings(max_examples=examples, deadline=None, suppress_health_check=list(HealthCheck))
        @given(paths)
        def read(path: str) -> None:
            assert outcome(lambda: old.read_seed(root, path)) == outcome(lambda: new.read_seed(root, path)), (
                path
            )

        @settings(max_examples=examples, deadline=None, suppress_health_check=list(HealthCheck))
        @given(
            st.lists(
                st.tuples(
                    st.sampled_from(['seed', 'seed', 'seed', 'model', None]),
                    st.sampled_from(['db.main.a', 'db.main.b', 'db.main.c', '', None]),
                    paths,
                    SCALARS,
                    COLUMN_TYPES,
                ),
                max_size=5,
            )
        )
        def find(specs: list[tuple[Any, Any, Any, Any, Any]]) -> None:
            graph = Graph()
            for index, (kind, relation, path, delimiter, types) in enumerate(specs):
                attrs = {}
                if delimiter is not None:
                    attrs['delimiter'] = delimiter
                if types is not None:
                    attrs['column_types'] = types
                graph.add_node(
                    Node(f'n{index}', kind or 'seed', f'n{index}', relation=relation, path=path, attrs=attrs)
                )
            before = outcome(lambda: old.seed_files(graph, root))
            after = outcome(lambda: new.seed_files(graph, root))
            if before[0] == 'ok' and after[0] == 'ok':
                left = {
                    k: (v.relation, v.path, v.delimiter, dict(v.column_types)) for k, v in before[1].items()
                }
                right = {
                    k: (v.relation, v.path, v.delimiter, dict(v.column_types)) for k, v in after[1].items()
                }
                assert list(left.items()) == list(right.items()), specs
            else:
                assert before == after, specs

        @settings(
            max_examples=max(examples // 10, 20), deadline=None, suppress_health_check=list(HealthCheck)
        )
        @given(
            st.lists(
                st.tuples(paths, st.sampled_from([',', ';', '|']), st.dictionaries(st.sampled_from(['id', 'v']), st.sampled_from(['varchar', 'integer', 'bogus type']), max_size=2)),
                min_size=1,
                max_size=4,
            ),
            st.sampled_from([None, 30, 10**9]),
            st.sampled_from([None, 40, 10**9]),
            st.sampled_from([None, '1GB']),
        )  # fmt: skip
        def load(items: list[Any], max_bytes: Any, max_total: Any, memory: Any) -> None:
            seeds_old = {
                f'db.main.s{i}': old.SeedFile(f'db.main.s{i}', p, d, t) for i, (p, d, t) in enumerate(items)
            }
            seeds_new = {
                k: new.SeedFile(v.relation, v.path, v.delimiter, v.column_types) for k, v in seeds_old.items()
            }
            results = []
            for module, seeds in ((old, seeds_old), (new, seeds_new)):
                saved = (module.MAX_BYTES, module.MAX_TOTAL_BYTES)
                if max_bytes:
                    module.MAX_BYTES = max_bytes
                if max_total:
                    module.MAX_TOTAL_BYTES = max_total
                con = duckdb.connect()
                try:

                    def run(module: Any = module, con: Any = con, seeds: Any = seeds) -> Any:
                        tables, skipped = module.load_seeds(con, root, seeds, memory_limit=memory)
                        rows = {
                            k: con.execute(f'SELECT * FROM {t} ORDER BY ALL').fetchall()
                            for k, t in tables.items()
                        }
                        return tables, skipped, rows

                    results.append(outcome(run))
                finally:
                    module.MAX_BYTES, module.MAX_TOTAL_BYTES = saved
                    con.close()
            assert results[0] == results[1], (items, max_bytes, max_total, results)

        def fixed() -> None:
            """Reads that fail or cannot start: a file the system cannot read, roots that are not
            directories, and a root that is not there."""
            probes = [
                (Path('/proc/self'), 'mem'),
                (root / 'absent', 'x.csv'),
                (root / 'b.csv', 'x.csv'),
                (root / 'seeds' / 'a.csv', 'x.csv'),
                (root, 'seeds'),
            ]
            for base, path in probes:
                assert outcome(lambda base=base, path=path: old.read_seed(base, path)) == outcome(
                    lambda base=base, path=path: new.read_seed(base, path)
                ), (
                    base,
                    path,
                )
            graph = Graph()
            graph.add_node(Node('s', 'seed', 's', relation='db.main.s', path='mem'))
            for base, _ in probes:
                left = outcome(lambda base=base: {k: vars(v) for k, v in old.seed_files(graph, base).items()})
                right = outcome(
                    lambda base=base: {k: vars(v) for k, v in new.seed_files(graph, base).items()}
                )
                assert left == right, base
            for module in (old, new):
                con = duckdb.connect()
                seeds = {'db.main.mem': module.SeedFile('db.main.mem', 'mem')}
                found = module.load_seeds(con, Path('/proc/self'), seeds)
                assert found == ({}, {'db.main.mem': '[Errno 5] Input/output error'}), found
                con.close()

        for test in (read, find, load, fixed):
            test()
            print(f'{test.__name__}: {ref} and the Rust core agree', flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--ref', default='v0.13.53')
    parser.add_argument('--examples', type=int, default=3000)
    args = parser.parse_args()
    check(load_old(args.ref), args.ref, args.examples)

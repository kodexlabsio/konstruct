"""Time the Rust core's half of ``konstruct.engine.snapshot`` against the Python it replaced.

The old module is read from git (``v0.13.53`` by default) into a temporary file. Each job is run on
both, the answers are checked equal, and the best of ``--repeats`` runs is printed:

* ``update``: a tree of ``--files`` files brought up to date with the next commit, which changes a
  few files, with git replaced by a stand-in that answers from tables, so the time is the reading
  of the listing and the deciding of what to write (the listing is what a commit of that size
  holds, with data files and links among them);
* ``fresh``: the same commit written to a new directory, which is mostly the disk;
* ``git update`` and ``git fresh``: the same with a real repository and real git processes, which
  is mostly git.

Usage:
    uv run .kodex/scripts/snapshot_benchmark.py [--ref v0.13.53] [--files 200000] [--repeats 3]
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import time
import types
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from konstruct.engine import snapshot as new

ROOT = Path(__file__).resolve().parents[2]
SCRATCH = '/var/tmp'


def load_old(ref: str) -> Any:
    source = subprocess.run(
        ['git', 'show', f'{ref}:konstruct/engine/snapshot.py'],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    if '_core.Snapshot' in source:
        sys.exit(f'{ref} already holds the Rust version; pass the ref before the port')
    with tempfile.TemporaryDirectory(dir=SCRATCH) as folder:
        path = Path(folder) / 'snapshot_old.py'
        path.write_text(source)
        spec = importlib.util.spec_from_file_location('snapshot_old', path)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        sys.modules['snapshot_old'] = module
        spec.loader.exec_module(module)
    return module


def listing_of(count: int, step: int) -> bytes:
    """``git ls-tree`` of a project of ``count`` files; ``step`` changes a few blobs."""
    records = []
    for n in range(count):
        folder = f'project/models/g{n % 400}'
        kind = n % 10
        if kind == 0:
            name, mode, size = f'{folder}/d{n}.csv', '100644', 400
        elif kind == 1 and n % 100 == 1:
            name, mode, size = f'{folder}/l{n}.sql', '120000', 20
        else:
            name, mode, size = f'{folder}/m{n}.sql', '100644', 300
        blob = f'{n:040x}' if n % 5000 != 7 else f'{n + step:040x}'
        records.append(f'{mode} blob {blob} {size:>7}\t{name}'.encode())
    return b'\0'.join(records) + b'\0'


def stand_in(mod: Any, listing: bytes) -> None:
    def run(command: Any, **_: Any) -> Any:
        return subprocess.CompletedProcess(command, 0, stdout=listing, stderr=b'')

    def filtered(top: Any, ref: str, names: list[str]) -> set[str]:
        return set()

    def stream(git: Any, blobs: list[bytes]) -> Iterator[tuple[bytes, bytes]]:
        for blob in blobs:
            yield blob, b'../g11/m11.sql'

    mod.subprocess = types.SimpleNamespace(run=run)
    mod.filtered = filtered
    mod._stream = stream


def best(run: Callable[[], Any], repeats: int) -> tuple[float, Any]:
    found = float('inf')
    answer = None
    for _ in range(repeats):
        start = time.perf_counter()
        answer = run()
        found = min(found, time.perf_counter() - start)
    return found, answer


def digest_of(tree: Path) -> str:
    seen = hashlib.sha256()
    for folder, names, files in sorted(os.walk(tree)):
        names.sort()
        for name in sorted(files):
            seen.update(os.path.relpath(Path(folder) / name, tree).encode())
            seen.update((Path(folder) / name).read_bytes())
    return seen.hexdigest()


def report(label: str, old: float, now: float) -> None:
    print(f'{label:<44} old {old * 1000:10.1f} ms  new {now * 1000:10.1f} ms  {old / now:6.2f}x')


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--ref', default='v0.13.53')
    parser.add_argument('--files', type=int, default=200_000)
    parser.add_argument('--repeats', type=int, default=3)
    parser.add_argument('--real', type=int, default=20_000, help='files in the real repository')
    args = parser.parse_args()
    old = load_old(args.ref)
    base = Path(tempfile.mkdtemp(prefix='snapshot-bench-', dir=SCRATCH))
    try:
        # The listing alternates between two commits that differ in a few files, so each run of
        # the update has the same few files to write.
        steps = [listing_of(args.files, 0), listing_of(args.files, 1)]
        times: dict[Any, float] = {}
        held_of: dict[Any, Any] = {}
        for mod in (old, new):
            stand_in(mod, steps[0])
            tree = base / f'tree-{mod.__name__}'
            tree.mkdir()
            present: dict[str, bytes] = {}
            mod.write_tree(base, 'HEAD', Path('project'), tree, present)
            turn = [0]

            def update(
                mod: Any = mod, tree: Path = tree, present: dict[str, bytes] = present, turn: list[int] = turn
            ) -> Any:
                turn[0] += 1
                stand_in(mod, steps[turn[0] % 2])
                return mod.write_tree(base, 'HEAD', Path('project'), tree, present)

            times[mod], answer = best(update, args.repeats)
            held_of[mod] = (sorted(answer), sorted(answer.unread), digest_of(tree))
        assert held_of[old] == held_of[new]
        report(f'update of a tree of {args.files} files', times[old], times[new])

        fresh = min(args.files, 20_000)
        listing = listing_of(fresh, 0)
        results: dict[Any, Any] = {}
        for mod in (old, new):
            stand_in(mod, listing)

            def write(mod: Any = mod) -> Any:
                tree = base / f'fresh-{mod.__name__}'
                shutil.rmtree(tree, ignore_errors=True)
                return mod.write_tree(base, 'HEAD', Path('project'), tree)

            times[mod], held = best(write, args.repeats)
            results[mod] = (sorted(held), digest_of(base / f'fresh-{mod.__name__}'))
        assert results[old] == results[new]
        report(f'new tree of {fresh} files', times[old], times[new])

        repository = base / 'repo'
        make_repository(repository, args.real)
        for mod in (old, new):
            tree = base / f'real-{mod.__name__}'
            shutil.rmtree(tree, ignore_errors=True)
            present = {}
            tree.mkdir()
            mod.write_tree(repository, 'HEAD~1', Path('project'), tree, present)
            turn = [0]

            def real_update(
                mod: Any = mod, tree: Path = tree, present: dict[str, bytes] = present, turn: list[int] = turn
            ) -> Any:
                turn[0] += 1
                return mod.write_tree(repository, f'HEAD~{turn[0] % 2}', Path('project'), tree, present)

            times[mod], held = best(real_update, args.repeats)
            results[mod] = (sorted(held), sorted(held.unread), digest_of(tree))
        assert results[old] == results[new]
        report(f'git update of a repository of {args.real} files', times[old], times[new])
        for mod in (old, new):

            def real(mod: Any = mod) -> Any:
                tree = base / f'realfresh-{mod.__name__}'
                shutil.rmtree(tree, ignore_errors=True)
                return mod.write_tree(repository, 'HEAD', Path('project'), tree)

            times[mod], held = best(real, args.repeats)
            results[mod] = (sorted(held), digest_of(base / f'realfresh-{mod.__name__}'))
        assert results[old] == results[new]
        report(f'git new tree of {args.real} files', times[old], times[new])

    finally:
        shutil.rmtree(base, ignore_errors=True)


def make_repository(root: Path, count: int) -> None:
    root.mkdir()

    def git(*arguments: str) -> None:
        subprocess.run(
            [
                'git',
                '-c',
                'user.name=t',
                '-c',
                'user.email=t@t',
                '-c',
                'commit.gpgsign=false',
                '-C',
                str(root),
                *arguments,
            ],
            check=True,
            capture_output=True,
        )

    git('init', '-q', '-b', 'main')
    for n in range(count):
        folder = root / 'project' / 'models' / f'g{n % 200}'
        folder.mkdir(parents=True, exist_ok=True)
        (folder / (f'd{n}.csv' if n % 10 == 0 else f'm{n}.sql')).write_text(f'select {n}\n')
    git('add', '-A')
    git('commit', '-q', '-m', 'one')
    for n in range(0, count, max(count // 20, 1)):
        folder = root / 'project' / 'models' / f'g{n % 200}'
        (folder / (f'd{n}.csv' if n % 10 == 0 else f'm{n}.sql')).write_text(f'select {n}, 2\n')
    git('add', '-A')
    git('commit', '-q', '-m', 'two')


if __name__ == '__main__':
    main()

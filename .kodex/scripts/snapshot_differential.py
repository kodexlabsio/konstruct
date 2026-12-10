"""Compare the Rust core's half of ``konstruct.engine.snapshot`` with the Python it replaced.

The old module is read from git (``v0.13.53`` by default, or any ref that still holds
``konstruct/engine/snapshot.py`` as Python) into a temporary file and loaded from there. Hypothesis
makes three kinds of input, and the same call is made on both modules, each in a scratch directory
under ``/var/tmp``; the results, the errors and their messages, the files written, the ``present``
record and the calls made to the callback and to git must match:

* ``listings``: a listing of ``git ls-tree`` made by hand, hostile (names that leave the tree,
  names that are not UTF-8, links that loop, lead out or step over a part that is not text, sizes
  that are not numbers, records that are not blobs), with git itself replaced by a stand-in that
  answers from tables, so the listing's own reading is what differs;
* ``repositories``: a real repository of generated files and links, written in two commits, with
  ``.gitattributes`` that give some data files a filter and Git LFS pointers among them;

Usage:
    uv run .kodex/scripts/snapshot_differential.py [--ref v0.13.53] [--examples 400]
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import types
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from konstruct.engine import snapshot as new

ROOT = Path(__file__).resolve().parents[2]
SCRATCH = '/var/tmp'
POINTER = b'version https://git-lfs.github.com/spec/v1\noid sha256:00\nsize 9\n'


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


def picture(tree: Path) -> dict[str, str]:
    """Every file, directory and link under ``tree``, with what a file holds."""
    seen: dict[str, str] = {}
    for folder, names, files in os.walk(tree):
        for name in names + files:
            path = Path(folder) / name
            where = os.path.relpath(path, tree)
            if path.is_symlink():
                seen[where] = f'link {path.readlink()}'
            elif path.is_dir():
                seen[where] = 'dir'
            else:
                seen[where] = 'file ' + path.read_bytes().hex()
    return seen


def outcome(call: Callable[[], Any], tree: Path) -> Any:
    try:
        held = call()
    except BaseException as error:
        return ('error', type(error).__name__, str(error).replace(str(tree), '<tree>'))
    return ('held', sorted(held), sorted(held.unread))


# -- listings ---------------------------------------------------------------------------------

SEGMENTS = [
    'a', 'b', 'c', 'models', 'x y', 'é', '日本', '\\', 'a\\b', '.', '..', '', '.hidden', '퟿', 'K.csv',
    'd.CSV', 'e.tsv', 'f.parquet', 'g.PARQUET', 'h.txt', 'k.sql', '\U0001f600', '..a', 'a..', 'seed.csv',
    'x.Csv', 'p1.csv', 'sub',
]  # fmt: skip
PARTS = st.one_of(
    st.sampled_from(SEGMENTS).map(str.encode),
    st.sampled_from([b'\xff', b'\xc3', b'\xed\xa0\x80', b'a\xffb']),
)
SCOPES = [('', '.'), ('a/', 'a'), ('models/', 'models'), ('é/', 'é'), ('x y/a/', 'x y/a'), ('퟿/', '퟿')]
BLOBS = st.sampled_from(['b1', 'b2', 'b3', 'b4', 'p1', 'p2', 'l0', 'l1', 'l2', 'l3', 'l4', 'l5'])
MODES = st.sampled_from(
    ['100644'] * 5 + ['100755', '120000', '120000', '120000', '100664', '160000', '040000']
)
SIZES = st.one_of(
    st.integers(0, 3000).map(str),
    st.integers(1000, 1030).map(str),
    st.sampled_from(['-3', '1_0', '+7', '1__0', 'x', '', '1.5', '0x10', '9' * 40, '٣']),
)
SPACES = st.sampled_from([' ', ' ', '  ', '\x0b', ' \x0c '])
JUNK = st.sampled_from(
    [b'', b'\t', b'100644 blob', b'100644 blob b1', b'\tname', b'a b c d e\tx', b'\xff\t\xff']
)
TARGET_PARTS = st.one_of(
    PARTS,
    st.sampled_from([b'..', b'.', b'', b'..', b'sub', b'models', b'a']),
)
TARGETS = st.lists(
    st.tuples(st.booleans(), st.lists(TARGET_PARTS, max_size=5)).map(
        lambda t: (b'/' if t[0] and t[1] and t[1][0] else b'') + b'/'.join(t[1])
    ),
    min_size=6,
    max_size=6,
)


@st.composite
def listing_of(draw: Any, scope: str) -> bytes:
    records = []
    for _ in range(draw(st.integers(0, 14))):
        if draw(st.integers(0, 12)) == 0:
            records.append(draw(JUNK))
            continue
        name = scope.encode() + b'/'.join(draw(st.lists(PARTS, min_size=1, max_size=3)))
        if draw(st.integers(0, 15)) == 0:
            name = b'/'.join(draw(st.lists(PARTS, min_size=1, max_size=3)))
        kind = 'commit' if draw(st.integers(0, 20)) == 0 else 'blob'
        space = draw(SPACES)
        info = space.join([draw(MODES), kind, draw(BLOBS), draw(SIZES).rjust(7)])
        records.append(info.encode() + b'\t' + name)
    return b'\0'.join(records) + b'\0'


ONLY = {
    'all': None,
    'sql': lambda name: name.endswith('.sql'),
    'a': lambda name: name.startswith('a'),
    'csv': lambda name: name.lower().endswith('.csv'),
    'none': lambda name: False,
    'truthy': lambda name: len(name) % 2,
}


def stand_in(mod: Any, listings: list[bytes], targets: list[bytes], log: list[Any]) -> Iterator[None]:
    """Replace git in ``mod`` with answers from tables, and log what it was asked."""
    state = {'round': 0}

    def run(command: Any, **_: Any) -> Any:
        stdout = listings[state['round']]
        log.append(('ls-tree', command[-2:] if command[-2] == '--' else None))
        return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr=b'')

    def filtered(top: Any, ref: str, names: list[str]) -> set[str]:
        log.append(('filtered', list(names)))
        return {n for n in names if sum(map(ord, n)) % 3 == 0}

    def stream(git: Any, blobs: list[bytes]) -> Iterator[tuple[bytes, bytes]]:
        log.append(('stream', sorted(set(blobs))))
        for blob in blobs:
            if blob.startswith(b'p'):
                yield blob, POINTER
            elif blob.startswith(b'l'):
                yield blob, targets[int(blob[1:])]
            else:
                yield blob, b'data ' + blob

    saved = (mod.subprocess, mod.filtered, mod._stream)
    mod.subprocess = types.SimpleNamespace(run=run)
    mod.filtered = filtered
    mod._stream = stream
    try:
        yield state  # type: ignore[misc]
    finally:
        mod.subprocess, mod.filtered, mod._stream = saved


def trial(
    mod: Any, listings: list[bytes], targets: list[bytes], where: tuple[str, str], only: str, fresh: bool
) -> Any:
    base = Path(tempfile.mkdtemp(prefix='snapshot-diff-', dir=SCRATCH))
    tree = base / 'tree'
    log: list[Any] = []
    calls: list[str] = []

    def chosen(name: str) -> Any:
        calls.append(name)
        return ONLY[only](name) if ONLY[only] else True

    try:
        results = []
        # A new directory, or one the caller made and keeps a record of across the rounds.
        present: dict[str, bytes] | None = None
        if not fresh:
            tree.mkdir()
            present = {}
        scope = Path(where[1])
        for step in range(1 if fresh else len(listings)):
            states = stand_in(mod, listings, targets, log)
            state = next(states)
            state['round'] = step
            try:
                shown = outcome(
                    lambda: mod.write_tree(
                        base,
                        'HEAD',
                        scope,
                        tree,
                        present,
                        only=chosen if ONLY[only] else None,
                    ),
                    tree,
                )
            finally:
                states.close()
            results.append(shown)
            if shown[0] == 'error':
                break
        return results, present, calls, log, picture(tree) if tree.exists() else None
    finally:
        shutil.rmtree(base, ignore_errors=True)


def listings_job(old: Any, examples: int) -> None:
    @settings(max_examples=examples, deadline=None, suppress_health_check=list(HealthCheck))
    @given(st.data())
    def check(data: Any) -> None:
        where = data.draw(st.sampled_from(SCOPES))
        listings = [data.draw(listing_of(where[0])) for _ in range(data.draw(st.integers(1, 2)))]
        targets = data.draw(TARGETS)
        only = data.draw(st.sampled_from(sorted(ONLY)))
        # The first round writes into a new tree, the second brings that tree up to date.
        fresh = data.draw(st.booleans())
        a = trial(old, listings, targets, where, only, fresh)
        b = trial(new, listings, targets, where, only, fresh)
        assert a == b, (
            f'\nlistings {listings!r}\ntargets {targets!r}\nwhere {where} only {only}\nold {a}\nnew {b}'
        )

    check()
    print('listings: the Rust core and the Python agree')


# -- repositories -----------------------------------------------------------------------------

NAMES = st.sampled_from(
    ['a.sql', 'b.csv', 'c.CSV', 'd.tsv', 'e.parquet', 'f.txt', 'é.csv', 'x y.sql', 'back\\slash.csv', 'g.Csv',
     'h.sql', '日本.tsv']
)  # fmt: skip
FOLDERS = st.sampled_from(['', '', 'sub/', 'sub/deep/', 'other/', 'é/'])
CONTENT = st.sampled_from([b'a,b\n1,2\n', POINTER, b'', b'select 1\n', POINTER + b'x' * 2000, b'x' * 3000])
LINK_TO = st.sampled_from(
    ['a.sql', 'sub/a.sql', '../a.sql', '../../x', '/etc/hostname', 'self', 'loop2', 'other', 'sub', '', 'b.csv',
     'sub/../a.sql', './h.sql']
)  # fmt: skip
ATTRIBUTES = st.sampled_from(
    ['', '*.csv filter=lfs diff=lfs\n', '*.tsv filter=x\n*.csv -filter\n', 'sub/** filter=y\n']
)


def git(root: Path, *arguments: str) -> None:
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


def write_files(root: Path, files: dict[str, bytes], links: dict[str, str]) -> bool:
    for name, content in files.items():
        path = root / name
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        except OSError:
            return False
    for name, target in links.items():
        path = root / name
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.symlink_to(target)
        except OSError:
            return False
    return True


def repository_run(mod: Any, repository: Path, base: Path, prefix: str, only: str) -> Any:
    """What ``mod`` does with the two commits of ``repository``: a tree kept up to date with the
    record of it, a new tree, and the refs git cannot list."""
    calls: list[str] = []

    def chosen(name: str) -> Any:
        calls.append(name)
        return ONLY[only](name) if ONLY[only] else True

    kept = chosen if ONLY[only] else None
    where = Path(prefix)
    tree = base / f'tree-{mod.__name__}'
    tree.mkdir()
    present: dict[str, bytes] = {}
    first = outcome(lambda: mod.write_tree(repository, 'HEAD~1', where, tree, present, only=kept), tree)
    shown = picture(tree)
    second = outcome(lambda: mod.write_tree(repository, 'HEAD', where, tree, present, only=kept), tree)
    fresh = base / f'fresh-{mod.__name__}'
    third = outcome(lambda: mod.write_tree(repository, 'HEAD', where, fresh, None, only=kept), fresh)
    bad = outcome(lambda: mod.write_tree(repository, '-x', where, tree), tree)
    gone = outcome(lambda: mod.write_tree(repository, 'nosuchref', where, tree), tree)
    return first, shown, second, picture(tree), present, calls, third, picture(fresh), bad, gone


def repositories_job(old: Any, examples: int) -> None:
    files = st.dictionaries(st.tuples(FOLDERS, NAMES).map(''.join), CONTENT, max_size=9)
    links = st.dictionaries(st.tuples(FOLDERS, NAMES).map(lambda t: t[0] + 'l_' + t[1]), LINK_TO, max_size=5)

    @settings(max_examples=examples, deadline=None, suppress_health_check=list(HealthCheck))
    @given(
        files,
        links,
        files,
        links,
        ATTRIBUTES,
        st.sampled_from(['.', 'sub', 'é']),
        st.sampled_from(sorted(ONLY)),
    )
    def check(f1: Any, l1: Any, f2: Any, l2: Any, attributes: str, prefix: str, only: str) -> None:
        base = Path(tempfile.mkdtemp(prefix='snapshot-repo-', dir=SCRATCH))
        try:
            repository = base / 'repo'
            repository.mkdir()
            git(repository, 'init', '-q', '-b', 'main')
            (repository / '.gitattributes').write_text(attributes)
            if not write_files(repository, f1, l1):
                return
            git(repository, 'add', '-A')
            git(repository, 'commit', '-q', '-m', 'one', '--allow-empty')
            for path in list(repository.iterdir()):
                if path.name != '.git':
                    shutil.rmtree(path) if path.is_dir() and not path.is_symlink() else path.unlink()
            (repository / '.gitattributes').write_text(attributes)
            if not write_files(repository, f2, l2):
                return
            git(repository, 'add', '-A')
            git(repository, 'commit', '-q', '-m', 'two', '--allow-empty')
            names = sorted({*f1, *f2, 'nothing.csv', 'sub/a.sql'})
            same_filtered = old.filtered(repository, 'HEAD', names) == new.filtered(repository, 'HEAD', names)
            assert same_filtered, 'filtered'
            assert old.filtered(repository, 'HEAD~5', names) == new.filtered(repository, 'HEAD~5', names)
            runs = [repository_run(mod, repository, base, prefix, only) for mod in (old, new)]
            assert runs[0] == runs[1], f'\nold {runs[0]}\nnew {runs[1]}'
        finally:
            shutil.rmtree(base, ignore_errors=True)

    check()
    print('repositories: the Rust core and the Python agree')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--ref', default='v0.13.53')
    parser.add_argument('--examples', type=int, default=400)
    arguments = parser.parse_args()
    previous = load_old(arguments.ref)
    listings_job(previous, arguments.examples)
    repositories_job(previous, max(arguments.examples // 8, 20))

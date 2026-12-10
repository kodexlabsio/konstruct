"""Compare the terminal layout's Rust core with the Python it replaced, on generated input.

The old module is read from git (``v0.13.53`` by default, or any ref that still holds
``konstruct/interfaces/layout.py`` as Python) into a temporary file and loaded from there.
Hypothesis generates hostile text (controls, escapes, wide and combining characters, lone
surrogates, bidirectional overrides), widths, roles and table shapes; the same call is made on both
and the results, errors and their messages included, must match.

Usage:
    uv run .kodex/scripts/layout_differential.py [--ref v0.13.53] [--examples 2000]
"""

# ruff: noqa: RUF001
from __future__ import annotations

import argparse
import importlib.util
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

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


CHARS = st.sampled_from(
    ['a', 'b', 'Z', '_', '0', '9', ' ', '  ', '\t', '\n', '\r\n', '\x1b', '\x00', '\x7f', '\x85', '\x1c', "'", '"', '`',
     '.', '(', ')', ',', '#', '*', '$', '-', '+', 'é', '日', '本', 'ｱ', '́', '​', '‍', '‮',
     ' ', ' ', '　', '﻿', '\U0001f600', '\U000f0000', '퟿', '\udc80', '\ud800', '١',
     'SELECT', 'FROM', 'count(', 'NULL', 'TRUE', 'AND', 'x.y', 'T.*', "'it''s'", 'a#b', '1e5', '.5', '3.14']
)  # fmt: skip
TEXT = st.lists(CHARS, max_size=10).map(''.join)
ROLES = st.sampled_from(
    ['', '', 'dim', 'title', 'ok', 'warn', 'error+strong', 'subject', 'bad', 'literal', 'keyword', 'nope']
)
GOOD_ROLES = st.sampled_from(['', 'dim', 'title', 'ok', 'warn', 'error+strong', 'subject', 'literal'])
WIDTH = st.one_of(st.none(), st.integers(-3, 70))
SMALL = st.integers(-2, 8)
PIECE = st.one_of(
    TEXT.map(lambda t: ('s', t)),
    st.tuples(st.just('r'), TEXT, ROLES),
)
PIECES = st.lists(PIECE, max_size=5)
CELL = st.one_of(
    st.none(),
    TEXT.map(lambda t: ('s', t)),
    st.tuples(st.just('r'), TEXT, GOOD_ROLES),
    st.tuples(st.just('t'), PIECES),
)


def make_text(module: Any, pieces: list[Any]) -> Any:
    parts: list[Any] = []
    for piece in pieces:
        parts.append(piece[1] if piece[0] == 's' else (piece[1], piece[2]))
    return module.Text(*parts)


def make_cell(module: Any, cell: Any) -> Any:
    if cell is None:
        return None
    kind = cell[0]
    if kind == 's':
        return cell[1]
    if kind == 'r':
        return (cell[1], cell[2])
    return make_text(module, cell[1])


def shape(value: Any) -> Any:
    """What a result is, comparable across the two implementations."""
    if hasattr(value, 'parts') and hasattr(value, 'whole'):
        return ('Text', [tuple(p) for p in value.parts], value.width, value.whole)
    if isinstance(value, list | tuple):
        return [shape(v) for v in value]
    return value


def outcome(work: Any) -> tuple[str, Any]:
    try:
        return 'ok', shape(work())
    except BaseException as error:
        return type(error).__name__, str(error)


def same(old_work: Any, new_work: Any, context: Any) -> None:
    left, right = outcome(old_work), outcome(new_work)
    if left[0] == 'ok' and right[0] == 'ok':
        assert left == right, (context, left, right)
    else:
        # A message may name the type differently; the kind of error and the text must agree.
        assert left == right, (context, left, right)


def check(old: Any, examples: int) -> None:
    config = settings(max_examples=examples, deadline=None, suppress_health_check=list(HealthCheck))

    def both(name: str, body: Any) -> None:
        body = config(body)
        body()
        print(f'{name}: the Rust core and {ARGS.ref} agree', flush=True)

    @given(TEXT, st.integers(-5, 30))
    def strings(value: str, width: int) -> None:
        for name in ('printable', 'width_of', 'char_width'):
            same(
                lambda name=name: getattr(old, name)(value),
                lambda name=name: getattr(new, name)(value),
                (name, value),
            )
        same(lambda: old.cut(value, width), lambda: new.cut(value, width), ('cut', value, width))
        same(lambda: old.pad(value, width), lambda: new.pad(value, width), ('pad', value, width))
        same(lambda: old.sql(value), lambda: new.sql(value), ('sql', value))
        same(lambda: old.plain_of(value), lambda: new.plain_of(value), ('plain_of', value))
        same(lambda: old.text(value), lambda: new.text(value), ('text', value))
        same(lambda: old.printable(len(value)), lambda: new.printable(len(value)), 'printable int')

    both('strings', strings)

    @given(st.lists(CHARS, min_size=1, max_size=1).map(''.join))
    def characters(value: str) -> None:
        same(lambda: old.char_width(value), lambda: new.char_width(value), value)

    both('characters', characters)

    @given(PIECES, SMALL, GOOD_ROLES, st.one_of(st.none(), PIECES), st.integers(-3, 40), TEXT)
    def texts(pieces: Any, extra: int, role: str, other: Any, width: int, ellipsis: str) -> None:
        a, b = make_text(old, pieces), make_text(new, pieces)
        assert shape(a) == shape(b), pieces
        assert (bool(a), len(a), repr(a), a.plain) == (bool(b), len(b), repr(b), b.plain), pieces
        assert shape(a.words()) == shape(b.words()), pieces
        same(
            lambda: a.truncate(width, ellipsis),
            lambda: b.truncate(width, ellipsis),
            (pieces, width, ellipsis),
        )
        if other is not None:
            oa, ob = make_text(old, other), make_text(new, other)
            same(lambda: a + oa, lambda: b + ob, 'add')
            same(lambda: a.append(oa), lambda: b.append(ob), 'append text')
        for part in ('x', ('y', 'dim'), '', ('', 'dim')):
            same(lambda part=part: a.append(part, role), lambda part=part: b.append(part, role), 'append')
        assert shape(a) == shape(b)
        a.append(a)
        b.append(b)
        assert shape(a) == shape(b)

    both('texts', texts)

    @given(st.booleans(), st.booleans(), WIDTH, PIECES, ROLES, TEXT)
    def styles(colour: bool, unicode: bool, width: int | None, pieces: Any, role: str, value: str) -> None:
        o, n = old.Style(colour, unicode, width), new.Style(colour, unicode, width)
        assert (o.colour, o.unicode, o.width) == (n.colour, n.unicode, n.width)
        assert repr(o) == repr(n)
        assert (n == new.Style(colour, unicode, width)) and (n != new.Style(not colour, unicode, width))
        a, b = make_text(old, pieces), make_text(new, pieces)
        same(lambda: o.line(a), lambda: n.line(b), ('line', pieces, colour))
        same(lambda: o.paint(value, role), lambda: n.paint(value, role), ('paint', value, role))
        same(lambda: o.render([a, a]), lambda: n.render([b, b]), ('render', pieces))
        same(lambda: o.fit(a), lambda: n.fit(b), ('fit', pieces, width))
        for glyph in ('branch', 'last', 'pipe', 'blank', 'ellipsis', 'arrow', 'bar', 'continue', 'nope'):
            same(lambda glyph=glyph: o.glyph(glyph), lambda glyph=glyph: n.glyph(glyph), glyph)

    both('styles', styles)

    style = st.tuples(st.booleans(), st.booleans(), WIDTH)

    def styles_of(spec: Any) -> tuple[Any, Any]:
        return old.Style(*spec), new.Style(*spec)

    @given(
        style,
        PIECES,
        st.one_of(st.none(), PIECES),
        st.integers(-2, 8),
        st.integers(-2, 8),
        TEXT,
        ROLES,
    )
    def wrapping(spec: Any, body: Any, first: Any, indent: int, hanging: int, value: str, role: str) -> None:
        o, n = styles_of(spec)
        f = lambda m: None if first is None else make_text(m, first)  # noqa: E731
        same(
            lambda: old.wrap(o, make_text(old, body), indent=indent, hanging=hanging, first=f(old)),
            lambda: new.wrap(n, make_text(new, body), indent=indent, hanging=hanging, first=f(new)),
            ('wrap', spec, body, first, indent, hanging),
        )
        same(
            lambda: old.paragraph(o, value, indent=indent, role=role),
            lambda: new.paragraph(n, value, indent=indent, role=role),
            ('paragraph', spec, value),
        )
        same(
            lambda: old.paragraph(o, make_text(old, body), indent=indent, hanging=hanging),
            lambda: new.paragraph(n, make_text(new, body), indent=indent, hanging=hanging),
            ('paragraph text', spec, body),
        )
        same(
            lambda: old.command(o, value, indent=indent),
            lambda: new.command(n, value, indent=indent),
            ('command', spec, value, indent),
        )
        same(
            lambda: old.formula(o, value, indent=indent),
            lambda: new.formula(n, value, indent=indent),
            ('formula', spec, value),
        )
        same(
            lambda: old.formula(o, value, indent=indent, lead=role),
            lambda: new.formula(n, value, indent=indent, lead=role),
            ('formula lead', spec, value, role),
        )

    both('wrapping', wrapping)

    @given(
        style,
        st.lists(st.lists(CELL, max_size=5), max_size=5),
        SMALL,
        SMALL,
        st.lists(st.integers(-1, 5), max_size=3),
        st.one_of(st.none(), st.integers(-1, 5)),
        st.one_of(st.none(), st.integers(-1, 60)),
        st.one_of(st.none(), st.lists(TEXT, max_size=5)),
        st.lists(st.integers(-1, 5), max_size=4),
    )
    def tables(
        spec: Any, rows: Any, indent: int, gap: int, right: Any, flex: Any, cap: Any, headers: Any, drop: Any
    ) -> None:
        o, n = styles_of(spec)
        same(
            lambda: old.table(o, [[make_cell(old, c) for c in r] for r in rows], indent=indent, gap=gap, right=right, flex=flex, cap=cap, headers=headers, drop=drop),
            lambda: new.table(n, [[make_cell(new, c) for c in r] for r in rows], indent=indent, gap=gap, right=right, flex=flex, cap=cap, headers=headers, drop=drop),
            ('table', spec, rows, indent, gap, right, flex, cap, headers, drop),
        )  # fmt: skip

    both('tables', tables)

    @given(style, st.lists(st.tuples(TEXT, CELL), max_size=5), SMALL, st.one_of(st.none(), st.integers(0, 8)))
    def pairing(spec: Any, rows: Any, indent: int, width: Any) -> None:
        o, n = styles_of(spec)
        same(
            lambda: old.pairs(o, [(k, make_cell(old, c)) for k, c in rows], indent=indent, width=width),
            lambda: new.pairs(n, [(k, make_cell(new, c)) for k, c in rows], indent=indent, width=width),
            ('pairs', spec, rows, indent, width),
        )

    both('pairs', pairing)

    branches = st.recursive(
        st.tuples(CELL, st.lists(CELL, max_size=2), st.just([])),
        lambda inner: st.tuples(CELL, st.lists(CELL, max_size=2), st.lists(inner, max_size=3)),
        max_leaves=8,
    )

    def make_branch(module: Any, spec: Any) -> Any:
        label, facts, children = spec
        return module.Branch(
            make_cell(module, label),
            [make_cell(module, f) for f in facts],
            [make_branch(module, c) for c in children],
        )

    @given(
        style,
        branches,
        SMALL,
        st.one_of(st.none(), st.integers(-1, 3)),
        st.lists(st.integers(-1, 3), max_size=3),
    )
    def trees(spec: Any, root: Any, indent: int, flex: Any, drop: Any) -> None:
        o, n = styles_of(spec)
        same(
            lambda: old.tree(o, make_branch(old, root), indent=indent, flex=flex, drop=drop),
            lambda: new.tree(n, make_branch(new, root), indent=indent, flex=flex, drop=drop),
            ('tree', spec, root, indent, flex, drop),
        )

    both('trees', trees)

    @given(
        style,
        st.one_of(st.floats(allow_nan=True, allow_infinity=True), st.integers(-3, 3)),
        st.integers(-3, 30),
        TEXT,
        st.one_of(st.none(), TEXT),
        st.integers(0, 12),
    )
    def blocks(spec: Any, share: Any, width: int, title: str, subject: Any, count: int) -> None:
        o, n = styles_of(spec)
        same(lambda: old.bar(o, share, width), lambda: new.bar(n, share, width), ('bar', spec, share, width))
        same(
            lambda: old.header(title, subject or 'x', 'a', None, '', 'b'),
            lambda: new.header(title, subject or 'x', 'a', None, '', 'b'),
            'header',
        )
        same(
            lambda: old.header(title, old.Text(('t', 'dim'))),
            lambda: new.header(title, new.Text(('t', 'dim'))),
            'header text',
        )
        same(lambda: old.header(title, 'x'), lambda: new.header(title, 'x'), 'header bare')
        same(lambda: old.section(title, count), lambda: new.section(title, count), 'section')
        same(lambda: old.section(title), lambda: new.section(title), 'section bare')
        same(lambda: old.blank(), lambda: new.blank(), 'blank')

    both('blocks', blocks)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--ref', default='v0.13.53')
    parser.add_argument('--examples', type=int, default=2000)
    ARGS = parser.parse_args()
    check(load_old(ARGS.ref), ARGS.examples)

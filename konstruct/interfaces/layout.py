"""The terminal's visual language: styled text, tables, trees, key and value blocks and SQL.

Everything here builds lines of :class:`Text`, runs of characters with a role each, and a
:class:`Style` turns them into a string. The same lines render three ways:

* **plain**, for pipes, files and ``str(result)``: no escape codes, ASCII connectors, and no
  truncation or wrapping, so output is stable for ``grep`` and diffs;
* **unicode without colour**, on a terminal with ``NO_COLOR`` or ``--no-color``;
* **colour**, on a terminal: a small semantic palette of the sixteen ANSI colours, which every
  terminal theme maps to shades that read on its own background, light or dark.

On a terminal, tables and trees fit the window: the column marked flexible is cut with an
ellipsis, and paragraphs and formulas wrap with a hanging indent. Widths are display widths, so
East Asian wide characters count as two columns.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from konstruct import _core

PALETTE = _core.LAYOUT_PALETTE
"""The escape codes of each role: roles, not colours, so that renderers say what a piece of text
is and the palette says how it looks. Only the base ANSI colours are used, so the terminal's theme
picks shades that suit its background; bold and faint carry hierarchy without colour."""

Part = tuple[str, str]
"""A run of text and its role."""
Cell = str | Part | _core.Text | None
"""A table cell: a string, a ``(text, role)`` pair, a :class:`Text`, or None for an empty cell."""

Text = _core.Text
Style = _core.Style

printable = _core.layout_printable
char_width = _core.layout_char_width
width_of = _core.layout_width_of
cut = _core.layout_cut
pad = _core.layout_pad
text = _core.layout_text
plain_of = _core.layout_plain_of
header = _core.layout_header
section = _core.layout_section
paragraph = _core.layout_paragraph
wrap = _core.layout_wrap
table = _core.layout_table
pairs = _core.layout_pairs
bar = _core.layout_bar
command = _core.layout_command
sql = _core.layout_sql
formula = _core.layout_formula


def blank() -> Text:
    return Text()


@dataclass
class Branch:
    """One node of a tree: its label, the facts shown beside it, and its children."""

    label: Cell
    facts: list[Cell] = field(default_factory=list)
    children: list[Branch] = field(default_factory=list)


tree = _core.layout_tree

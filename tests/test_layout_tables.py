"""The Unicode tables of the terminal layout (``src/layout/tables.rs``), generated from
``unicodedata`` by ``.kodex/scripts/generate_layout_tables.py``, agree with it on every code point."""

from __future__ import annotations

import unicodedata

import pytest

from konstruct import _core


@pytest.mark.skipif(
    unicodedata.unidata_version != _core.LAYOUT_UNICODE_VERSION,
    reason='the tables are from another version of Unicode than this Python holds',
)
def test_every_code_point_is_measured_and_shown_as_unicodedata_says() -> None:
    wrong = []
    for point in range(0x110000):
        char = chr(point)
        if unicodedata.east_asian_width(char) in ('W', 'F'):
            expected = 2
        elif unicodedata.combining(char) or unicodedata.category(char) in ('Cc', 'Cf', 'Mn', 'Me'):
            expected = 0
        else:
            expected = 1
        shown = ' ' if unicodedata.category(char) in ('Cc', 'Cf', 'Zl', 'Zp') else char
        if _core.layout_char_width(char) != expected or _core.layout_printable(char) != shown:
            wrong.append(hex(point))
    assert wrong == []

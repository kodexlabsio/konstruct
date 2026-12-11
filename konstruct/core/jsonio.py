"""JSON in and out, through the native core: the build cache, the viewer's data and the commands'
output are written on every build, and untrusted JSON (manifests, receipts, plugin data) is read
on every command. The core reads with the same scanner as graph.json (`src/json/`) and writes with
the same encoder (`src/write/encode.rs`), with the text and the values orjson gave them, which the
golden files and the compatibility corpus hold. The build's files are written whole, by the core,
through a renamed temporary file."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from konstruct._core import json_dumps, json_loads, json_read_lines, real_directory, write_text


def dumps(
    value: Any,
    *,
    indent: bool = False,
    sort_keys: bool = False,
    default: Callable[[Any], Any] | None = None,
) -> str:
    """``value`` as JSON text: compact unless ``indent`` (two spaces), non-ASCII text kept as is,
    dict keys that are not strings written as text, each dict's keys in order with ``sort_keys``,
    and ``default`` asked for a value JSON has no form for. Dates, times, UUIDs, enums and
    dataclasses are written as orjson wrote them.

    Raises:
        TypeError: A value JSON has no form for and ``default`` gives none, an integer outside 64
            bits, a string with a lone surrogate, or values nested more than 254 deep.
    """
    text: str = json_dumps(value, indent=indent, sort_keys=sort_keys, default=default)
    return text


def loads(text: str | bytes | bytearray | memoryview) -> Any:
    """Parse JSON text, as a str or as UTF-8 bytes. Integers outside 64 bits are read as floats, and containers may nest at most
    1,024 deep.

    Raises:
        json.JSONDecodeError: The text is not JSON (invalid UTF-8 or a lone surrogate included);
            the message says where and why.
    """
    return json_loads(text)


def read_jsonl(path: Path) -> list[Any]:
    """The values of a JSON Lines file, one per line that is not blank."""
    values: list[Any] = json_read_lines(path)
    return values


__all__ = ['dumps', 'loads', 'read_jsonl', 'real_directory', 'write_text']

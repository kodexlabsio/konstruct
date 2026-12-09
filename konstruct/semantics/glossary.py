"""A business glossary, read as definitions.

A glossary is a file of business terms in JSON Lines, YAML or CSV: each entry has a ``name``, a
``description``, ``definition`` or ``formula``, and optionally ``synonyms``, an ``acronym`` and
``uses``, the names of the terms it is built from. The core reads the files and works out the
graph of ``uses`` (see ``src/glossary/``); this module only reads the bytes and hands them over.
"""

from __future__ import annotations

from pathlib import Path

from konstruct import _core
from konstruct.semantics.definitions import Term

FILE_NAMES = tuple(f'{prefix}glossary.{ext}' for prefix in ('', '*.') for ext in _core.GLOSSARY_EXTENSIONS)
"""The names a glossary is found by when ``[glossary] paths`` does not name it, from the formats
the core reads."""
MAX_BYTES: int = _core.GLOSSARY_MAX_BYTES
"""The largest glossary file read."""

GlossaryTerm = _core.GlossaryTerm
GlossaryRead = _core.GlossaryRead


def _text(value: str) -> str:
    """``value`` without a lone surrogate (a file name decoded with ``surrogateescape``), which
    the core cannot take."""
    return value.encode('utf-8', 'replace').decode('utf-8')


def read(paths: list[tuple[Path, str]], existing: list[Term], problems: list[str]) -> _core.GlossaryRead:
    """The terms of the glossary files ``paths`` (each with its path as shown), left out where
    ``existing`` (the terms of definitions.yml) already has the name, and the problems found.
    Its ``counts`` are, for each file, the entries it held and the terms kept. A file that cannot
    be read is a problem added to ``problems``, and holds no entries."""
    files: list[tuple[str, bytes]] = []
    for path, relative in paths:
        try:
            with path.open('rb') as handle:
                data = handle.read(MAX_BYTES + 1)
        except OSError as error:
            problems.append(f'{relative}: cannot read it: {error.strerror or error}')
            data = b''
        files.append((_text(relative), data))
    return _core.glossary_read(
        files, [(_text(t.name), [_text(n) for n in t.synonyms], _text(t.where)) for t in existing]
    )

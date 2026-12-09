"""The reader of the part of HCL (Terraform's configuration language) that resource arguments use,
which is the core's (``src/hcl/``). Blocks, attributes, strings, numbers, booleans, lists, objects
and heredocs are read as values. Anything that Terraform would evaluate (a reference such as
``fivetran_connector.pg.id``, a function call, a conditional, a ``for`` expression) is kept as a
:class:`Ref` holding its text, so nothing is evaluated and an unusual expression never stops the
file from being read."""

from __future__ import annotations

import sys

from konstruct import _core

Block = _core.Block
"""A block such as ``resource "fivetran_connector" "pg" { ... }``."""
Ref = _core.Ref
"""An expression Terraform evaluates, kept as its text."""


class HclError(ValueError):
    """The text is not HCL that this reader understands."""

    def __init__(self, message: str, line: int) -> None:
        super().__init__(f'line {line}: {message}')
        self.line = line


def parse(text: str) -> list[Block]:
    """The top-level blocks of an HCL file.

    Raises:
        HclError: The text is not HCL this reader understands.
        RecursionError: Blocks or expressions nest more than 1000 levels deep.
        MemoryError: The text is larger than 16 MiB.
        ValueError: An integer has more digits than ``sys.get_int_max_str_digits()`` allows.
    """
    try:
        return _core.hcl_parse(text, sys.get_int_max_str_digits())
    except _core.HclFailure as failure:
        raise HclError(*failure.args) from None

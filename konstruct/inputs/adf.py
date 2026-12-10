"""Azure Data Factory, Synapse pipelines and Microsoft Fabric Data Factory, read as the files git keeps.

The reader is part of the native core (``konstruct._core``, the Rust crate in ``src/adf/``); this
module is where the rest of Konstruct imports it from. It reads the JSON of ``pipeline/``,
``dataset/``, ``linkedService/``, ``dataflow/`` and ``trigger/``, ARM templates and Fabric items
without running anything, and gives a plan: pipelines of tasks, the tables they write, and the
lineage and formula of each column (see :mod:`konstruct.engine.pipelines`).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from konstruct._core import adf_is_factory_file, adf_read
from konstruct.core import jsonio

SYSTEMS = {'adf': 'Azure Data Factory', 'synapse': 'Synapse pipelines', 'fabric': 'Fabric Data Factory'}
"""The ``origin`` of what is read, and how people name it."""


def read(files: Sequence[tuple[str, str]]) -> dict[str, Any]:
    """The plan of factory files given as ``(path, text)``."""
    plan: dict[str, Any] = jsonio.loads(adf_read(list(files)))
    return plan


__all__ = ['SYSTEMS', 'adf_is_factory_file', 'read']

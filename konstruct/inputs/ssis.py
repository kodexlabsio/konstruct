"""SQL Server Integration Services packages (``.dtsx``), read as XML and never run.

The reader is part of the native core (``konstruct._core``, the Rust crate in ``src/ssis/``); this
module is where the rest of Konstruct imports it from. Data Flow tasks are followed by lineage id,
and give the tables their destinations write the lineage and formula of each column (see
:mod:`konstruct.engine.pipelines`). A DTD is refused.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from konstruct._core import ssis_is_ssis_file, ssis_read
from konstruct.core import jsonio


def read(files: Sequence[tuple[str, str]]) -> dict[str, Any]:
    """The plan of SSIS files given as ``(path, text)``."""
    plan: dict[str, Any] = jsonio.loads(ssis_read(list(files)))
    return plan


__all__ = ['read', 'ssis_is_ssis_file']

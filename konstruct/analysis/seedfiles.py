"""A project's dbt seed files, checked and read without following anything out of the project.

``konstruct verify --conflicts`` and ``--why`` read a dbt seed from its CSV file when the
warehouse does not hold it. The seed's path comes from the project (``seed-paths`` in
``dbt_project.yml``, a manifest, or a committed ``graph.json``), so it is untrusted, and so are the
seed's options. This module is the one place such a file is opened:

* the path must be relative, inside the project, with no ``..``, no component named ``.git`` and
  none that Windows reads as a device (``CON``, ``NUL``, ``COM1`` and so on, with any extension);
* each directory on the way is opened without following a symbolic link, from the one before it,
  and so is the file, which must be a regular file with no other hard link, of at most
  :data:`MAX_BYTES`, checked before it is opened (a FIFO is never opened) and again once open, so
  neither a link nor a file swapped in during the walk reads anything else. The hard-link check
  guards against what a repository contains, not against another process racing the walk;
* DuckDB never sees the project's path: the bytes are written to a private temporary directory
  and read there by a connection that may reach that directory alone, with access to other files,
  URLs and extensions off and its configuration locked. The rows are then copied into the
  caller's connection, which reads no file at all.

A seed's ``delimiter`` and ``column_types`` (from its dbt config) are honoured when they are
plain values; a seed that cannot be read is left out, with the reason.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from konstruct import _core
from konstruct.core.graph import Graph

__all__ = ['MAX_BYTES', 'MAX_TOTAL_BYTES', 'SeedFile', 'load_seeds', 'read_seed', 'seed_files']

MAX_BYTES = 256 * 1024 * 1024
"""The largest seed file read."""
MAX_TOTAL_BYTES = 512 * 1024 * 1024
"""The most bytes of seed files one :func:`load_seeds` copies, all seeds together."""


@dataclass(frozen=True)
class SeedFile:
    """One dbt seed and its file."""

    relation: str
    """The relation the seed builds (``db.main.raw_orders``)."""
    path: str
    """Its file, relative to the project, with ``/`` between components."""
    delimiter: str = ','
    """The character between values."""
    column_types: Mapping[str, str] = field(default_factory=dict)
    """Columns whose type is set rather than inferred."""


def seed_files(graph: Graph, root: Path) -> dict[str, SeedFile]:
    """Each dbt seed of the graph whose CSV file is a regular file inside ``root``, by relation;
    a seed whose path is absolute, leaves the project, runs through ``.git`` or a symbolic link,
    or is not a regular file is left out."""
    return {found[0]: SeedFile(*found) for found in _core.seedfiles_find(graph, root)}


def read_seed(root: Path, relative: str) -> bytes:
    """The bytes of the file ``relative`` (``seeds/orders.csv``) inside ``root``, opened component
    by component without following a symbolic link.

    Raises:
        OSError: The path is not a regular file inside ``root`` reached without a link, or it is
            larger than :data:`MAX_BYTES`.
    """
    return _core.seedfiles_read(root, relative, MAX_BYTES)


def load_seeds(
    con: Any,
    root: Path,
    seeds: Mapping[str, SeedFile],
    *,
    schema: str = 'kp_seed',
    memory_limit: str | None = None,
    directory: Path | None = None,
) -> tuple[dict[str, str], dict[str, str]]:
    """Read ``seeds`` into tables of ``schema`` in the DuckDB connection ``con``, which must not
    be locked yet. Returns the table each seed was read into, by relation, and the reason each
    seed that could not be read was left out.

    ``directory`` is an empty private directory to work in, removed afterwards (a directory with
    anything in it is refused, and so an empty name is none); by default a new temporary one.
    ``con`` attaches its ``seeds.duckdb`` (:func:`seed_database`), so a connection whose external
    access is already off must allow that path.

    The connection never opens a file of the project: see the module docstring."""
    return _core.seedfiles_load(con, root, seeds, schema, memory_limit, directory, MAX_BYTES, MAX_TOTAL_BYTES)


def seed_database(directory: Path) -> Path:
    """The database :func:`load_seeds` writes the seeds to in ``directory``, and attaches."""
    return directory.resolve() / _core.SEEDFILES_DATABASE

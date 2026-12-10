"""Databricks asset bundles: the jobs and pipelines a bundle declares, and the notebooks and files
each task and pipeline runs, so a job's tasks are connected to the tables those files write.

The YAML is read, and the files a task names are matched, by the Rust core (``src/spark/bundle.rs``).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from konstruct import _core

FILE_NAMES = ('databricks.yml', 'databricks.yaml')
"""A bundle's root file; its resources may also be in files it includes."""


@dataclass
class BundleTask:
    key: str
    kind: str
    """``notebook``, ``python``, ``pipeline``, ``sql``, ``dbt`` or ``other``."""
    path: str | None = None
    """The file the task runs, relative to the file that declares it."""
    pipeline: str | None = None
    depends_on: list[str] = field(default_factory=list)


@dataclass
class BundleJob:
    name: str
    tasks: list[BundleTask] = field(default_factory=list)


@dataclass
class BundlePipeline:
    name: str
    paths: list[str] = field(default_factory=list)
    """The notebooks, files and globs its libraries list, relative to the declaring file."""


@dataclass
class Bundle:
    path: str
    jobs: list[BundleJob] = field(default_factory=list)
    pipelines: list[BundlePipeline] = field(default_factory=list)


def looks_like_bundle(text: str, name: str) -> bool:
    """Whether a YAML file declares bundle resources."""
    return _core.bundle_looks_like(text, name)


def parse(path: Path, rel: str) -> Bundle:
    """The jobs and pipelines of a bundle file. Raises ``ValueError`` for text that is not YAML
    and ``OSError`` for a file that cannot be read."""
    jobs, pipelines = _core.bundle_read(path.read_bytes())
    return Bundle(
        path=rel,
        jobs=[BundleJob(name, [BundleTask(*task) for task in tasks]) for name, tasks in jobs],
        pipelines=[BundlePipeline(name, paths) for name, paths in pipelines],
    )


def matches(reference: str, declared_in: str, candidates: list[str]) -> list[str]:
    """The files among ``candidates`` (paths from the repository root) that a task or library
    names, given the file that declares it. Nothing is opened; a path that leaves the repository
    names nothing."""
    return _core.bundle_match(reference, declared_in, candidates)


def index(candidates: list[str]) -> _core.BundleFiles:
    """The files among ``candidates`` indexed once, so that each task finds its files by a lookup:
    ``.matches(reference, declared_in)`` is :func:`matches` for these candidates."""
    return _core.BundleFiles(candidates)

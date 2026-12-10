"""Spark jobs, read for the SQL they run, without importing them.

The reading is done by the Rust core (``src/spark/``): a PySpark file's ``spark.sql`` calls and its
DataFrame code (reads, ``select``, ``filter``, ``withColumn``, joins, aggregations, windows, writes),
Databricks notebooks (source files and ``.ipynb``) and Delta Live Tables pipelines (Python and
SQL). Each DataFrame is followed as the query that makes it, and each write becomes one SQL
statement, so the build gives the tables it writes column lineage in the Spark dialect. What cannot
be followed (a name built at run time, a UDF's body) is reported and skipped.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from konstruct import _core


@dataclass
class SparkStatement:
    line: int
    """The line of the statement, or of the write that makes it."""
    sql: str
    """The SQL text."""
    table_only: bool = False
    """Whether only the tables the statement reads and writes are known, not how the columns of one
    map to the columns of the other (a write by position, a Delta merge)."""


@dataclass
class Expectation:
    """A data-quality rule a pipeline puts on a table."""

    line: int
    target: str
    name: str
    constraint: str
    action: str
    """``warn``, ``drop`` or ``fail``."""


@dataclass
class ChangeFeed:
    """How a change feed (``APPLY CHANGES INTO``, ``apply_changes``) keys and orders its rows."""

    line: int
    target: str
    source: str
    keys: list[str]
    sequence: str | None
    scd_type: int
    """``1`` keeps the latest row of each key, ``2`` keeps its history."""


@dataclass
class SparkFile:
    path: str
    statements: list[SparkStatement] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    """``path:line: message`` for what could not be read."""
    expectations: list[Expectation] = field(default_factory=list)
    feeds: list[ChangeFeed] = field(default_factory=list)


def _shown(path: str) -> str:
    """``path`` as text the core can take: a name that is not UTF-8 has its bad bytes replaced."""
    return path.encode('utf-8', 'replace').decode('utf-8')


def looks_like_spark_file(text: str, path: str = 'job.py') -> bool:
    """Whether a file is worth reading as a Spark job: a Python file that uses PySpark, a notebook
    exported as source, a ``.ipynb``, or the SQL of a Delta Live Tables pipeline."""
    return _core.spark_looks_like(_shown(path), text)


def parse(text: str, path: str) -> SparkFile:
    """The SQL a Spark job runs."""
    statements, problems, expectations, feeds = _core.spark_read(_shown(path), text)
    return SparkFile(
        path=path,
        statements=[SparkStatement(line, sql, table_only) for line, sql, table_only in statements],
        problems=problems,
        expectations=[Expectation(*e) for e in expectations],
        feeds=[ChangeFeed(*f) for f in feeds],
    )


def without_session_catalog(sql: str, dialect: str) -> str:
    """``sql`` with ``spark_catalog.``, the session's default catalogue, left out of table names,
    so ``spark_catalog.raw.orders`` and ``raw.orders`` are the same table."""
    if 'spark_catalog' not in sql.lower():
        return sql
    # Imported here: finding the files that are jobs needs none of it.
    import sqlglot
    from sqlglot import exp

    from konstruct.core.sql import PARSE_ERRORS

    try:
        trees = sqlglot.parse(sql, read=dialect)
    except PARSE_ERRORS:
        return sql
    for tree in trees:
        for table in tree.find_all(exp.Table) if tree is not None else []:
            if table.catalog.lower() == 'spark_catalog':
                table.set('catalog', None)
    return ';\n'.join(t.sql(dialect=dialect) for t in trees if t is not None)

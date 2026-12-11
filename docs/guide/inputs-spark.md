# Spark and Databricks

Konstruct reads Spark jobs as Python syntax trees and never imports or runs them. It follows each
SQL string and each DataFrame as the query it builds, so every table a job writes gets column
lineage, joined to the dbt models and warehouse tables of the same name.

It reads:

- PySpark files;
- Databricks notebooks, as source files and as `.ipynb`, with their `%sql` cells;
- Delta Live Tables pipelines, in Python and SQL;
- Databricks asset bundles.

| Setting | What it sets |
|---------|--------------|
| `[spark] paths` | The jobs, notebooks and pipelines to read. Default: every file that uses Spark |
| `[spark] dialect` | The SQL dialect of their `spark.sql` strings: `spark` (the default) or `databricks` |

## SQL strings

- Each SQL string passed to `.sql(...)` on a Spark session is analysed in the dialect
  `[spark] dialect` names.
- A Spark session is an object whose name ends in `spark` or `session`. In a file that uses Snowpark,
  only `spark` is.
- `CREATE TABLE ... AS`, `INSERT INTO` and `INSERT OVERWRITE` give the tables they write column
  lineage.
- `spark_catalog.` is the session's own catalogue and is left out of names.

## DataFrame code

DataFrame code is followed as the query it builds.

- **Reads**: `spark.table`, `spark.read.table`, `format(...).load(path)` and the format methods. A
  path is a relation named by the path.
- **Transformations**: `select`, `selectExpr`, `filter`, `withColumn`, `withColumnRenamed`, `drop`,
  `alias`, joins, `union`, `groupBy().agg()`, windows, `when` and `otherwise`, `cast`, and the
  functions of `pyspark.sql.functions`.
- **Your functions** are followed through calls, `transform` and loops over literals.
- **Column names** are matched without regard to case, as Spark does. A column that is not aliased
  is named as Spark names it (`sum(v)`, `count(1)`, `upper(name)`).

## Writes

- Each write is one statement, so the written table gets column lineage: `saveAsTable`, `save`,
  `writeTo`, `toTable` and `foreachBatch`, with the `mode` given as an argument or by `.mode()`.
- `insertInto` and a Delta `merge(...).execute()` match columns by position or by condition. Only the
  tables they read and write are recorded, and the written table says so with
  `partial_lineage: by_position`.
- A write of a DataFrame, table or path that cannot be followed is a warning.

## Temporary views

- A temporary view (`createOrReplaceTempView`, `CREATE TEMPORARY VIEW`, also made through
  `spark.sql`) belongs to the file that makes it.
- It is shared by that file's Python and its `%sql` cells, in the order they run.
- It is read where it is used, once, as a common table expression put in front of the statement that
  reads it, so it is no relation of its own.
- A view's column list names its columns.
- A view made differently in the arms of an `if` is reported where it is read.

## How the Python is followed

### Strings

A string is read when it is one of these:

- a literal;
- an f-string whose placeholders are known strings or numbers;
- a concatenation;
- a name bound once.

SQL built at run time, a Python UDF's body, and a string formatted with keyword arguments are
warnings.

### Names and control flow

- A name bound differently in the arms of an `if`, a `match` or a `try` is not followed after them.
- A test the file settles (`if mode == 'full'` over a literal) picks its arm.
- `break` and `continue` end a turn of a loop.
- A function sees the scope it was defined in, as it does when it runs, and not its caller's.
- A default argument is what it was where the function was defined.
- These are not followed: a name declared `global` or `nonlocal`, and a list or dict the file changes
  in place (`d[k] = v`, `l.append(x)`, or passed to a function that does).

### DataFrames whose columns are unknown

These are reported where their column order matters (`union`, `insertInto` and the tables written
from them):

- a `withColumn` or rename on a DataFrame whose columns are not known;
- a join of such a DataFrame and a temporary view made of one;
- a table written from one.

## Delta Live Tables pipelines

- `@dlt.table`, `@dlt.view` and `@dp.materialized_view` functions define tables from what they
  return.
- `dlt.read` reads a dataset.
- `@dlt.expect*` rules are recorded on the table.
- Pipeline SQL (`CREATE OR REFRESH STREAMING TABLE`, `STREAM(...)`, `LIVE.`, `APPLY CHANGES INTO`) is
  read as plain SQL. `LIVE.` is a pipeline's prefix only in a pipeline.
- `APPLY CHANGES INTO` and `apply_changes` keep the columns `COLUMNS` and `except_column_list`
  choose. A history table (`STORED AS SCD TYPE 2`) gets `__START_AT` and `__END_AT`. The keys and
  sequence column are recorded on the table as `change_feed`.
- A view a pipeline defines belongs to the pipeline and is found by its name from any file. Two files
  that define a view of one name are a warning.

## Databricks asset bundles

- A bundle's jobs and pipelines become `dag` and `task` nodes, tied to the tables the notebooks and
  files they run write.
- An id another job, pipeline or orchestrator already has gives way with a `:databricks` suffix.
- A bundle's Lakeflow Connect pipelines are read as loader configuration (see
  [Loader files and lineage](inputs-loaders.md#databricks-lakeflow-connect)).

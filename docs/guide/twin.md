# A Synthetic Twin

`konstruct twin` makes a synthetic copy of the raw data a project reads, with no real row in it. It plans the schema from the graph, draws the tables with a seed, solves the parameters so that the numbers the project's own SQL makes of the twin come out at the values you give, and writes a new DuckDB file or a directory of Parquet files. It never writes to a warehouse and never runs SQL against one except to read aggregates when you ask (`--like-warehouse`).

```console
$ konstruct twin --target orders.amount=125000 --target customers=1800 --run
```

It reads dbt projects, and it does not need dbt: any project whose graph shows the tables its SQL, DAGs or jobs read has a twin.

## What Is Drawn

A twin holds every source table the graph shows: dbt seeds and sources, and the tables a SQL file, an Airflow DAG or a job reads without building them. Each column is drawn from what the project says about it:

- **Keys** are sequential and unique. A column is a key when a `unique` test, a name such as `id` or `orders_id`, a declared foreign key or an equality join says so.
- **Foreign keys** always resolve, and when the child table has at least as many rows as its parent every parent has at least one child, so a left join leaves no parent without rows. With fewer rows than parents that cannot be, and the check reports it. The number of children per parent is skewed, as real data is.
- **Categories** follow an `accepted_values` test or the literals the SQL compares the column with. A profile of the warehouse recorded by a build also gives values and shares, but never a value held by fewer than 10 rows.
- **Numbers** have a range and a distribution, whole or decimal as the column's type or the SQL says.
- **Dates and timestamps** fall in `--days` days from `--start`, with a weekly pattern, and a column that is read as earlier than another (`created_at`, `shipped_at`) is never later.
- **Sensitive columns** are drawn as placeholders (`person-17`), not from any value, and never read from a warehouse, even for their categories.

Laws hold by construction: keys are unique, foreign keys resolve, accepted values and ranges are respected, and an order of two dates is kept. They are then checked, on the twin and, with `--run`, on the models built over it. A table with fewer rows than the parent it refers to cannot give every parent a child, and the check says so (a target such as `raw_customers=3000` beside `raw_orders=500` is that conflict).

The same `--seed` gives the same twin, whatever the number of cores.

## Rows

`--rows` is the number of rows of each table that refers to no other (default 1000). A table that refers to others has twice as many as the largest table it refers to. `--table-rows TABLE=N` sets one table exactly, and a target on a count sets it as well.

## Targets

A target names a number the project computes and the value it must have on the twin:

| Target | Meaning |
|--------|---------|
| `orders.amount=125000` | the sum of the column, or the count when it is not a number |
| `customers=1800` | the rows of the relation |
| `avg(orders.amount)=40`, `count(...)`, `distinct(...)` | the aggregate named |

Konstruct composes the relation's formula down to the source columns, runs it over a small draw in a read-only sandbox, and solves, with Gauss-Newton steps in Rust, the row counts, the means of the numeric columns and the weights of the categories the target depends on. Parameters that cost the data less are moved first: the rows of the table the target counts, before the rows of others. It then writes the twin and measures again on the whole of it, and reports the value asked for and the value achieved, which is within `--tolerance` (default 0.5%) when the target can be reached.

## Running the Project on the Twin

With `--run`, Konstruct builds the project's models over the twin in a locked DuckDB file next to it, reports the rows of each model, runs the dbt tests that are `unique`, `not_null`, `accepted_values`, `relationships` and `accepted_range`, and checks the data laws Konstruct proposes from the project's SQL. A test of another kind, and a law over something Konstruct cannot read, are listed as not checked: they are neither counted as held nor as broken. Models are built in a directory of Konstruct's own and moved into `OUT.built`, a directory beside the twin that Konstruct marks as its own and replaces only with `--force`.

## Like a Warehouse

`--like-warehouse [WAREHOUSE]` shapes the twin by the warehouse the project names, or the one given, reading only aggregates: row counts, how many values are present, the sum and the spread of a number, and the share of each category with at most 25 values. It selects no row, minimum or maximum. A target written without a value (`-t orders.amount`) takes the value the warehouse gives. Without `--epsilon` the aggregates are exact: over a group of one row an aggregate is that row's value, and a category value held by fewer than 10 rows is not used.

`--epsilon E` releases every aggregate with Laplace noise, so that the twin is differentially private where a neighbouring table has one row more or fewer. `E` is the budget this run spends, shared equally by the numbers it releases; a second run releases new noisy numbers and spends its budget again. The noise comes from the operating system's randomness, is never recorded, and is not related to `--seed`. A number is clipped in the query to the largest value a row may hold, which an `accepted_range` test with both `min_value` and `max_value` declares or `--clip TABLE.COLUMN=MAX` gives (a finite number above 0); a number with no bound is not read. A category is released for the values the project's source files declare (an `accepted_values` test, a literal in its SQL; never a compiled dbt manifest), each with a noisy count, so which other values the warehouse holds is not revealed. A declared value is kept only when its noisy count is more than three times the noise scale, so one that no row holds is kept about once in forty runs, and a value held by few rows may be dropped. A target read exactly from the warehouse cannot be combined with `--epsilon`; give its value.

## Output

The twin is `konstruct-out/twin/twin.duckdb`, or the file or directory of `--out`. A DuckDB twin carries a `konstruct_twin` schema, and a Parquet directory a `.konstruct-twin` file; `--force` replaces only what carries its mark, which must be a file of its own, not a link or a second name for another file, in a directory the current user owns. The output path and the directory it is in are refused when they are symbolic links, and files written inside a twin's directory replace a link there rather than follow it; a link further up the path is followed, as it is for any file. `--format parquet` writes one Parquet file for each table, named by its position and its name (`000_raw_customers.parquet`).

The report lists the row count of each table, each target with the value asked for and the value achieved, and each check with whether it held, broke or could not be made. `--json` prints the same as a document with a `format_version`, and the exit status is 1 when a check fails or a target is missed.

From Python:

```python
twin = Project('.').twin(targets=['orders.amount=125000'], run=True)
assert not twin.failed
```

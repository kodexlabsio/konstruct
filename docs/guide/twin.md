# Synthetic twins and simulated decisions

A synthetic twin is a made-up copy of the raw data a project reads: the same tables and columns, with
data that follows the project's rules and contains no real row. `konstruct twin` makes one, tuned so
that the project's own SQL gives the numbers you ask for. `konstruct simulate` uses twins to try a
business decision, such as a price rise, through the project's models before it is made.

Use a twin to run and test a project without production data. Use a simulation to see which numbers a
decision would move, by how much, and through which models.

```console
$ konstruct twin --target orders.amount=125000 --target customers=1800 --run
$ konstruct simulate "raw.orders.amount *= 1.05 where status = 'completed'"
```

Neither command needs dbt. Any project whose graph shows the tables its SQL, DAGs or jobs read has a
twin. Neither writes to a warehouse, and a warehouse is read only for aggregates, and only when you ask
(`--like-warehouse`).

## Make a twin

`konstruct twin` plans the schema from the graph, draws the tables with a seed, tunes the drawing so
the numbers you give come out right, and writes a new DuckDB file or a directory of Parquet files.

```console
$ konstruct twin --target orders.amount=125000 --target customers=1800 --run
```

The twin is `konstruct-out/twin/twin.duckdb` by default. The report lists the row count of each table,
each target with the value asked for and the value achieved, and each check with whether it held,
broke or could not be made. The exit status is 1 when a check fails or a target is missed.

| Option | Effect |
|--------|--------|
| `-t/--target NUMBER=VALUE` | A number the project must make from the twin (see [Hit target numbers](#hit-target-numbers)). Repeat it |
| `--rows N` | Rows of each table that refers to no other (default 1000) |
| `--table-rows TABLE=N` | The rows of one table exactly. Repeat it |
| `--seed N` | The same seed gives the same twin, whatever the number of cores (default 1) |
| `--start DATE` | The first day dates fall in (default 2024-01-01) |
| `--days N` | The length of that period in days (default 366) |
| `--tolerance SHARE` | How near a target counts as reached (default 0.005, so 0.5%) |
| `--run` | Build the project's models over the twin, run its dbt tests and check its data laws |
| `--like-warehouse [WAREHOUSE]` | Shape the twin by aggregates of the warehouse (see [Shape a twin like the warehouse](#shape-a-twin-like-the-warehouse)) |
| `--epsilon E` | With `--like-warehouse`, add noise so the twin is differentially private |
| `--clip TABLE.COLUMN=MAX` | With `--epsilon`, the largest value a row holds in a column. Repeat it |
| `-o/--out PATH` | The DuckDB file, or with `--format parquet` the directory |
| `--format duckdb\|parquet` | The output format (default `duckdb`) |
| `--force` | Replace an earlier twin at `--out` |
| `--json` | Print the report as a document with a `format_version` |

### What is drawn

A twin holds every source table the graph shows: dbt seeds and sources, and the tables a SQL file, an
Airflow DAG or a job reads without building them. Each column is drawn from what the project says about
it:

| Column | How it is drawn |
|--------|-----------------|
| Keys | Sequential and unique. A column is a key when a `unique` test, a name such as `id` or `orders_id`, a declared foreign key or an equality join says so |
| Foreign keys | Always resolve. When the child table has at least as many rows as its parent, every parent has at least one child, so a left join leaves no parent without rows. The number of children per parent is skewed, as real data is |
| Categories | Follow an `accepted_values` test or the literals the SQL compares the column with. A profile of the warehouse recorded by a build also gives values and shares, but never a value held by fewer than 10 rows |
| Numbers | A range and a distribution, whole or decimal as the column's type or the SQL says |
| Dates and timestamps | Fall in `--days` days from `--start`, with a weekly pattern. A column read as earlier than another (`created_at`, `shipped_at`) is never later |
| Sensitive columns | Drawn as placeholders (`person-17`), never from a value, and never read from a warehouse, even for their categories |

These rules hold by construction: keys are unique, foreign keys resolve, accepted values and ranges are
respected, and an order of two dates is kept. They are then checked on the twin and, with `--run`, on
the models built over it.

A table with fewer rows than the parent it refers to cannot give every parent a child, and the check
says so. A target such as `raw_customers=3000` beside `raw_orders=500` is that conflict.

### Set the row counts

- `--rows` is the number of rows of each table that refers to no other (default 1000).
- A table that refers to others has twice as many rows as the largest table it refers to.
- `--table-rows TABLE=N` sets one table exactly, and so does a target on a count.

### Hit target numbers

A target names a number the project computes and the value it must have on the twin:

| Target | Meaning |
|--------|---------|
| `orders.amount=125000` | The sum of the column, or the count of its distinct values when it is not a number |
| `customers=1800` | The rows of the relation |
| `avg(orders.amount)=40`, `count(...)`, `distinct(...)` | The aggregate named |

How a target is reached:

1. Konstruct composes the relation's formula down to the source columns and runs it over a small draw,
   in a read-only sandbox.
2. It solves for the row counts, the means of the numeric columns and the weights of the categories the
   target depends on, with Gauss-Newton steps in Rust.
3. Parameters that cost the data less are moved first: the rows of the table the target counts move
   before the rows of others.
4. It writes the twin, measures again on the whole of it, and reports the value asked for and the value
   achieved. That is within `--tolerance` when the target can be reached.

### Run the project on the twin

With `--run`, Konstruct builds the project's models over the twin in a locked DuckDB file next to it,
and then:

- reports the rows of each model;
- runs the dbt tests that are `unique`, `not_null`, `accepted_values`, `relationships` and
  `accepted_range`;
- checks the [data laws](verify.md#data-laws) Konstruct proposes from the project's SQL.

A test of another kind, and a law over something Konstruct cannot read, are listed as not checked:
they count as neither held nor broken.

Models are built in a directory of Konstruct's own, then moved into `OUT.built`, a directory beside the
twin that Konstruct marks as its own and replaces only with `--force`.

### Shape a twin like the warehouse

`--like-warehouse [WAREHOUSE]` shapes the twin by the warehouse the project names, or the one given,
reading only aggregates:

- row counts and how many values are present;
- the sum and the spread of a number;
- the share of each category, for a column with at most 25 values.

It selects no row, minimum or maximum. A target written without a value (`-t orders.amount`) takes the
value the warehouse gives. Without `--epsilon` the aggregates are exact: over a group of one row an
aggregate is that row's value, and a category value held by fewer than 10 rows is not used.

### Make the twin differentially private

Differential privacy adds random noise to each number read from the warehouse, so that the twin reveals
little about any single row. `--epsilon E` releases every aggregate with Laplace noise, so that the twin
is differentially private where a neighbouring table has one row more or fewer.

- `E` is the budget this run spends, shared equally by the numbers it releases. A second run releases
  new noisy numbers and spends its budget again.
- The noise comes from the operating system's randomness, is never recorded, and is not related to
  `--seed`.
- A number is clipped in the query to the largest value a row may hold. An `accepted_range` test with
  both `min_value` and `max_value` declares that bound, or `--clip TABLE.COLUMN=MAX` gives it (a finite
  number above 0). A number with no bound is not read.
- A category is released for the values the project's source files declare (an `accepted_values` test,
  a literal in its SQL; never a compiled dbt manifest), each with a noisy count. Which other values the
  warehouse holds is not revealed.
- A declared value is kept only when its noisy count is more than three times the noise scale. So a
  value no row holds is kept about once in forty runs, and a value held by few rows may be dropped.
- A target read exactly from the warehouse cannot be combined with `--epsilon`: give its value.

### Where the twin is written

- The twin is `konstruct-out/twin/twin.duckdb`, or the file or directory of `--out`.
- `--format parquet` writes one Parquet file for each table, named by its position and its name
  (`000_raw_customers.parquet`).
- A DuckDB twin carries a `konstruct_twin` schema, and a Parquet directory a `.konstruct-twin` file.
  `--force` replaces only what carries this mark. The mark must be a file of its own, not a link or a
  second name for another file, in a directory the current user owns.
- The output path and the directory it is in are refused when they are symbolic links. Files written
  inside a twin's directory replace a link there without following it. A link further up the path is
  followed, as it is for any file.

From Python:

```python
twin = Project('.').twin(targets=['orders.amount=125000'], run=True)
assert not twin.failed
```

## Simulate a decision

`konstruct simulate` runs a business decision through the project's own code before it is made. You
state the decision as a change to the raw data, such as a price rise, churn, a delay or growth.
Konstruct applies it to a twin, runs the project's models over the twin before and after, and reports
every number the project makes: its value before, its value after, the change, and an interval across
independent twins. It names the path through the models, filters and joins that carried the change,
and says which numbers did not move and why.

```console
$ konstruct simulate "raw.orders.amount *= 1.05 where status = 'completed'"
```

Plain SQL files, Airflow SQL tasks and dbt models run the same way, in a DuckDB that can read nothing
but the twin. No user code is run, and the command writes only its own directory.

| Option | Effect |
|--------|--------|
| `--runs N` | Independent twins to run on, 1 to 50 (default 5) |
| `--metric NUMBER` | A number to report: `orders.amount`, `avg(orders.amount)` or `customers` (rows). Repeat it. By default, every number |
| `--twin PATH` | A twin made earlier, by `konstruct twin` or an earlier simulation |
| `--out DIR` | The simulation's own directory (default `konstruct-out/simulate`) |
| `--seed N` | The seed of the first twin; run n uses seed + n (default 1) |
| `--target`, `--rows`, `--table-rows`, `--start`, `--days`, `--tolerance`, `--like-warehouse`, `--epsilon`, `--clip` | Shape the new twin, as for `konstruct twin` |
| `--json` | Print the report as JSON |

The command exits with status 1 when there is a [lineage finding](#check-the-lineage-against-the-run),
and 2 when the decision is refused.

### Write a decision

A decision is one or more statements separated by `;`. A statement has one of five forms:

| Form | Meaning |
|------|---------|
| `COLUMN *= N`, `+= N`, `-= N`, `= N` | Change a number: `raw.orders.amount *= 1.05` |
| `drop P% of TABLE` | Take out a share of the rows, and every row that refers to them |
| `COLUMN: 'a' -> 'b' [for P%]` | Replace a category value, for all the rows that hold it or a share of them |
| `shift COLUMN +N unit` | Move dates or timestamps. The units are seconds, minutes, hours, days and weeks |
| `add P% rows to TABLE [like CONDITION]` | Add copies of the rows a condition selects, with new keys |

```console
$ konstruct simulate "drop 10% of raw.customers where segment = 'smb'"
$ konstruct simulate "raw.payments.payment_method: 'coupon' -> 'credit_card' for 30%"
$ konstruct simulate "shift raw.orders.order_date +7 days"
$ konstruct simulate "add 20% rows to raw.orders like status = 'completed'"
```

- `COLUMN *= N`, a shift and a replacement take `for P%` to change a share of the rows they select.
- Every form but `add` takes `where CONDITION`. `add` takes the same condition as `like`.
- A condition is `column op value`, joined by `and`. `op` is one of `=`, `!=`, `<>`, `<`, `<=`, `>`,
  `>=`, `in (...)`, `is null` and `is not null`.
- Values are numbers, quoted text, and `true` or `false`. A date is quoted, as in
  `order_date >= '2024-03-01'`.
- A column is a raw column of the twin, or a business term from `definitions.yml` that holds exactly
  one. A model's column cannot be changed: the message names the raw columns it reads.

### How the twins are run

- `--runs N` draws N independent twins from the same plan and parameters, with seeds `--seed`,
  `--seed + 1` and so on.
- On each, the project's models run over the twin as drawn, and over the same twin after the decision,
  so the two sides differ only by the decision.
- Konstruct calibrates the first twin as `konstruct twin` does, or uses a twin you made with `--twin`.

The numbers reported are the ones the project makes:

- the rows of each raw table and each model;
- the sum of each measure of a raw table, and of each numeric column of a model that is not a key;
- the columns a dashboard or exposure shows.

A sum over no rows is 0. An average over no rows has no value, and a metric that has a value on one
side and none on the other has moved.

### Read the report

For each metric, the report gives the value before and after, averaged over the runs, the change, and
the change as a share of the value before. Each has a 95% interval from Student's t over the runs. The
change is judged within each run, where the two sides share a seed, so differences between twins that
the decision did not cause are left out. With one run there is no interval.

For each metric that moved, the path is the chain of columns from the raw column, with the filters,
joins and groups of each model it passed through. `through` says how the change reached the metric:

| `through` | Meaning |
|-----------|---------|
| `value` | The changed values flow into its formula |
| `filter` | A filter, join or group reads the changed column, so the rows the metric is over changed |
| `rows` | Only the rows taken out or added flow into it, as for a count |
| `both` | The values flow in, and a filter reads them as well |
| `none` | The lineage has no path from the changed data to it |

The report then groups the metrics:

- **Second-order effects** are the metrics that moved through `filter` or `rows`, ranked by the size of
  the change: a price rise that pushes orders over an `amount > 100` filter and so changes the count of
  large orders, or churn that changes the denominator of a per-customer figure. They are listed apart
  from the metrics that moved because a column they sum was changed.
- **Did not move** lists every other metric with its reason: no lineage path from the changed data to
  it, the changed rows do not reach it, or a filter reads the data and no row crossed it.

### Check the lineage against the run

The graph claims that a metric can move only if it is downstream of the changed data. The simulation
checks that claim, and reports a finding when:

- a metric moved and the graph has no path from the changed data to it (`moved_without_path`): the
  lineage is missing a dependency;
- a sum or an average did not move, although it takes a column whose values the run changed as it is,
  through direct references only, with no filter, join, group or expression on the way that could hide
  the change (`value_without_move`): the lineage claims a dependency the SQL does not have.

These are not findings: a formula that cancels the change, a case that leaves it out, a count of
distinct values, and any metric when the statements together changed no value (`*= 2` then `*= 0.5`).

### What is exact

A change is applied exactly, or refused with the reason.

- A factor is a decimal (`1.05` is 105/100), applied to the integer units of a whole or fixed-decimal
  column and rounded half away from zero.
- A number added to or set in a decimal column has no more decimals than the column.
- A share is the whole number of rows nearest to it (`10%` of 445 rows is 45), taken in the order of a
  hash of each row under the seed, so the same seed takes the same rows.
- Taking out rows takes out the rows that refer to them through foreign keys, and the rows that refer
  to those.
- Refused: a condition that selects no row, a key, a column that holds another kind of value, two dates
  left out of the order the data keeps (shift both), and a date outside the years 1 to 9999.
- Each statement reports the rows its condition matched, the rows its share chose, and the rows whose
  value changed (`changed`). `raw.orders.amount *= 1` chooses rows and changes none, and the report
  says so.

### Limits

- The decision is at most 4096 bytes, with at most 16 statements, 16 conditions in a `where`, and 64
  values in a list.
- A twin may hold at most 20,000,000 rows and 200,000,000 values (a row counts one for each column of
  its table), after the change as well as before it. So `add` is refused where it would pass that.
- The whole simulation is stopped after 1,800 seconds (`seconds` in Python), and after 300 seconds from
  the MCP tool.
- DuckDB runs with a memory limit, and each statement with a time limit, as for a twin.

### Where a simulation is written

The simulation's directory is `konstruct-out/simulate`, or `--out`. It holds:

| File | Holds |
|------|-------|
| `twin.duckdb` | The first baseline twin, with its plan, so `--twin` can use it again |
| `intervened.duckdb` | The first twin after the decision |
| `simulation.json` | The report |
| a marker | Marks the directory as Konstruct's |

- A simulation is built in a directory of its own inside it. Its files replace those of an earlier
  simulation only when it is done, one simulation at a time, so one that fails leaves the last as it
  was. `--twin` may name the twin an earlier simulation left there.
- Any other directory that is not empty is refused, and nothing is written there.
- The output path and the directory it is in are refused when they are symbolic links, and the files
  inside replace a link there without following it.

A twin given with `--twin` is opened with no access to anything but itself: no other file, URL or
extension, a memory limit and a deadline. It must hold its record as a table, not a view. `--target`,
`--rows`, `--table-rows` and `--like-warehouse` shape a new twin, so they are refused with `--twin`, as
are `targets`, `rows`, `row_counts` and `like_warehouse` in Python.

`--json` prints the report with a `format_version`: `intervention`, `steps` (the rows each statement
matched, selected, changed and took out of each table), `metrics`, `second_order`, `unmoved` and
`findings`.

From Python:

```python
result = Project('.').simulate("raw.orders.amount *= 1.05 where status = 'completed'", runs=10)
for metric in result.second_order:
    print(metric.label, metric.relative, metric.path)
```

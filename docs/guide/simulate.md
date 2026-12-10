# Simulating a Decision

`konstruct simulate` runs a business decision through the project's own code before it is made. You state the decision as a change to the raw data, such as a price rise, churn, a delay or growth. Konstruct applies it to a synthetic twin of the raw data ([A Synthetic Twin](twin.md)), runs the project's models over the twin before and after, and reports every number the project makes: its value before, its value after, the change, and an interval across independent twins. It names the path through the models, filters and joins that carried the change, and says which numbers did not move and why.

```console
$ konstruct simulate "raw.orders.amount *= 1.05 where status = 'completed'"
```

It does not need dbt. Plain SQL files, Airflow SQL tasks and dbt models run the same way, in a DuckDB that can read nothing but the twin, and no user code is run. It writes only its own directory.

## The Decision

An intervention is one or more statements separated by `;`. A statement is one of five forms.

| Form | Meaning |
|------|---------|
| `COLUMN *= N`, `+= N`, `-= N`, `= N` | change a number: `raw.orders.amount *= 1.05` |
| `drop P% of TABLE` | take out a share of the rows and every row that refers to them |
| `COLUMN: 'a' -> 'b' [for P%]` | replace a category value, for all the rows that hold it or a share of them |
| `shift COLUMN +N unit` | move dates or timestamps; the units are seconds, minutes, hours, days and weeks |
| `add P% rows to TABLE [like CONDITION]` | add copies of the rows a condition selects, with new keys |

`COLUMN *= N`, a shift and a replacement take `for P%` to change a share of the rows they select. Every form but `add` takes `where CONDITION`, and `add` takes the same condition as `like`. A condition is `column op value`, joined by `and`, with `op` one of `=`, `!=`, `<>`, `<`, `<=`, `>`, `>=`, `in (...)`, `is null` and `is not null`. Values are numbers, quoted text and `true` or `false`; a date is quoted, as in `order_date >= '2024-03-01'`.

```console
$ konstruct simulate "drop 10% of raw.customers where segment = 'smb'"
$ konstruct simulate "raw.payments.payment_method: 'coupon' -> 'credit_card' for 30%"
$ konstruct simulate "shift raw.orders.order_date +7 days"
$ konstruct simulate "add 20% rows to raw.orders like status = 'completed'"
```

A column is a raw column of the twin, or a business term from `definitions.yml` that holds exactly one. A model's column is not changed: the message names the raw columns it reads.

### What Is Exact

A change is applied exactly or refused, with the reason.

- A factor is a decimal (`1.05` is 105/100) applied to the integer units of a whole or fixed-decimal column and rounded half away from zero. A number added to or set in a decimal column has no more decimals than the column.
- A share is the whole number of rows nearest to it (`10%` of 445 rows is 45), taken in the order of a hash of each row under the seed, so the same seed takes the same rows.
- Taking out rows takes out the rows that refer to them through foreign keys, and the rows that refer to those.
- A condition that selects no row, a key, a column that holds another kind of value, two dates left out of the order the data keeps (shift both) and a date outside the years 1 to 9999 are refused.
- A statement reports the rows its condition matched, the rows its share chose and the rows whose value is not what it was (`changed`): `raw.orders.amount *= 1` chooses rows and changes none, and the report says so.
- The text is at most 4096 bytes, with at most 16 statements, 16 conditions in a `where`, and 64 values in a list. A twin may hold at most 20,000,000 rows and 200,000,000 values (a row is one for each column of its table), after the change as well as before it, so `add` is refused where it would pass that. The whole simulation is stopped after 1,800 seconds (`seconds` in Python), and after 300 seconds from the MCP tool.

## What Is Run

`--runs N` (default 5, at most 50) draws N independent twins from the same plan and parameters with seeds `--seed`, `--seed + 1` and so on. On each, the project's models run over the twin as drawn and over the same twin after the intervention, so the two sides differ only by the decision. Konstruct calibrates the first twin as `konstruct twin` does (`--target`, `--rows`, `--like-warehouse` and the other options of the twin), or uses a twin you made (`--twin PATH`, a DuckDB file or Parquet directory that `konstruct twin` wrote).

The metrics are the numbers the project makes: the rows of each raw table and each model, the sum of each measure of a raw table and of each numeric column of a model that is not a key, and the columns a dashboard or exposure shows. A sum over no rows is 0, as it is to anyone reading the number; an average over no rows has no value, and a metric that has a value on one side and none on the other has moved. `--metric` names others or limits the report to the ones given: `orders.amount` (a sum, or a count of distinct values for a column that is not a number), `avg(orders.amount)`, or `customers` for the rows of a table.

## The Report

For each metric the report has the value before and after, averaged over the runs, the change, and the change as a share of the value before, each with a 95% interval from Student's t over the runs. The change is judged within each run (the two sides share a seed), so differences between twins that the decision did not cause are not in it. With one run there is no interval.

For each metric that moved, the path is the chain of columns from the raw column, with the filters, joins and groups of each model it passed through. `through` says how the change reached the metric:

| `through` | Meaning |
|-----------|---------|
| `value` | the changed values flow into its formula |
| `filter` | a filter, join or group reads the changed column, so the rows the metric is over changed |
| `rows` | only the rows taken out or added flow into it, such as a count |
| `both` | the values flow in and a filter reads them as well |
| `none` | the lineage has no path from the changed data to it |

**Second-order effects** are the metrics that moved through `filter` or `rows`, ranked by the size of the change: a price rise that pushes orders over an `amount > 100` filter and so changes the count of large orders, or churn that changes the denominator of a per-customer figure. They are listed apart from the metrics that moved because a column they sum was changed.

**Did not move** lists every other metric with its reason: no lineage path from the changed data to it, the changed rows do not reach it, or a filter reads the data and no row crossed it.

### Lineage Findings

The graph's claim that a metric can only move if it is downstream of the changed data is checked against the run. A finding is reported when

- a metric moved and the graph has no path from the changed data to it (`moved_without_path`): the lineage is missing a dependency;
- a sum or an average takes a column whose values the run changed over as it is, through direct references only, with no filter, join, group or expression on the way that could hide the change, and did not move (`value_without_move`): the lineage claims a dependency the SQL does not have. A formula that cancels the change, a case that leaves it out or a count of distinct values is not a finding, and nor is any metric when the statements together changed no value (`*= 2` then `*= 0.5`).

The command exits 1 when there is a finding, and 2 when the intervention is refused.

## Output

The simulation's directory is `konstruct-out/simulate`, or `--out`. It holds `twin.duckdb` (the first baseline twin, with its plan so that `--twin` can use it again), `intervened.duckdb` (the first twin after the decision), `simulation.json` (the report) and a marker. A simulation is built in a directory of its own inside it and its files replace those of an earlier simulation only when it is done, one simulation at a time, so one that fails leaves the last as it was, and `--twin` may name the twin an earlier simulation left there. Any other directory that is not empty is refused and nothing is written there. The output path and the directory it is in are refused when they are symbolic links, and the files inside replace a link there rather than follow it. The twin's own limits apply: DuckDB runs with a memory limit and each statement a time limit.

A twin given with `--twin` is opened with no access to anything but itself: no other file, URL or extension, a memory limit and a deadline, and it must hold its record as a table, not a view; `--target`, `--rows`, `--table-rows` and `--like-warehouse` shape a new twin and are refused with it, in Python as `rows`, `row_counts`, `targets` and `like_warehouse`.

`--json` prints the report with a `format_version`: `intervention`, `steps` (the rows each statement matched, selected, changed and took out of each table), `metrics`, `second_order`, `unmoved` and `findings`.

From Python:

```python
result = Project('.').simulate("raw.orders.amount *= 1.05 where status = 'completed'", runs=10)
for metric in result.second_order:
    print(metric.label, metric.relative, metric.path)
```

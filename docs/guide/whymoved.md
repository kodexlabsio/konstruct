# Why a metric moved

`konstruct whymoved` explains why a metric changed between two periods: "Revenue fell 8% week on
week. Why?" It splits the change exactly over the source rows, finds the few segments that carry
most of it, and says which part of the pipeline (which file, task or job) each segment passes
through. It works from the metric's formula composed down to source columns and every filter and join
on the way, so it finds causes that slicing a dashboard one dimension at a time can miss.

```text
$ konstruct whymoved order_revenue.revenue --from 2026-01-05..2026-01-11 --to 2026-01-12..2026-01-18
order_revenue.revenue fell 33.0% (2,695 to 1,805, -890)
  2026-01-05..2026-01-11 to 2026-01-12..2026-01-18, on order_date
  = COALESCE(SUM(payments.amount), 0)
  = COALESCE(SUM(payments_export.amount), 0)  (in terms of sources)

Waterfall
  2026-01-05..2026-01-11                                    2,695  ############################
  payments_export.method = 'gift_card'                       -799                      --------
  orders.channel = 'web' and orders.coupon_code = 'SAVE10'    -91                     -
  2026-01-12..2026-01-18                                    1,805  ###################

Method: additive: the change is the sum of the segments' own changes.

Top contributors (2)
  1. payments_export.method = 'gift_card'  -799, -29.6% of the first value
      moved    980 to 181; 56 to 13 rows
      path     payments_export.method > SQLExecuteQueryOperator shop_daily.load_payments > dags/sql/load_payments.sql (payments) > SQLExecuteQueryOperator shop_daily.build_order_revenue > dags/sql/order_revenue.sql (order_revenue) > order_revenue.revenue
      data     rows stopped arriving: the last is at 2026-01-13, while other rows reach 2026-01-18
  2. orders.channel = 'web' and orders.coupon_code = 'SAVE10'  -91, -3.4% of the first value
      moved    182 to 91; 14 to 14 rows
      path orders.channel  orders.channel > SQLExecuteQueryOperator shop_daily.build_order_revenue > dags/sql/order_revenue.sql (order_revenue) > order_revenue.revenue
      path orders.coupon_code  orders.coupon_code > SQLExecuteQueryOperator shop_daily.build_order_revenue > dags/sql/order_revenue.sql (order_revenue) > order_revenue.revenue
      filters  order_revenue: GROUP BY: shop.raw.orders.channel, shop.raw.orders.coupon_code, shop.raw.orders.order_date, shop.raw.orders.order_id, shop.raw.orders.status

These carry 100.0% of the movement of the cells (their absolute changes added up, 890); nothing is left over. Searched 12 cells over 4 source columns.
```

## Read the result

- **The header** gives the change, the two periods, the time column, and the metric's formula as
  written and in terms of its sources.
- **The waterfall** goes from the first period's value, through each segment's contribution, to the
  second period's value.
- **The method** says how the change was split (see [Split the change](#split-the-change)).
- **Each contributor** is a segment: a set of source column values, such as
  `payments_export.method = 'gift_card'`. Its percentage is its contribution as a share of the first
  period's value.
  - `moved`: the segment's own sum and row count in each period. For a ratio, its rate and its weight
    (its share of the denominator) are shown in place of its sum.
  - `path`: the way from the loader of the source table through each model, file or task to the
    metric. A segment that fixes columns of two sources has one path for each column.
  - `filters`: the filters and joins on that path that read the column.
  - `data`: facts of the data, such as rows that stopped arriving.
- **The last line** says what share of the movement the contributors carry, and what the rest of the
  cells moved, up and down.

The contributions and the part left over add up to the change exactly.

## Choose the periods

A period is a date (`2026-01-05`) or a range of days with both ends included
(`2026-01-05..2026-01-11`), on a column of the metric's model. The two periods must not overlap.

Konstruct takes the time column from the model's group-by keys and the names of its columns
(`order_date`, `created_at`, `ts`). Name it with `--time COLUMN` when it cannot tell.

## Which metrics it explains

A metric is a column of a relation that SQL builds and that `konstruct verify` can run again: plain
SQL files (run by an Airflow task or by hand), dbt models, and any other step whose SQL Konstruct
reads. A Spark DataFrame job or a Looker measure is not SQL that `verify` runs, so it is not a metric
here.

The column can be:

- one that a model computes with aggregates (`SUM(amount)`, `COUNT(*)`, `SUM(a) / SUM(b)`, `AVG(x)`,
  or arithmetic on them, with `FILTER` and `COALESCE`), whose value over a period is the formula over
  the period's rows;
- one computed row by row, whose value over a period is its sum over the rows. `--agg avg` and
  `--agg count` give its average and its count. This includes a column that is itself the `SUM` of a
  step below, which a join repeats.

These are refused, with the reason:

- `MIN`, `MAX`, medians, `DISTINCT` aggregates and window functions, which cannot be split into
  shares per row.
- A formula that is undefined (divides by zero) in every order the sums can change in, or in a
  period.

A step that groups and is not the metric's own is read as it is. The sources it reads are not
dimensions, and the result lists them.

## Compare two definitions

`--base REF` compares the metric's definition at a commit with the one now, on the same data. It
separates a change of definition from a change of data, as
[`verify --effect`](release-notes.md#the-effect-on-todays-data) does.

```bash
konstruct whymoved order_revenue.revenue --base HEAD~1
```

- Both definitions run on the sources as they are now, and the difference is split the same way,
  each definition over its own rows.
- `--from PERIOD` limits both to a period.
- The ends of the waterfall are `base` and `head`.
- No facts of the data are stated, since the two sides are the same rows.

The two definitions must compute the metric from their sums the same way:

- A changed filter, join, source or expression inside a sum is split over the rows.
- A changed formula over the sums (`SUM(x)` becoming `SUM(x) * 1.2`) is refused, since no row moved
  it.
- A column that only one definition reads (the table of a join, the column of a filter) has no value
  in the other's rows, so it is not a dimension. It is the change itself, and the result names it
  before the waterfall, since the segments below it are only correlated with it.

## Options

| Option | Default | Effect |
|--------|---------|--------|
| `--from PERIOD` | | The first period |
| `--to PERIOD` | | The second period |
| `--time COLUMN` | found from the model | The column that dates the metric's rows |
| `--base REF` | | Compare the definition at this commit with the one now |
| `--agg sum\|avg\|count` | `sum` | How to total a column computed row by row |
| `--segments N` | 5 | The most segments to report, 1 to 50 |
| `--depth N` | 3 | The most source columns one segment fixes, 1 to 6 |
| `--budget SECONDS` | 10 | The most time the search may take, up to 600 |
| `--rows N` | 10,000,000 | The most rows copied from each source, 1 to 100,000,000 |
| `--warehouse WAREHOUSE` | | The warehouse to run on, as for `verify` |
| `--json` | | The result as a versioned JSON document |

A value outside its range is refused. A source with more rows in the periods than `--rows` is
refused, since its first rows are not the rows of either period: raise `--rows`, or name shorter
periods.

## Output

- **Text**, as above.
- **`--json`**: a versioned document with the values, the method, the factors with their Shapley
  values, the rate and mix totals, the share of the gross movement the contributors carry, and what
  the rest moved up and down. Each contributor has its `where`, `contribution`, `percent_of_first`,
  `paths` (one for each column it fixes), `filters`, `facts` and, for a ratio, its rate and weight in
  each period. The notes come last.
- **The `why_moved` MCP tool** returns the same document. It takes `rows` up to 10,000,000
  (1,000,000 by default).
- **Python**:

  ```python
  result = project.whymoved('order_revenue.revenue', '2026-01-05..2026-01-11', '2026-01-12..2026-01-18')
  result.change, [(c.label(), c.contribution) for c in result.contributors]
  ```

## How it works

### Compose the metric

The column's SQL is composed down to source tables, as [`verify --why`](verify.md) composes it.
Each source is copied into the sandbox: the warehouse attached read-only, a Postgres transaction that
is rolled back, or a sample of a remote warehouse in memory. Nothing is written to the warehouse.

- Where a `GROUP BY` computes the metric, the step is read ungrouped, each aggregate replaced by the
  row's share of it.
- Where a column is the aggregate of a step below it that a join repeats once per input row, that
  step is read ungrouped too.
- Either way, a row of a source table is a row of the metric.

When the metric's time column is a source column passed on as it is, only the two periods of the
source are copied, so the rows read are the rows compared. The whole source is copied when a step
between it and the metric looks at rows of other periods or folds them in:

- a window function (a row number, a `LAG`), `QUALIFY` or `LIMIT`;
- a table read twice;
- an aggregate, `DISTINCT` or `DISTINCT ON` whose keys do not hold the source's own date (a column of
  the same name from another table does not count).

### Find the dimensions

The dimensions are at most eight source columns:

- the columns that a filter, a join or a group-by of a relation upstream of the metric reads;
- the category columns beside them, with up to 64 distinct values (128 for a column the lineage
  reads). A column that is nearly unique is a key, and is left out.
- An integer column is a category only with few values: 16, or 32 where the lineage reads it.
- A column the metric adds up is the measurement, never a dimension.
- A null is a value of its own.
- A table the query reads twice has a dimension for each of its instances, named by its alias
  (`sales.kind (as f)`).
- Columns marked sensitive are not used (see [Sensitive data and erasure](sensitivity.md)).

### Sum each factor by cell and period

One query sums each sum the formula is made of, over each combination of the dimensions' values (a
*cell*), for each period. If there are more cells than can be searched, the dimension with the most
values is left out.

### Split the change

The change is split exactly over the cells, by a method that depends on the formula:

| The metric is | Method | The parts |
|---|---|---|
| one `SUM` or `COUNT` | additive | Each cell's own change |
| several sums that are multiplied, divided or subtracted | Shapley | Each sum is credited with the change it causes, averaged over every order the sums can move in. Its credit is shared among the cells by their share of that sum's own change |
| one sum over another, with or without a constant factor (an average, a rate, `100.0 * SUM(x) / COUNT(*)`) | rate and mix | For each cell, its weight (its share of the denominator) and its rate in each period |

For rate and mix:

- The part of the change within a cell is the change of its rate at the mean weight.
- The part between cells is the change of its weight at its mean rate, against the mean ratio.
- Each cell's rate part and mix part are computed for the cell and summed, so the two totals add up
  to the change.
- A cell with a numerator and no denominator in a period has no rate there. The ratio is then split
  by Shapley values instead, and the result says so.

Where a formula such as `x / (y - z)` divides by zero in some of the orders the sums can change in,
those orders are left out of the average, and the result says so.

### Search the segments

A segment fixes some dimensions to values, and its contribution is the sum of its cells'. The search
is greedy over the combinations of up to `--depth` dimensions:

1. Each round takes the segment with the largest contribution, discounted where its cells move both
   ways (`contribution² / sum of the cells' absolute shares`).
2. Among segments that score within 5% of the best, it takes the one whose own sum moved most in
   proportion to what it held. Among those that moved as much (within 5%), it takes the one with the
   fewest constraints.
3. It removes the segment's cells, so the segments are disjoint and their contributions add up.

Some rules keep the segments meaningful:

- A segment that holds most of the rows (a status nearly every row has) is replaced by the part of it
  that carries most of its change. One that is a part of the table, such as a region, is kept.
- A constraint is dropped only when the rows it adds are few (under 5% of what the segment holds), or
  when the segment moved as much in proportion without it. So a web coupon is not reported as the
  coupon when the store orders with it did not move.

The search stops at the first of:

- the segments carry 90% of the *gross* movement (the cells' absolute shares added up, so a change
  that nets to nearly nothing cannot give a share above 100%);
- `--segments` segments;
- `--budget` seconds. The result says when the search was cut short.

What is left over is shown as how the cells outside the segments moved it, up and down.

### Attribute each segment to the pipeline

For each column a segment fixes, Konstruct gives:

- the path from the loader of its source table (an Airflow task, a job or a connector that writes it)
  through each model, file or task the column passes through to the metric, by the lineage of that
  column;
- the filters and joins of those steps that read it;
- facts of the data, below.

The facts are:

- **Rows that stopped arriving**: the segment's last row is earlier than the data's last row by more
  than twice the segment's usual spacing in the first period. So a segment that comes once a week has
  not stopped between its weeks. A segment seen on a single day of the first period, the data's last,
  is not said to have stopped.
- **Nulls that appeared** in the measured source column among the rows that pass the filters.
- **A source whose date column ends** before the second period does.
- **A join that repeats a table's rows** more in the second period than in the first.

These facts are not stated when two definitions are compared.

## Speed

See [Performance](../performance.md#why-a-metric-moved).

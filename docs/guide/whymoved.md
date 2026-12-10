# Why a Metric Moved

"Revenue fell 8% week on week. Why?" Slicing a dashboard by one dimension at a time answers it only
as far as someone thinks to slice. Konstruct knows each metric's formula composed down to source
columns, every filter and join on the way, and which file, task or job computes each part, so
`konstruct whymoved` splits the change itself, exactly, and says which part of the pipeline carries
each piece. It works on a relation that SQL builds and that `konstruct verify` can rerun: plain SQL
files (run by an Airflow task or by hand), dbt models, and any other step whose SQL Konstruct reads.
A Spark DataFrame job or a Looker measure is not SQL that `verify` reruns, so it is not a metric
here.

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

Each contribution is computed from the rows, and the contributions and the part left over add up to
the change. The percentage is the contribution as a share of the first period's value. A segment
that fixes columns of two sources has one path for each column. For a ratio the segment's rate and
its weight (its share of the denominator) are shown in place of its sum.

## What It Does

1. **Composes the metric.** The column's SQL is composed down to source tables, as
   [`verify --why`](verify.md) composes it, and each source is copied into the sandbox
   (the warehouse attached read-only, a Postgres transaction that is rolled back, or a sample of a
   remote warehouse in memory). Nothing is written to the warehouse. Where a `GROUP BY` computes the
   metric, the step is read ungrouped, each aggregate replaced by the row's share of it; where a
   column is the aggregate of a step below it that a join repeats once per input row, that step is
   read ungrouped too. Either way a row of a source table is a row of the metric. Where the metric's
   time column is a source column, passed on as it is, the source is copied for the two periods
   alone, so the rows read are the rows compared. A source is copied whole instead when a step
   between it and the metric looks at rows of other periods or folds them in: a window function (a
   row number, a `LAG`), `QUALIFY`, `LIMIT`, a table read twice, or an aggregate, `DISTINCT` or
   `DISTINCT ON` whose keys do not hold the source's own date (a column of the same name from
   another table is not it).
2. **Finds the dimensions.** The source columns that a filter, a join or a group-by of a relation
   upstream of the metric reads, and the category columns beside them (up to 64 distinct values, 128
   for a column the lineage reads; a column that is nearly unique is a key, not a dimension), at most
   eight. An integer column is a category only with few values (16, or 32 where the lineage reads
   it), and a column the metric adds up is the measurement, never a dimension. A null is a value of
   its own. A table the query reads twice has a dimension for each of its instances, named by its alias
   (`sales.kind (as f)`). Columns marked
   sensitive are not used.
3. **Sums each factor by cell and period.** One query sums each sum the formula is made of over each
   combination of those columns' values (a *cell*), for each period. If there are more cells than
   can be searched, the column of the most values is left out.
4. **Splits the change exactly** over the cells, by the formula:

   | The metric is | Method | The parts |
   |---|---|---|
   | one `SUM` or `COUNT` | additive | each cell's own change |
   | several sums that are multiplied, divided or subtracted | Shapley | each sum is credited with the change it causes, averaged over every order the sums move in; its credit is shared among the cells by their share of that sum's own change |
   | one sum over another, with or without a constant factor (an average, a rate, `100.0 * SUM(x) / COUNT(*)`) | rate and mix | for each cell, its weight (its share of the denominator) and its rate in each period: the part of the change within the cell is the change of its rate at the mean weight, and the part between cells is the change of its weight at its mean rate against the mean ratio. Each cell's rate part and mix part are computed for the cell and summed, so the two totals add up to the change |

   The method is printed with the result. A ratio whose cell has a numerator and no denominator in a
   period has no rate there, and is split by Shapley values instead, which the result says. Where a
   formula such as `x / (y - z)` divides by zero in some of the orders the sums can change in, those
   orders are left out of the average, which the result also says; a formula that is undefined in
   every order, or in a period, is refused.
5. **Searches the segments.** A segment fixes some dimensions to values; its contribution is the sum
   of its cells'. The search is greedy over the lattice of up to `--depth` dimensions: each round
   takes the segment with the largest contribution, discounted where its cells move both ways
   (`contribution² / sum of the cells' absolute shares`), and removes its cells, so the segments are
   disjoint and their contributions add up. Among segments that score within 5% of the best, the one
   whose own sum moved most in proportion to what it held is taken, and of those that moved as much
   (within 5%), the one with the fewest constraints. A segment that holds most of the rows (a status
   nearly every row has) is replaced by the part of it that carries most of its change; one that is
   a part of the table (a region) is not. A constraint is dropped only when the rows it adds are few
   (under 5% of what the segment holds) or the segment moved as much in proportion without it, so a
   web coupon is not reported as the coupon when the store orders with it did not move. The search
   stops when the segments carry 90% of the *gross* movement (the cells' absolute shares added up, so a change that nets to nearly nothing
   does not make a share above 100%), at `--segments` segments or when `--budget` seconds have
   passed (the result says when it was cut short). What is left over is shown as the cells outside
   the segments moved it, up and down.
6. **Attributes each segment to the pipeline.** For each column a segment fixes, the path from the
   loader of its source table (an Airflow task, a job or a connector that writes it) through each
   model, file or task the column passes through to the metric, by the lineage of that column; the
   filters and joins of those steps that read it; and facts of the data: rows that stopped arriving
   (the last row of the segment against the last row of the data, when it is earlier by more than
   twice the segment's usual spacing in the first period, so a segment that comes once a week has not
   stopped between its weeks, and one seen on a single day of the first period, the data's last, is
   not said to have stopped), nulls that appeared in the
   measured source column among the rows that pass the filters, a source whose date column ends
   before the second period does, and a join that repeats a table's rows more in the second period
   than in the first. These facts are not stated when two definitions are compared.

## Periods and the Time Column

A period is a date (`2026-01-05`) or a range of days, both ends included (`2026-01-05..2026-01-11`),
on a column of the metric's model. Konstruct takes the column from the model's group-by keys and the
names of its columns (`order_date`, `created_at`, `ts`); name it with `--time COLUMN` when it cannot
tell. The two periods must not overlap.

## Which Metrics

A metric is a column of a relation that SQL builds and that `verify` can rerun:

- a column that a model computes with aggregates (`SUM(amount)`, `COUNT(*)`, `SUM(a) / SUM(b)`,
  `AVG(x)`, or arithmetic on them, with `FILTER` and `COALESCE`), whose value over a period is the
  formula over the period's rows;
- a column computed row by row, whose value over a period is the sum of it over the rows
  (`--agg avg` and `--agg count` give its average and its count), including one that is itself the
  `SUM` of a step below, which a join repeats.

`MIN`, `MAX`, medians, `DISTINCT` aggregates and window functions cannot be split into shares per
row, and are refused with the reason. A step that groups and is not the metric's own is read as it
is: the sources it reads are not dimensions, and the result lists them.

## Comparing Definitions

`--base REF` compares the metric's definition at a commit with the one now, on the same data (as
[`verify --effect`](release-notes.md) separates a definition change from a data change). Both
definitions are run on the sources as they are now, and the difference is split the same way, with
each definition's own rows:

```text
$ konstruct whymoved order_revenue.revenue --base HEAD~1
```

`--from PERIOD` limits both to a period. The ends of the waterfall are `base` and `head`. The two
definitions must compute the metric from their sums the same way: a changed filter, join, source or
expression inside a sum is split over the rows, but a changed formula over the sums
(`SUM(x)` becoming `SUM(x) * 1.2`) is not, and is refused, since no row moved it. A column that only
one definition reads (the table of a join, the column of a filter) has no value in the other's rows,
so it is not a dimension. It is the change itself, and the result names it before the waterfall,
since the segments below it are only correlated with it. The facts of the data are not stated: the two sides are the same rows.

## Limits

`--segments` is from 1 to 50, `--depth` from 1 to 6, `--budget` up to 600 seconds and `--rows` from 1
to 100,000,000; a value outside is refused. `--rows` is the most rows copied from each source, and
a source with more rows in the periods is refused, since its first rows are not the rows of either
period: raise `--rows`, or name shorter periods. The `why_moved` MCP tool takes `rows` up to
10,000,000 (1,000,000 by default).

## Output

The text above, `--json` (a versioned document: the values, the method, the factors with their
Shapley values, the rate and mix totals, the share of the gross movement the contributors carry and
what the rest moved up and down, each contributor with its `where`, `contribution`,
`percent_of_first`, `paths` (one for each column it fixes), `filters`, `facts` and, for a ratio, its
rate and weight in each period, and the notes) and the `why_moved` MCP tool, which returns the same
document. In Python:

```python
result = project.whymoved('order_revenue.revenue', '2026-01-05..2026-01-11', '2026-01-12..2026-01-18')
result.change, [(c.label(), c.contribution) for c in result.contributors]
```

## Speed

See [Performance](../performance.md#why-a-metric-moved).

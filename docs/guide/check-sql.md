# Checking SQL against the project

`konstruct check-sql` reads a query an agent or an analyst wrote, without running it, and says
where it disagrees with the project: a filter an approved definition requires and the query leaves
out, a join that repeats rows, a column that does not exist. Run it before the query runs or its
answer is given. The `check_sql` MCP tool runs the same check, and [`konstruct ask`](ask.md) runs it
on every SELECT the model writes.

```bash
konstruct check-sql query.sql                # exit 1 when the query breaks an approved definition
konstruct check-sql - --strict < query.sql   # from standard input; exit 1 on a warning too
```

Each finding names a [rule](#rules), says how to fix the query, and gives the evidence it rests on:
the definitions, keys, tests and relationships. Where the fix is safe to make, the result also
carries the [corrected SQL](#corrected-sql).

## Options

| Option | Effect |
|--------|--------|
| `FILE` | A file of SQL, or `-` to read it from standard input |
| `--strict` | Exit with status 1 on a warning as well as an error. With `--history`, on a shadow metric of an approved term |
| `--format text\|markdown\|json` | `markdown` prints a table for a pull request comment; `json` prints the result as data |
| `--json` | The same as `--format json` |
| `--history` | Check the warehouse's query history in place of a file (see [Shadow metrics](usage.md#shadow-metrics)) |

## Severity and exit status

| Severity | When |
|----------|------|
| `error` | The query breaks an approved definition, or cannot be parsed |
| `warning` | Any other problem. A match by name alone is never an error |
| `info` | A note, such as a join an ontology pack presumes safe |

The check passes when every statement was analysed and no finding is an error. A statement it
could not analyse does not pass. `--strict` fails on a warning too.

## What it compares

The query is read in the graph's dialect. Each output column that aggregates is a **measure**.

**The measure's formula** is composed down to source columns:

- through CTEs, subqueries and each branch of a UNION;
- with the WHERE, ON and HAVING clauses on the way;
- with the condition of a `FILTER` or `CASE` inside the aggregate;
- with the filters the graph shows hold on every source row of the columns the measure reads.

Some filters do not hold on every source row, in the same model or upstream:

- a filter in a CTE beside the column;
- a filter on one input of a COALESCE, or on one branch of a union;
- a filter on another alias of the same table, or on a column copied from one;
- a filter in the ON of a LEFT JOIN, for the other side;
- a filter above a window or an aggregate.

A graph built by an earlier Konstruct shows no such filters, and the finding says to rebuild it.

**What the measure is compared with:**

- The business term it is named for, by name or synonym. The name can be its output's, the
  column it is computed as, or a CTE it passes through or rolls up (where it is the CTE's one
  aggregate).
- The column of the project that already holds it.
- A term of [dbt's semantic layer](definitions.md#dbts-semantic-layer) is compared by its own
  formula. Its filters are required only of a measure named for it.

## Rules

| Rule | What it finds |
|------|---------------|
| [`missing-filter`](#missing-filter) | A measure computed without a filter its definition, or the column that holds it, applies |
| [`formula-differs`](#formula-differs) | A measure computed differently from the column that holds it |
| `recomputes-measure` | A measure recomputed that a column of the project already holds |
| [`conflicting-column`](#conflicting-column) | A measure named for a term, computed only from other terms' columns |
| [`minor-units`](#minor-units) | A result still in minor units of a currency, such as cents, where the project reads the column in whole units |
| [`retired-column`](#retired-column) | A column bound to a retired term |
| [`fan-out`](#fan-out) | A sum, count or average over a join that repeats the rows it aggregates |
| `mixed-grain` | A measure of a coarser grain repeated on every row of a finer one |
| `join-off-relationship` | Two related relations joined on columns their relationship does not use |
| `unknown-join` | A join that no relationship or unique key vouches for |
| [`presumed-key`](#presumed-key) | A join taken as safe because an [ontology pack](ontology-packs.md) presumes a column unique (an `info` note) |
| [`unknown-relation`, `unknown-column`](#unknown-relation-unknown-column) | A relation or column the project does not have |
| `unparsed`, `unchecked` | SQL that could not be parsed, or a statement that parses but could not be analysed |

### `missing-filter`

A measure computed without a filter its definition, or the column that holds it, applies.

**Terms that share a column**

- Where several terms share a column, a measure named for one of them is held to that one's
  filters.
- A measure that computes an approved term on the column is not held to the filters of the other
  terms. Computing a term means aggregating every column the term's value reads, with every filter
  that term requires.
- Example: `SUM(product_price)` computes an unfiltered *Revenue*, so it is not held to the filter
  of *Food revenue*, which filters the same price.
- `SUM(supply_cost)` does not compute a *Gross margin* of the price and the cost.

**Names**

- A name that holds a term's name on word boundaries names the measure for that term. The longest
  such term wins.
- A word such as `non` or `excluding` before the term's name stops the match.
- `total_food_revenue` and `food_revenue_per_order` are *Food revenue*. `non_food_revenue` is not.

**Part of a measure's rows**

- A column that computes a measure term's formula from the same columns over some of its rows is
  that measure for those rows. The card payments of an order amount are an example.
- A query of such a column needs the term's filters too, as a warning.
- A slice on a column the term filters is another idea and needs none. An example is the amount of
  returned orders, where the term keeps completed ones.
- A query that filters or groups by that column itself gets only a note, with no rewrite.

**NULLs**

- A filter that only drops the group of NULLs of the column a measure is grouped by
  (`WHERE k IS NOT NULL ... GROUP BY k`) changes no other group's value. A query grouped by `k`
  too needs no such filter.
- A query grouped otherwise, or not grouped, adds those rows in and needs it.
- Some filters are never true where their column is NULL: a comparison, `IN`, `LIKE` or `BETWEEN`
  on the column, in a WHERE or an inner join's ON. On the relations the measure's own columns come
  from, such a filter applies that column's `IS NOT NULL`.
- The same filter on a row tied to them, such as the customer's first order, does not.

### `formula-differs`

A measure computed differently from the column that holds it. These count as the same formula:

- A constant factor inside or outside a sum or an average: `SUM(x * 2)` and `2 * SUM(x)`.
- `SUM(x / 100)` and `SUM(x) / 100.0`, where `/` never truncates. Dividing two integers truncates
  in Postgres, Redshift, SQL Server, Fabric, Trino, Presto, Athena, SQLite, Teradata, Dremio,
  Drill, Materialize and RisingWave, so there they differ.
- A function written in another case (`sum` and `SUM`). BigQuery and ClickHouse keep the case as
  written.

A measure that reads several of the columns a term is bound to, when they come from different
columns (gross profit: price and cost), is not compared with any one of them. An `info` note says
the formula was not compared.

### `conflicting-column`

A measure named for a term (by name or synonym) whose formula cannot be compared with the term's.

- It applies when the measure reads none of the term's columns, nor a column they are computed
  from or that is computed from them.
- It also needs the measure to read only columns of other terms, or columns theirs are computed
  from.
- Example: a term bound to each item's price, and `revenue` added up from the order total.
- A measure that also reads a column no other term holds, such as the order total less its tax,
  may compute the term another way, and passes.
- It is a warning, as every match by name alone is.
- An output the query leaves unnamed is not compared with a term.
- Where the formulas can be compared, `formula-differs` reports the difference.

### `minor-units`

A result still in minor units of a currency, such as cents, where the project reads the column in
whole units.

**When the project reads a column in whole units**

- Every column of the project that divides it by a constant divides it by 100 (or 1000), and
  either of these holds:
  - the column or a copy of it is named for minor units (`tax_paid_cents`);
  - a term with `unit: currency` carries the divided column's units: it adds, picks or aggregates
    its values, or scales them by a constant.
- A rate that multiplies another column is not an amount of money. An example is a discount
  percentage divided by 100, applied to a subtotal times one minus the rate.

**What passes**

- A result divided by that constant, however written: `/ 100`, `/ 10 / 10`,
  `/ CAST(100 AS DECIMAL)`.
- A ratio of two such amounts.
- A count.
- An output named for minor units.
- A median, percentile or quantile of such amounts is still in minor units, and is reported.

**Filters in minor units**

- A filter that compares such a column with the value a term's filter requires of the whole-unit
  column is reported. Example: `order_total >= 20` on cents, where the term requires 20 dollars.
- `order_total >= 2000` on cents counts as that term's filter on the measure's own rows, when:
  - the column the term filters is the integer or decimal cents divided by 100 and nothing else;
  - the dialect's `/` never truncates.
- A cast or a rounding moves the boundary: `CAST(1960 / 100 AS INT)` is 20.

### `retired-column`

A column bound to a retired term. It is not reported when the query computes an approved term
that column holds, and is not named for the retired one.

### `fan-out`

A sum, count or average over a join that repeats the rows it aggregates. The evidence comes from
the keys, unique tests and relationships of the [ontology](ontology.md).

**Keys nothing enforces**

- A primary key that nothing enforces, as every primary key on Snowflake or BigQuery, does not show
  a join onto it safe.
- A join onto a dimension keyed that way is reported. Add a `unique` test on its key to show it is
  safe.

**How a key flows upstream**

A key flows upstream only through a view, or a dbt model built whole as a table and read from its
compiled SQL, whose query:

- reads one relation;
- keeps each of its rows once: no filter, sample, `GROUP BY`, `DISTINCT`, `PIVOT`, `UNION ALL`, or
  join that drops or repeats rows;
- has no pre- or post-hook, and no enforced contract (whose column types can drop a collation);
- for a table, has no `on-run-start` or `on-run-end` hook in the project;
- is not created by a macro of the project or an installed package that replaces how dbt creates
  views or tables, such as its own `create_view_as` or a view materialization;
- copies the key unchanged.

So a unique test on a staging view that renames a raw table's `id` shows the raw `id` unique. An
incremental model merged on its key, a snapshot, or a table loaded some other way says nothing of
the table it reads, which may hold every version of a row.

**Keys a query makes**

- `SELECT DISTINCT` is unique on its columns other than literals. A function such as `uuid()`,
  `random()` or `now()` is not a literal.
- The rows where `ROW_NUMBER() OVER (PARTITION BY k ...) = 1` are unique on the partition's
  columns. This includes the partition of a named window (`OVER w ... WINDOW w AS (PARTITION BY k)`).
- An `UNNEST` in the select list repeats the rows they keep. It leaves only the `DISTINCT`'s whole
  output unique, and after a `GROUP BY` no key at all.
- `GROUP BY ALL` is unique on its items that are not aggregates. An aggregate in a scalar subquery
  of an item leaves it a grouping item.
- `ROLLUP`, `CUBE`, `GROUPING SETS`, `WITH ROLLUP` and `WITH TOTALS` add rows that span the groups.
  They make no key and fix no column.

**Joins**

- A join on every column of a unique key of a source, in an inner join's ON or the WHERE clause,
  from whichever other sources, repeats nothing.
- An outer join's ON fixes nothing, since the join keeps the rows it does not match.
- A LEFT or FULL join's ON pairs only the rows of the source it joins. An equality there between
  two other sources fixes nothing.
- `IS NOT DISTINCT FROM` counts as equality on a key a `DISTINCT` or `GROUP BY` makes, which holds
  one row for NULL.
- A source joined on a range and no equality (`d.day <= o.ordered_at`) is reported, as any number
  of its rows can match.
- A join into intervals, such as `t >= s AND t < n` with `n` the `LEAD(s)` of the next row, is
  reported unless its equalities cover a key of the intervals.

**Which columns count**

- Only the columns a sum or average adds up count.
- A column in a `CASE WHEN` condition only chooses the rows. A sum of each payment's amount where
  its order is completed adds each payment once.

**Averages grouped by a key**

- An average of a column of a source whose key the `GROUP BY` holds is not reported, since each
  group repeats one row of it. This needs a key in which no row holds NULL.
- A key with no NULLs is a unique column with a `not_null` test, an enforced primary key, or the
  columns a `GROUP BY` or `DISTINCT` makes unique.
- A `unique` test alone lets many rows share NULL in one group.
- A key only an ontology pack presumes does not count.

**A dimension's value on a finer grain**

- A dimension's value summed once per row of the side that keeps its grain is not reported where
  the definition of a measure (`kind: measure`) binds a column that repeats that value on rows
  keyed the same way. Example: a revenue measure may bind each order item's copy of its product's
  price.
- For a CTE's aggregate, a bound column that holds the same aggregate grouped by the same columns
  counts in the same way.
- A term that only names the column does not count.
- A model of the project that sums the value there does not vouch for it, since it can repeat the
  value as wrongly as the query.

### `presumed-key`

- A source system's identifier that an ontology pack binds, such as Stripe's `customer.id`, is
  taken as unique, though nothing in the project tests it.
- This does not apply in a table its loader lands with a row per version or per sync.
- Evidence that rests on such a key says `presumed unique by the stripe pack`. A relationship that
  only a pack gives says so too.

### `unknown-relation`, `unknown-column`

- In a graph of several dbt projects, which keeps the default schema of one, a query whose
  unqualified names that schema does not hold is read in the one schema that holds them all.
- A table function (`read_csv(...)`) has the columns its call lists (`columns = {...}`). Without a
  list, its columns are not checked.
- The graph may not list every column of a relation, when no warehouse or dbt catalog gave them. A
  column such a relation does not list gets an `info` note, unless its name is close to one it
  does list, which is likely misspelt.

## Corrected SQL

Where a fix changes the measure and no other column of the result, the result carries the
corrected SQL:

| Finding | Fix |
|---------|-----|
| A missing filter, when only the measure reads the rows it removes | Added to the WHERE clause |
| A missing filter, otherwise | Added to the measure's aggregate, as `FILTER (WHERE ...)`, or `IFF` or `IF` in a dialect without it |
| A join off its relationship | Put back on the relationship's columns |
| A retired column | Swapped for its replacement, under the same output name |

No filter is added to a measure that ranks or limits rows (QUALIFY, ORDER BY with LIMIT, a window
over it), since the rows kept would change too.

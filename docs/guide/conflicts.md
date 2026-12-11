# Finding conflicting definitions

Most data stacks compute their key measures more than once: revenue in a finance mart, again in a
marketing table, again in a dashboard extract. `konstruct conflicts` finds the columns that compute
the same business idea and shows exactly how they differ, before the numbers do. Take the result to
the people who own the number, agree one definition, and record it in
[`definitions.yml`](definitions.md).

```text
$ konstruct conflicts
1 conflicting definition among 5 computed columns.

revenue
  daily_revenue.revenue  vs  daily_performance.total_revenue
    Compared because they have names that mean the same thing; downstream weight 6.
    daily_revenue.revenue counts only the rows where orders.status = 'completed'.
    a  daily_revenue.revenue = SUM(orders.amount)
       in finance/revenue.sql; feeds 1 columns
    b  daily_performance.total_revenue = SUM(orders.amount)
       in marketing/daily.sql; feeds 1 tasks, 2 columns
       carried into weekly.revenue
    - filter only in daily_revenue.revenue: WHERE orders.status = 'completed'  (finance/revenue.sql)
```

Each finding shows the two columns, why they were compared, one sentence on how they differ, each
side's formula and file, and every filter, join or aggregation that differs.

## Options

| Option | Effect |
|--------|--------|
| `--all` | Also list the other pairs: measure conflicts that are not likely, segments, grain pairs and name pairs |
| `-n N` | At most N pairs, the N most depended on downstream |
| `--format markdown` | Print Markdown instead of text |
| `--json` | Print every pair as JSON |
| `--no-write` | Do not write `CONFLICTS.md` and `conflicts.json` |
| `--fail-on-conflict` | Exit with status 1 on any pair, grain and name pairs included. It says so when there is no measure conflict |
| `--fail-on-measure-conflict` | Exit with status 1 on a measure conflict, confident or not |

## What it writes

| Output | Contents |
|--------|----------|
| `CONFLICTS.md` | One section per conflict, with a table of both formulas and a list of differences |
| `conflicts.json` | Every pair, with its `kind`, `confident`, `rank`, `explanation`, `likelihood` and each side's `grain` |
| `graph.html` | The conflicts page shows the most consequential hundred, until the graph changes |
| MCP `conflicts` | The same list, so an agent can check whether a measure already exists before adding another |

The findings a build ends with name up to three conflicts. They are only pairs of columns that the
project's own terms bind to one term, or pairs where one column is bound and the other is bound to
no term of its own, is named like the term or a synonym, and is a likely measure conflict with it.
Run `konstruct conflicts` after a build to see every one.

## Kinds of pair

| Kind | Means | Example |
|------|-------|---------|
| `measure` | Two amounts made of the same source data that count something else: a filter, a value column or a formula tells them apart | Revenue with and without cancelled orders |
| `segment` | One measure over two segments: each side keeps values of a column the other leaves out | `license LIKE '%Black%'` against `license LIKE '%Green%'` |
| `grain` | One measure at two grains, or two that differ only in a way that changes no total | `the same measure at a different grain (per order_month against per seller_id)` |
| `name` | Two columns that share only a name | A closing price of two markets, or a `status` of two tables |

By default the text lists only the **likely conflicts**: measure conflicts likely to be two
definitions of one number (`confident` in the JSON). Check each against what the project means by
the number. The summary counts the other pairs by kind, and `--all` lists them.

### The explanation

Each likely conflict comes with one sentence. It says:

- what each side counts: `b.revenue counts only the rows where orders.status <> 'void'`, or
  `accounts.arr counts only the rows where subscriptions.status <> 'canceled'; subs.arr counts only
  the rows where subscriptions.status = 'active'`;
- or what one side does with a column the other does not read: `order_revenue.revenue also adds
  orders.shipping` (or `also multiplies by`, `subtracts` or `divides by` it);
- or, where the two formulas differ, the smallest part of each that holds every difference.

Each piece of SQL it quotes is on one line and cut at 160 characters. At most three conditions or
columns are named, with how many more. Two readings of one relation in a query are told apart
(`orders` and `"orders#2"`).

### The order of findings

The text lists the pairs most likely to be two definitions first, each under its own heading
(`rank`):

1. measure conflicts, confident ones first;
2. segments;
3. grain pairs;
4. name pairs.

Within each, pairs are ordered by `likelihood`, then by what depends on each side downstream:
exposures and dashboards, approved business terms, orchestration tasks and downstream columns.

`conflicts.json`, `--json`, the MCP tool and `-n N` keep the order by downstream weight alone, so
`-n N` gives the N pairs most depended on.

## Check a conflict on the data

`konstruct conflicts` reads only the SQL. To see whether the two columns disagree on the data, and on
which rows, run `konstruct verify --conflicts` (see
[Conflicts on the data](verify.md#conflicts-on-the-data)).

## Details

### Which columns are compared

- Computed columns whose names mean the same thing once qualifiers and synonyms are folded together
  (`revenue`, `total_revenue`, `sales_amount`), read with the abbreviations and synonyms of
  [search by meaning](search.md).
- Columns named like a business term in `definitions.yml`, or like one of its synonyms.
- Columns bound to the same term.
- A metric of dbt's semantic layer that holds a column, as a side of its own (see
  [Conflicts with dbt metrics](definitions.md#conflicts-with-dbt-metrics)).

### Which columns are left out

- Keys, plain copies and columns derived from one another. A column built from another inherits its
  definition and is listed as *carried into* it.
- Columns that hold no definition of their own (below). A column of the same idea built from one of
  them is carried into it as well.

A column holds no definition of its own when it is:

- a source column copied through casts that keep every value of it (see
  [Casts that keep every value](#casts-that-keep-every-value));
- a value of no source column that only labels rows:
  - the `CAST(NULL AS TIMESTAMP)` a staging model writes for a column its source lacks;
  - a string that stays text, such as a connector's name or a currency code;
  - a union or a `CASE` of no column whose every value is one (the `'credit'` and `'debit'` rows of a
    double entry);
  - a date a series generates, or the time of the load;
- a copy of such a placeholder, as it is or through casts.

These are still compared:

- a value computed from a placeholder (a sum, a `CASE`, arithmetic);
- a number, however the SQL writes it: `0.2 AS tax_rate`, a string cast to a number or a time
  (`CAST('0.2' AS DECIMAL(5, 2))`, `DATE '2024-04-01'`), or the amount of an interval or of date
  arithmetic (`CURRENT_DATE - INTERVAL '30' DAY`, `DATE_SUB(CURRENT_DATE(), INTERVAL 30 DAY)`);
- a value whose lineage could not be read.

A NULL that a staging model writes for a column of a source whose columns no warehouse or catalogue
lists is not a placeholder. This is how a dbt package fills in every column it cannot list when
Konstruct builds from the files alone. The NULL stands for a column the source has, so it is left out
as that column would be, and a value computed from it
(`CASE WHEN status = 'paid' THEN TRUE ELSE FALSE END`, `COALESCE(_deleted, FALSE)`) is compared.

### Casts that keep every value

Konstruct reads a cast from the type's precision, scale, length and time zone. These casts keep
every value:

- to a wider integer or decimal;
- a decimal of at most 15 digits to `DOUBLE`;
- a text into a text at least as long;
- any value except a float or an interval into a text of no length, where that type holds any value
  in full: DuckDB's text types, Postgres's `VARCHAR` and `TEXT`, and, from a text, Snowflake's
  `VARCHAR` and BigQuery's `STRING`. A float or interval is excluded because equal values, such as
  `-0.0` and `0.0` or `'1 month'` and `'30 days'`, can be written as two texts;
- an array, map or struct, when each of its elements is kept.

These casts do not:

- a cast that rounds, truncates, narrows, adds or drops a time zone, or changes what the value means:
  `CAST(ordered_at AS DATE)`, a decimal to fewer places, a number to a boolean, a timestamp to
  Snowflake's `VARCHAR`;
- a text to a bare `CHAR`, which Postgres reads as `CHAR(1)`, or to T-SQL's bare `VARCHAR`, which is
  `VARCHAR(30)`;
- a cast from a type the build does not know;
- a cast to a text of no length in a dialect not named above.

### How much the left-out columns remove

Built from their files alone, with every column changed, the gate's conflicting-definition check
finds these pairs on Fivetran's packages, against the pairs found when the columns above are compared
too:

| Package | Commit | Pairs | Pairs if compared |
|---------|--------|------:|------------------:|
| `dbt_apple_store` | `e44c2b5` | 0 | 9 |
| `dbt_shopify` | `e67c958` | 306 | 782 |
| `dbt_hubspot` | `f8448af` | 178 | 513 |
| `dbt_stripe` | `348c895` | 1 | 394 |
| `dbt_quickbooks` | `28d88f6` | 484 | 1,614 |

Measured with `uv run .kodex/scripts/gate_noise.py fivetran/dbt_NAME@SHA`. Most of what remains are
values computed from staging columns that such a build writes as NULL, such as the timestamps
converted to UTC that `dbt_shopify`'s staging models compute from columns of sources whose columns
were guessed.

### What is compared

For each column:

- its formula in terms of source columns (from `explain`);
- the source columns themselves;
- the filters and joins on its whole route back to source, with the file each is in;
- the aggregation at the top;
- the grain: what its relation groups by, followed back to source columns.

Pairs that agree on all of these are not reported. Each filter and join of the relations on the route
is listed as it is written.

What decides a pair's kind and its explanation reads them through lineage:

- A filter on a column that is a plain copy of another is read as a filter on the column it copies.
  `fact_sales.order_status = 'delivered'` and `dim_orders.order_status = 'delivered'` filter alike
  when both copy `orders.order_status`.
- SQL comments are not part of a filter or a formula, and no explanation quotes one.
- A deduplication (`QUALIFY ROW_NUMBER() OVER (PARTITION BY ... ORDER BY ...) = 1`) that orders by a
  relation the measure does not read picks one of the rows a join to that relation repeats. It does
  not change what the measure counts.
- A relation the measure does not read, reached only through outer joins, keeps rows the measure
  never adds up. It does not change what the measure counts either.

### What "the same" means

Formulas that compute the same thing count as the same however they are written:
`SUM(price * quantity)` and `SUM(quantity * price)`. Two formulas written the same are never a
formula difference.

- The same means the same result for every value of the source columns, NULL included, and for every
  set of rows, none included.
- Arithmetic is exact, so floating-point rounding is not taken into account.
- A formula that divides by zero is compared only where it is defined.
- Any other function is compared by its name and arguments.
- A volatile function such as `RANDOM()` is a different function at each place it is called.
- A column with a `not_null` test is never NULL, except where a relation with an outer join (`LEFT`,
  `RIGHT` or `FULL`) reads it: there it may be NULL where no row matches, on either side of the join.
  Two formulas that differ only in that are reported as the join alone, when only one route has it.
- Two formulas that agree only when no source value is NULL and every group has rows, such as
  `SUM(amount) - SUM(discount)` and `SUM(amount - discount)`, are a formula difference noted *the
  same unless a source value is NULL or there are no rows*, with the values that show it.

A formula not shown to be the same comes with a witness: values at which the two give different
results, or the name of the function they apply differently.

- A witness of values of source columns alone shows that the two differ.
- A witness that also sets an expression they share (a `CASE` condition, a subquery) reads *they
  differ if* those expressions *take these values*, which they may never do.

### Amounts

- Columns of different names that mean the same thing are not paired when one holds an amount and
  the other a moment, a flag or a text (`amount_paid` and `payment_at`).
- This is read from the declared type, the formula and the name. For a column that passes on what it
  reads (`COALESCE(amount_paid, amount_due, 0)`), it is read from the columns it reads.
- Columns of one name, or bound to one business term, are paired whatever each holds: a `revenue`
  cast to text and a `revenue` that is a sum.
- For a measure conflict, both columns must hold amounts.

Whether a column holds an amount is read from the formula's syntax, looking through `COALESCE`,
`ROUND`, `CAST`, `NULLIF`, an aggregate's `FILTER` and windows:

| Amount | Not an amount |
|--------|---------------|
| A count, a sum, an average | A date (`MAX(order_date)`, or any value named for a moment) |
| Arithmetic | A label, a flag (`BOOL_OR`, a `CASE` of constants such as 1 and 0) |
| A difference between two moments | `STRING_AGG`, a part of a date, a rank, a JSON field, a constant |
| The least or greatest of an amount | A column declared as a date, a text, a boolean or a `VARIANT` |

### How a pair's kind is decided

**Measure.** Two amounts whose values are made of a source column in common, or two amounts a
business term binds, that count something else: a filter, a value column or a formula tells them
apart. One of the two must be made of no table the other's is not. Two amounts of different tables
that share only a column of a lookup table, such as an emission factor, are not one measure.

**Segment.** One measure over two segments: each side keeps values of a column the other leaves out.

**Grain.** One measure at two grains, or two measures that differ only in one of these:

- an outer join;
- a key counted;
- a filter on a side's own grouping column, which drops whole groups;
- a formula that is the same unless a value is NULL.

**Name.** Any other pair shares only a name.

Filters and their route:

- A `HAVING` that tests no aggregate keeps the rows the same `WHERE` keeps, so the two are no
  difference.
- Only a filter on a column's own route back to source changes what it counts.
- A value that reads no source column, such as `COUNT(*)` or a constant, has its own query's rows, so
  every filter of that query is on its route.

### How likely conflicts are chosen

Real conflicts are rare among the pairs a name links, and most pairs that look alike differ on
purpose, by grain or segment. A measure conflict is likely (`confident`) when the two columns have
one name (or a business term's synonyms), their values are made of the same columns, and one of
these holds:

- a predicate only one side has keeps some of the rows it adds up: a condition in its formula, or a
  filter in front of an aggregate. A filter in front of no aggregate only drops rows and changes no
  value;
- one value adds a column at the same grain, or at a roll-up of it.

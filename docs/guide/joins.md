# Joins found in the data

`konstruct joins` proposes the joins a warehouse's data supports. Use it on a warehouse with few
relationships in code or tests, such as one with no dbt project and no declared foreign keys. For
each pair of columns that could join, Konstruct measures how much of one column's distinct values
the other holds (an inclusion dependency) and which columns look like keys. It reports each column
whose values sit inside a key's, with its evidence.

```console
$ konstruct joins
Joins found in the data (duckdb shop.duckdb): 9 columns read, 14 pairs of a kind that can join, 9 compared
  orders.customer_id = customers.id  many-to-one  high  new
      100% of the 347 distinct values of customer_id are in customers.id (exact)
      id has 400 distinct values in 400 rows and is unique; customer_id has 2,000 rows
      86.8% of the key values are referred to
      2 other keys hold every value too
  payments.order_id = orders.id  many-to-one  high  new
      ...
```

Each proposal gives:

- the containment: the share of the referring column's distinct values found in the key;
- the cardinality (`many-to-one`, `one-to-one` or `probably one-to-one`);
- a confidence (`high`, `medium` or `low`, see [Confidence](#confidence));
- its status against the graph (`known`, `new` or `contradicts`, see
  [Compare with the graph](#compare-with-the-graph)).

## Options

| Option | Meaning |
|---|---|
| `--warehouse W` | A DuckDB file or `postgresql://` URL; by default the one the build read, or the project's seeds alone |
| `--rows N` | Read at most N rows of a table (1,000,000); `0` for all |
| `--timeout S` | Run a statement for at most S seconds (30) |
| `--budget S` | Spend at most S seconds reading in all (600) |
| `--min-containment F` | The least share of distinct values found in a key (0.95) |
| `--min-confidence C` | `low`, `medium` or `high` (medium) |
| `--sketch-size K` | Hashes kept per column (2048) |
| `--no-names` | Score from the data alone |
| `--status S` | Only `new`, `known` or `contradicts` |
| `-n N` | The best N |
| `--json` | The result as JSON: `joins`, `contradicted`, `counts`, `stats`, `notes` and `options` |

The command exits 2 for an option out of range, and 3 when there is no warehouse and no seed file to
read, or no table could be read.

## What is read

Nothing in a build reads data. This command does, and reads values only: `select` statements that
name a table's columns, with a row limit. It never writes and never runs a model's SQL.

### Where values come from

- **The warehouse:** the DuckDB file or Postgres database the build read, or the one `--warehouse`
  names (a DuckDB file or a `postgresql://` URL).
- **dbt seeds:** the CSV files of seeds that the warehouse does not hold. The core opens each under
  the same rules as the other files a project ships: a regular file inside the project, under no
  link, read up to the row limit.

### Which tables

- Only base tables are read. A view is a model's SQL, so it is left out.
- A table the graph does not know is left out.
- A DuckDB file copied under another name matches the graph's tables by schema and table.

### Safety and limits

- DuckDB is attached read-only, on a connection that cannot reach files or load extensions.
- Each Postgres read runs in a read-only transaction.
- Each statement has a time limit (`--timeout`), and the reading as a whole has one (`--budget`).
  The tables left when the budget runs out are named in the notes. The CSV seed files count against
  the budget too.
- Each table is read by one statement per 64 columns, up to `--rows` rows, and only the columns the
  warehouse has.
- A table that cannot be read is named in the notes and left out: a statement or the whole table
  took longer than `--timeout`, or the role may not select from it.
- When no table can be read, or no table of a named warehouse is one the graph knows, the command
  exits 3 with the reason.

### Columns that are not compared

- Columns of floating point, boolean, date and time, binary, JSON and nested types.
- A column with no type whose values are of those kinds.

## How columns are compared

### The sketch of a column

- The core reads each column once into a sketch: the 2,048 smallest 64-bit hashes of its distinct
  values (`--sketch-size` changes the number), with its row and null counts and, when every value is
  an integer, their range.
- A value is compared as written. `7`, `+7`, ` 7 ` and `7.0` are one value, an integer and its text
  are one value, and `007` is another.
- A column with fewer distinct values than the sketch holds is kept whole, so its counts and its
  containment are exact.

### Which pairs are compared

A pair is compared only when it passes each test, in order:

1. Both columns hold the same kind of value: integers with integers, text with text.
2. The referenced column is a key, which here means nearly unique: its distinct values are at least
   98% of its rows. A column read whole with 985 distinct values in 1,000 rows qualifies. A sketched
   one qualifies to within twice the error of its estimate.
3. The referring column has at least two distinct values, and no more than the key has.
4. Their integer ranges meet.
5. A look at 32 hashes does not already show most of the column missing.

This leaves a few hundred full comparisons for a warehouse of hundreds of columns.

### Containment and its interval

- The share of the referring column's distinct values found in the key is estimated from the hashes
  below the smaller of the two sketches' largest hashes. Both sketches are complete there, and a
  value's hash is uniform, so those values are a uniform sample of the referring column's distinct
  values.
- The result is `containment` with a 95% interval (`low` and `high`, Wilson's) and the `sample` it
  rests on.
- When both columns were kept whole, the interval has no width and `exact` is true.
- The distinct counts of a column that exceeds the sketch are estimates, with a relative standard
  error of about `1/sqrt(k-2)`: 2.2% for 2,048 hashes.

### Coverage and cardinality

The same arithmetic gives the `coverage` of the key (the share of its values the referring column
holds) and the cardinality:

| Cardinality | When |
|-------------|------|
| `many-to-one` | The referring column repeats values |
| `one-to-one` | Both columns were read whole and have no repeat |
| `probably one-to-one` | Both are only nearly unique; never above `medium` confidence |

A column is `unique` only when it was read whole and no value repeats. A sketched one is described
as nearly unique, with the share of its rows that are distinct.

## Confidence

Containment alone cannot tell a foreign key from numbers that happen to nest: a surrogate key that
counts from 1 to N holds every column of smaller integers. So a proposal's `confidence` (`high`,
`medium` or `low`) comes from a `score` between 0 and 1, built from:

- the lower end of the containment interval;
- the strongest of three kinds of evidence:
  - how surprising the containment is if the referring values were scattered over the key's range
    (a sparse key or a text key makes it surprising; a dense integer range makes it none);
  - how much of the key the referring column fills (a foreign key usually refers to much of its
    key);
  - whether the names agree (`customer_id` with `customers.id`, `o_custkey` with `c_custkey`).
    `--no-names` turns this off, so the data alone decides;
- how many distinct values it rests on;
- the rivals: when other keys hold every value of a column too, the best proposal keeps most of its
  score and the others half. `alternatives` counts them.

Two demotions halve the score:

- a referring column in the key's own table whose name agrees with the key's less than a name of a
  reference does. Such a column is usually a measure that happens to fall in the key's range. This
  applies with `--no-names` too;
- when names are used, a column with no name agreement whose name is that of a measure (an amount,
  total, price, count, rate and the like).

Other rules:

- By default only `medium` and above are shown. `--min-confidence low` shows the rest, and
  `stats.below_confidence` counts what was left out.
- A key that was read only in part (a table over the row limit) lowers the score and is marked
  `key_truncated`.
- A column whose own lineage meets the key's, as a staging model's columns meet their source's,
  holds the same values by construction and is not proposed.
- A column with a single distinct value, or a key with one row, cannot be judged.
- A key much larger than the sketch, referred to by few distinct values, may have no hash low enough
  to judge them. Raise `--sketch-size`.

## Compare with the graph

`status` says how the proposal stands with the relationships the build derived:

| Status | Meaning |
|---|---|
| `known` | A relationship already joins these two columns, as a dbt `relationships` test, a join or an ontology pack states it |
| `new` | The graph has no relationship between them |
| `contradicts` | The graph declares the reverse: the other column refers to this one |

`contradicted` lists the other direction of disagreement: a declared relationship whose referring
values the key does not hold, with the share found.

A `new` proposal is evidence. It does not enter `ontology.yml`. `konstruct verify` checks a
relationship over whole tables.

## Other interfaces

| Interface | |
|---|---|
| MCP `joins` | `min_containment`, `min_confidence`, `status` and `limit`. It reads the warehouse the build read, never one the agent names |
| Python | `Project.joins(warehouse=None, rows=1_000_000, timeout=30.0, budget=600.0, min_containment=0.95, sketch_size=2048, names=True, min_confidence='medium')` returns `Joins` with `joins`, `contradicted`, `stats` and `notes` |

Timings, and the agreement with declared foreign keys on public schemas, are in
[Performance](../performance.md#joins-found-in-the-data).

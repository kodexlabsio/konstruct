# Joins Found in the Data

`konstruct joins` proposes the joins the data supports. A warehouse with no dbt project and no declared foreign keys has few relationships to read from code or tests; the values of its columns say more. For every pair of columns that could join, Konstruct measures how much of one column's distinct values another holds (an inclusion dependency), which columns look like keys, and reports the pairs where a column's values sit inside a key's, each with its evidence.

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

## What is read

Reading values is opt-in: nothing in a build reads data, and this command does. It reads values only, with `select` statements that name a table's columns and a row limit, never a write and never a model's SQL:

- from the DuckDB file or Postgres database the build read, or the one `--warehouse` names (a DuckDB file or a `postgresql://` URL). DuckDB is opened read-only and a Postgres session is set read-only, each statement with a time limit (`--timeout`, 30 seconds by default). Each table is read by one statement per 64 columns, up to `--rows` rows (1,000,000 by default; `0` reads them all);
- from the CSV files of dbt seeds that the warehouse does not hold, which the core opens itself under the same rules as the other files a project ships: a regular file inside the project under no link, read up to the row limit.

Columns of floating point, boolean, date and time, binary, JSON and nested types are not compared. A table that cannot be read (it is not in the warehouse yet, or the statement timed out) is named in the notes and left out.

## How columns are compared

The core reads each column once into a sketch: the 2,048 smallest 64-bit hashes of its distinct values (`--sketch-size` changes the number), with its row and null counts and, when every value is an integer, their range. A value is compared as written: `7`, `+7`, ` 7 ` and `7.0` are one value, an integer and its text are one value, and `007` is another. A column with fewer distinct values than the sketch holds is kept whole, so its counts and its containment are exact.

A pair is compared only when it passes, in order: the same kind of value (integers with integers, text with text); the referenced column is a key (its rows are distinct values, to within the error of the estimate); the referring column has at least two distinct values and no more than the key has; their integer ranges meet; and a look at 32 hashes does not already show most of the column missing. This leaves a few hundred full comparisons for a warehouse of hundreds of columns.

For a pair, the share of the referring column's distinct values found in the key is estimated from the hashes below the smaller of the two sketches' largest hashes, where both are complete and a value's hash is uniform, so those values are a uniform sample of the referring column's distinct values. The result is `containment` with a 95% interval (`low` and `high`, Wilson's) and the `sample` it rests on. The interval has no width, and `exact` is true, when both columns were kept whole. The distinct counts of a column that exceeds the sketch are estimates with a relative standard error of about `1/sqrt(k-2)`, which is 2.2% for 2,048 hashes.

The same arithmetic gives the `coverage` of the key (the share of its values the referring column holds) and the cardinality: `many-to-one` where the referring column repeats values, `one-to-one` where both columns are unique.

## Confidence

Containment alone cannot tell a foreign key from numbers that happen to nest: a surrogate key that counts from 1 to N holds every column of smaller integers. A proposal's `confidence` (`high`, `medium` or `low`) comes from a `score` between 0 and 1 built from:

- the lower end of the containment interval;
- the stronger of three kinds of evidence: how surprising the containment is if the referring values were scattered over the key's range (a sparse key or a text key makes it surprising; a dense integer range makes it none), how much of the key the referring column fills (a foreign key usually refers to much of its key), and whether the names agree (`customer_id` with `customers.id`, `o_custkey` with `c_custkey`; `--no-names` turns this off, so the data alone decides);
- how many distinct values it rests on;
- the rivals: when other keys hold every value of a column too, the best proposal keeps most of its score and the others half, and `alternatives` counts them.

By default only `medium` and above are shown; `--min-confidence low` shows the rest, and `stats.below_confidence` counts what was left out. A key that was read only in part (a table over the row limit) lowers the score and is marked `key_truncated`. A column whose own lineage meets the key's, as a staging model's columns meet their source's, holds the same values by construction and is not proposed.

## How each proposal compares with the graph

`status` says how the proposal stands with the relationships the build derived:

| Status | Meaning |
|---|---|
| `known` | A relationship already joins these two columns, as a dbt `relationships` test, a join or an ontology pack states it |
| `new` | The graph has no relationship between them |
| `contradicts` | The graph declares the reverse: the other column refers to this one |

`contradicted` lists the other direction of disagreement: a declared relationship whose referring values the key does not hold, with the share found. A `new` proposal is evidence, not a declaration: it does not enter `ontology.yml`, and `konstruct verify` checks a relationship over whole tables.

## Options

| Option | Meaning |
|---|---|
| `--warehouse W` | A DuckDB file or `postgresql://` URL; by default the one the build read, or the project's seeds alone |
| `--rows N` | Read at most N rows of a table; `0` for all |
| `--timeout S` | Run a statement for at most S seconds |
| `--min-containment F` | The least share of distinct values found in a key (0.95) |
| `--min-confidence C` | `low`, `medium` or `high` (medium) |
| `--sketch-size K` | Hashes kept per column (2048) |
| `--no-names` | Score from the data alone |
| `--status S` | Only `new`, `known` or `contradicts` |
| `-n N` | The best N |
| `--json` | The result as JSON: `joins`, `contradicted`, `counts`, `stats`, `notes` and `options` |

A column with a single distinct value, or a key with one row, cannot be judged. A key much larger than the sketch, referred to by few distinct values, may have no hash low enough to judge them; raise `--sketch-size`.

## Interfaces

| Interface | |
|---|---|
| `konstruct joins` | As above; exits 3 when there is no warehouse and no seed file to read |
| MCP `joins` | `min_containment`, `min_confidence`, `status` and `limit`; reads the warehouse the build read, never one the agent names |
| Python | `Project.joins(warehouse=None, rows=1_000_000, timeout=30.0, min_containment=0.95, sketch_size=2048, names=True, min_confidence='medium')` returns `Joins` with `joins`, `contradicted`, `stats` and `notes` |

Timings and the agreement with declared foreign keys on public schemas are in [Performance](../performance.md#joins-found-in-the-data).

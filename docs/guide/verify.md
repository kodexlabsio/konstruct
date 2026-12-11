# Check the lineage against the data

Konstruct reads lineage from SQL without running it. `konstruct verify` runs the project's SQL on real
data, read-only, to check those claims: that each column depends on the columns the lineage names,
that the ontology's keys and relationships hold, and that the totals the SQL implies add up. The same
command also answers questions that need data: which rows make up a value, whether the dbt tests
would catch a bug, and what a change does to the numbers.

```bash
konstruct verify
```

It writes `VERIFY.md` and `verify.json` to `konstruct-out/` and marks each confirmed edge in the graph.

## What verify can check

| Command | The question it answers |
|---------|-------------------------|
| `konstruct verify` | Does each column depend on the columns the lineage names? Do the ontology's keys and relationships hold? See [Check the column lineage](#check-the-column-lineage) |
| `konstruct verify --mutate` | Would the dbt tests notice a bug in a model? See [Mutation testing](#mutation-testing) |
| `konstruct verify --why COLUMN --where KEY=VALUE` | Which source rows make up one value? See [The rows behind a value](#the-rows-behind-a-value) |
| `konstruct verify --conflicts` | Do two definitions of one idea give different numbers? See [Conflicts on the data](#conflicts-on-the-data) |
| `konstruct verify --effect --since REF` | What did each commit's change of definition do on today's data? See [The effect of a definition change](#the-effect-of-a-definition-change) |
| `konstruct verify --effect --base REF` | What does a pull request do to the numbers? See [The effect of a pull request](#the-effect-of-a-pull-request) |
| `konstruct verify --laws` | Do the totals and row counts the SQL implies hold on the data? See [Data laws](#data-laws) |

## Where it runs

`verify` runs in a DuckDB file, a Postgres database, or a sample of Snowflake, BigQuery, Databricks or
Trino (see [Check on a remote warehouse](#check-on-a-remote-warehouse)). It finds the warehouse the
build used, or `--warehouse` names one.

The warehouse is read and never written:

- A model runs only when its SQL is a single query that reads. A model with a second statement, a
  data-changing CTE, `SELECT INTO` or DDL is skipped, with the reason.
- On DuckDB, every statement is checked the same way before it runs, so no statement can detach the
  warehouse, which is attached read-only, and attach it again to write.
- On Postgres, each statement stops after five minutes.

## Check the column lineage

`konstruct verify` tests each claimed column edge by perturbation: it changes one input column at a
time and watches which output columns change, the idea behind perturbation-based provenance. For
every dbt model and SQL-built table it copies the
model's inputs, perturbs one input column, reruns the model's SQL on the copy and records what moved.

### How a column is perturbed

Each input column, and each field of a struct column, is changed in three ways:

- shifted: `x * a + b` for numbers, a suffix on strings, days added to dates;
- set to NULL;
- shuffled between rows with a seeded permutation.

The seed is recorded, so a run can be repeated exactly. On a remote sample this holds only as long as
the warehouse returns the same rows.

### How a change is detected

- An output column changes when its multiset of values changes.
- When values only moved between rows (a `ROW_NUMBER()` ordered by the input still yields 1 to n), the
  column is compared paired with the columns claimed not to depend on that input.
- When a column identifies rows, rows are matched across runs, so a change is seen even when the
  perturbation also adds or removes rows.

### What each result means

| Result | Meaning |
|--------|---------|
| Confirmed | A claimed edge whose output changed |
| Not exercised | A claimed edge that no perturbation moved on this data. It may still be genuine but masked, as with the second argument of a `COALESCE` whose first argument is never null |
| Via joins and filters | An influence the graph did not claim as a column edge, but did record as a join or filter reference |
| Unexplained | An influence the graph did not record at all: a gap in the static analysis |

A missing edge in the graph shows as unexplained. An edge the graph claims but the SQL does not have
shows as not exercised. A missing filter reference shows as an unexplained change in the row count.

### Options

| Option | Effect |
|--------|--------|
| `-m/--model NAME` | Check only this model. Repeat it for more |
| `--seed N` | The random seed (default 1729) |
| `--rows N` | Rows copied from each input (default 10,000) |
| `--warehouse WAREHOUSE` | A DuckDB file, a `postgresql://` URL, or `snowflake`, `bigquery`, `databricks` or `trino` for the configured connection, sampled |
| `--strict` | Exit with status 1 when any influence is unexplained |
| `--no-ontology` | Leave out the check of the ontology's keys and relationships |

### How accurate the lineage is

Results with seed 1729:

| Project | Models | Claimed column edges | Confirmed | Influences via joins and filters | Unexplained |
|---------|--------|----------------------|-----------|----------------------------------|-------------|
| `examples/jaffle_shop` | 7 | 40 | 40 (100%) | 39 | 0 |
| dbt Labs' jaffle-shop (pinned commit) | 13 | 87 | 87 (100%) | 61 | 0 |
| `examples/jaffle_shop` on Postgres (built with dbt-postgres) | 6 | 35 | 35 (100%) | not counted | 0 |
| 300 generated queries on generated data (differential test) | 300 | not counted | not counted | not counted | 0 |

The readers beneath the lineage give the same answers as the tools they read:

- **dbt rendered without dbt:** on jaffle-shop, the lineage from Konstruct's own Jinja rendering (used
  when there is no compiled SQL, and by `diff`) is identical to the lineage from dbt's compiled SQL:
  113 of 113 column edges and 9 of 9 join and filter references.
- **Airflow:** the static parser reports the same DAGs, tasks and dependencies as Airflow's own DagBag
  on every fixture DAG, including TaskGroups, TaskFlow and every dependency syntax.
- **Dagster:** the static parser gives the same asset keys, dependencies, dbt selection and job
  selections as Dagster's own asset graph for the fixture definitions; the same op handles and
  op-to-op dependencies as Dagster's job graph, nested graphs and aliases included; and the same
  sensor and schedule targets.

## Keys and relationships

The same run checks the [ontology](ontology.md) against the data. A key is confirmed when its values
are unique and never null over the whole table. A relationship is confirmed when every value of the
referring column is found in the key it refers to.

```text
$ konstruct verify
...
Ontology: 6 of 6 keys confirmed, 0 failed, 0 not checked; 2 of 2 relationships confirmed, 0 failed, 0 not checked.
```

A confirmed key or relationship becomes `verified` in `ontology.yml`, `konstruct ontology` and the
`entity`, `metric` and `relate` results. One that fails keeps the confidence its tests and joins give
it, is marked `check failed`, and carries what verify found in its evidence.

### What the check covers

- A relationship is confirmed only when the key it refers to is confirmed too, so its cardinality
  holds as well.
- The queries only read, in a read-only transaction on Postgres.
- A null in the referring column refers to nothing, and does not count against the relationship.
- A claimed one-to-one is checked for repeated values in the referring column as well. When that
  column repeats, the relationship is many-to-one, and is verified as many-to-one when every value is
  found. When verify cannot check it, the evidence says the one-to-one is declared, not verified.
- With `-m`, only the keys and relationships whose tables are all among the named models are checked.
  Nothing outside them is read, and what earlier runs found of the others is kept.
- A key or relationship is not checked on a remote warehouse (a sample can miss a repeated value or
  the row a value refers to), on an empty table, or where the warehouse cannot compare the two
  columns' types. The report says which and why.
- `verify.json` lists every check under `keys` and `links`. `graph.json` records the confirmed and
  failed ones under `meta.integrity`, which the ontology reads.

### Cost

The checks read each table whole. On a table of 1,000,000 orders that refers to 100,000 customers,
checking the two keys and the relationship takes 0.12 s on DuckDB and 0.38 s on Postgres. On
10,000,000 orders it takes 0.96 s and 5.4 s. The command that measures this is
`uv run python .kodex/scripts/integrity_benchmark.py 1000000`, with `--postgres URL` for Postgres.
`verify.json` records each run's time as `ontology_seconds`.

## Check on a remote warehouse

`konstruct verify --warehouse snowflake` (or `bigquery`, `databricks`, `trino`) checks the models on a
sample. It uses the warehouse connection in `konstruct.toml` or the dbt profile. A remote warehouse is
read only when it is named this way, and a connection named by the repository's own files needs the
project to be trusted (see
[Trusting a Project's Connections](../reference/configuration.md#trusting-a-projects-connections)).

How the sample is read:

- Each input is read once, up to `--rows` rows.
- A BigQuery table is read through its table listing, which is not billed as a query.
- A BigQuery view or external table, and a Snowflake, Databricks or Trino relation, is read with
  `SELECT * ... LIMIT`, which runs on the warehouse. A BigQuery view or external table is billed as a
  query, and Snowflake and Databricks resume a suspended warehouse.
- The sample is copied into an in-memory DuckDB database, in types that hold its values exactly
  (structured values as JSON). Every model that reads the input uses the same copy.
- Each model's SQL is translated to DuckDB and perturbed there. Nothing is written to the warehouse.

What a sample changes:

- Without an order, the warehouse may return different rows on another run, so a remote run repeats
  exactly only when the warehouse returns the same rows.
- Inputs sampled separately may no longer join. A model that returns no rows on its sample is
  reported as skipped; raise `--rows` to keep more.
- A model whose SQL does not translate to DuckDB, or uses a function DuckDB does not have, is skipped
  with the error.
- The report names the warehouse with `(sampled)`.

## Mutation testing

Mutation testing checks the tests. `konstruct verify --mutate` makes small changes to each dbt model's
compiled SQL, of the kind a real bug makes, and checks whether the model's dbt tests notice. A test
suite that passes says little until it is known to fail when a model is wrong.

```bash
konstruct verify --mutate
```

The run writes `MUTATION.md` and `mutation.json` to `konstruct-out/`. Survivors, the changes no test
caught, are listed with the most downstream reach first, since those would break the most.

### The changes it makes

Each change is called a mutant. The kinds, with their `--operators` names:

| Kind | Example |
|------|---------|
| `aggregate` | `SUM` to `MAX`, `COUNT(DISTINCT x)` to `COUNT(x)` and back |
| `filter` | a `WHERE` or `HAVING` condition dropped or negated |
| `join_condition` | a join condition dropped or negated |
| `join_type` | an inner join made a left join and back |
| `boundary` | a comparison boundary moved (`>` to `>=`) |
| `comparison` | a comparison flipped (`=` to `<>`, `<` to `>`) |
| `date` | a date literal moved a day later |
| `coalesce` | a `COALESCE` removed |
| `case` | a `CASE` branch or default dropped |

Up to `--max-mutants` mutants are drawn per model with `--seed`, from each kind in turn, so a run
repeats exactly.

### How a mutant is tested

- Each mutant runs in the same read-only engines as `verify`, on up to `--rows` rows of each input.
- Every dbt data test that reads the model, compiled from `manifest.json`, then runs against the
  mutant's output.
- The model's dbt unit tests run too, each on its own given rows, comparing its expected rows as dbt
  does.
- A model's SQL, and each test's, runs only when it is a single query that reads.

### Verdicts

| Verdict | Meaning |
|---------|---------|
| Killed | A test failed on the mutant |
| Survived | The mutant's output differs from the original's, and every test passes |
| Equivalent | The mutant is the same query as the original in canonical form, so no test could kill it |
| Not distinguishable on this data | The query differs, but its output on the sample is the same: a gap in the sample, not in the tests |
| Invalid | The mutant does not run, or does not give the same rows twice |

The score is killed over killed plus survived, per model and per output column. Equivalent,
indistinguishable and invalid mutants are left out of it.

- A test that already fails on the original model is reported and not used.
- A model none of whose tests can run is skipped, with a reminder to run `dbt compile`.
- A model with no tests at all scores 0%.

### Suggested tests

For each survivor, Konstruct suggests a test that passes on the original output and fails on the
mutant's, as YAML to add to the column's or the model's `data_tests`:

- one of `not_null`, `unique`, `accepted_values`, `relationships` (to a key from the derived ontology
  or the column's lineage) or `dbt_utils.expression_is_true`;
- where none of those works, a dbt unit test built from the fewest sample rows on which the two
  outputs disagree.

No suggestion quotes a value of a sensitive column (see [Sensitive Data and Erasure](sensitivity.md)).
Such a column gets only `not_null` and `unique`, and a model that reads one gets no unit test.

### Options

| Option | Effect |
|--------|--------|
| `--max-mutants N` | The most mutants run per model (default 30) |
| `--operators LIST` | The kinds of mutant, comma-separated (default: all) |
| `--seed N` | The seed mutants are drawn with (default 1729) |
| `--rows N` | Rows of each input (default 1,000 with `--mutate`) |
| `--no-suggest` | Leave out the suggested tests |
| `--markdown FILE` | Also write the report to `FILE` |
| `--json` | Print the result as JSON |

## The rows behind a value

Column lineage says which columns a value is computed from. `konstruct verify --why` says which rows:
every source row that contributes to one value, with its share, and every related source row that a
filter or a join left out, with the reason.

```bash
konstruct verify --why customer_ltv.lifetime_value --where customer_id=3
```

`--where` names output columns of the column's model and the values that pick one row. Repeat it for
a key of several columns. The model's SQL is composed down to source tables, with every model it reads
inlined, and run read-only in the same engines as `verify`.

### Shares

| Aggregate | Share of each row |
|-----------|-------------------|
| `SUM` | its addend |
| `COUNT` | one each, none for a null |
| `AVG` | its addend, and the count |
| `MIN`, `MAX` | the row that won, marked `*` |
| `MEDIAN`, `DISTINCT` aggregates, others | not decomposable: each input value is listed |

Where the value is the aggregate itself, the shares are checked against the value the model computes.

### Rows left out

A related row is one the key reaches directly or through a join equality. Each related row that was
removed on the way is listed with the model and the condition that removed it:

- a `WHERE`, `QUALIFY` or `HAVING` condition;
- a `DISTINCT ON`;
- a join that found no match.

A join written as a `WHERE` equality between two tables is treated as a join.

### Details

- Each source is copied for the key alone, up to `--rows` rows (default 1,000,000). The key's value is
  followed through plain columns, group keys and join equalities to the source's own column.
- A source the key does not reach exactly is copied whole, with a note. That happens through a window
  not partitioned by the key, a `LIMIT`, an aggregate over other keys, a key that is not a plain
  column, or a subquery inside an expression.
- `-n/--limit` caps each table listed (default 50 rows), and `--json` prints the result.
- A value of a sensitive column (see [Sensitive Data and Erasure](sensitivity.md)) is shown as
  `<masked: personal>` in each source row. Every share is masked when any column the value is computed
  from is sensitive, and the value itself when the column asked about is. `masked` names what was
  masked.
- A `UNION`, a recursive CTE, `ROLLUP`, `CUBE` or `GROUPING SETS`, a `SEMI` or `ANTI` join, or a window
  over grouped rows on the way is refused.
- Rows read only by a subquery inside an expression (`IN`, `EXISTS`, a scalar subquery) are not traced.

## Conflicts on the data

[`konstruct conflicts`](conflicts.md) says how two columns that compute one idea differ in their SQL.
`konstruct verify --conflicts` shows what that difference does to the numbers: it runs both columns of
each measure conflict on the same rows and reports where they disagree.

```text
$ konstruct verify --conflicts
Conflicting definitions on the data

1 conflicting pair run on jaffle_shop.duckdb: 1 disagrees on the data, 0 agree, 0 not run.

Order amount
  finance_orders.order_value  vs  orders.amount
    finance_orders.order_value and orders.amount differ: 6 rows of order_id only in orders.amount; totals 1,585 and 1,672, 87 apart (5.5% of the first)
    - filter only in finance_orders.order_value: WHERE NOT stg_orders.status IN ('returned', 'return_pending')
    - join only in finance_orders.order_value: JOIN ON stg_payments.order_id = stg_orders.order_id
    - join only in orders.amount: LEFT JOIN ON stg_orders.order_id = stg_payments.order_id
    order_id  finance_orders.order_value  orders.amount
    23                            no row           23.0
    8                             no row           23.0
    52                            no row           15.0
    18                            no row           13.0
    1                             no row           10.0
    next  konstruct verify --why finance_orders.order_value --where order_id=23
```

The row that differs most comes with the `verify --why` command for it. Where only one side has the
row, the command runs on the side without it, and lists the source rows and the filter or join that
left it out.

A pair that differs in its SQL but agrees on these rows is reported as agreeing, with the number of
keys and the total. On this data the difference does not matter, though it may on other data.

### Options

| Option | Effect |
|--------|--------|
| `--all` | Also run the pairs that share only a name |
| `-n/--limit N` | Run the first N pairs, in the order `konstruct conflicts` ranks them (default 50) |
| `-m/--model NAME` | Only the pairs with a column of this model |
| `--rows N` | Rows copied from each source table (default 1,000,000) |
| `--strict` | Exit with status 1 when a pair disagrees |
| `--json` | Print the result as JSON |

The run writes `konstruct-out/conflict_data.json`, the same document `--json` prints. The
[findings a build ends with](building.md#read-the-findings) read it for a pair while its formulas
are unchanged. The values of a sensitive column (see [Sensitive Data and Erasure](sensitivity.md)) are
masked in the rows listed.

### How the two sides are run

- Each side's model is composed down to source tables, with every model it reads inlined, as `--why`
  composes one.
- Each source table is copied once, up to `--rows` rows, into the same engines as `verify`. Both sides
  read the same copies, so a difference comes from the two definitions alone.
- Nothing runs unless every model on the way is a single query that only reads. Nothing is written to
  the warehouse.
- A dbt model runs from its compiled SQL in `target/manifest.json`, and a table from the SQL file that
  builds it.
- A model read from its files, with no compiled manifest, is not run: the pair says to run
  `dbt compile` or `dbt build` first. The [findings a build ends with](building.md#read-the-findings)
  offer `verify --conflicts` only for a pair it can run.

### How rows are matched

- The two outputs are matched by one column that identifies the rows of both: a key of either relation
  in the [ontology](ontology.md), or else a column named like an identifier, present in both outputs,
  unique and never null in each.
- By that key, the run counts the keys whose values differ and the keys only one side has, gives both
  totals, and lists up to five rows that differ, the largest difference first. A row one side lacks
  counts as zero.
- Values compare as in `--effect`: 1 and 1.0 are one number, and NULL equals NULL.
- With no such column, as for a total per customer against one per order, only the row counts and the
  totals are compared, and the result says so (`unkeyed` in the JSON). Where the reason is that the
  column at the grain a metric was asked for is NULL on a row (MetricFlow groups the rows with none) or
  repeats, the result says that too.
- Totals are given only for amounts that add up over rows: a sum, a count, or an amount per row that is
  not an average, a ratio, a rate, a price, a minimum or a maximum.
- Two averages with no shared key are reported as *not comparable without a shared key*: `additive` is
  false in the JSON, and `agrees` is null.

### A metric of dbt's semantic layer

- Its side is the metric's formula over the rows of the model its semantic model reads. It is joined
  outer to the semantic models its filters read through an entity, as MetricFlow joins them, with its
  filters applied: `SELECT customer_id, SUM(orders.amount) ... WHERE orders.status = 'completed' GROUP BY customer_id`.
- It is computed at the other side's grain when the semantic model has that grain as an entity or a
  dimension, and matched by it.
- At another grain, the two grand totals are compared when both add up over rows. Otherwise the pair
  is not run, with the reason.
- The pair names the term (`term` in the JSON).
- A metric pair that is not a likely measure conflict joins the findings a build ends with only once a
  run has shown the two disagree on the data.

### Seeds

- A dbt seed the DuckDB warehouse does not hold is read from its CSV file, with the seed's `delimiter`
  and `column_types` from its dbt config, and the types DuckDB infers for the other columns.
- With no warehouse at all, the project's seeds alone are read. A project whose sources are seeds can
  be checked before `dbt seed` or `dbt build` has run.
- `verify --why` reads seeds the same way, so the command each pair ends with runs too. The result
  names what was read.
- A seed is read only from a regular file inside the project, of at most 256 MB, with no other hard
  link, reached without a symbolic link, and not through `.git` however it is spelled (`.git.`,
  `GIT~1`).
- A seed path that leaves the project, runs through a link, or names a FIFO or a device is left out
  without being opened.
- DuckDB may open no file but the warehouse before the warehouse is attached. The seed is copied to a
  private temporary folder and read there, so its name is never read as a pattern, and the run then
  reads no file at all.

## The effect of a definition change

`konstruct verify --effect --since REF` runs each changed model as it was before and after each commit
in the range, on today's data. It prints the release notes with the difference: the rows each version
returns, the sum of a changed column in each and, with a key, how many rows changed value (see
[The Effect on Today's Data](release-notes.md#the-effect-on-todays-data)).

| Option | Effect |
|--------|--------|
| `--since REF` | The commit, tag or date the changes start after (default: the latest tag) |
| `--until REF` | The commit, tag or date the changes end at (default `HEAD`) |
| `-m/--model NAME` | Only this model |
| `--rows N` | Rows copied from each source (default 1,000,000) |
| `--format text\|markdown\|json` | The output format |

## The effect of a pull request

`konstruct verify --effect --base REF` reviews the change from `REF` to the working tree, metric by
metric, as [`konstruct review`](reviewing-changes.md#review-what-a-change-means) does. It then works out what
each change of meaning does on the data: the rows and keys that change, the total before and after,
and one example row. It ranks the changes again with what the data shows.

```text
$ konstruct verify --effect --base main --seeds
Konstruct: Customer lifetime value now includes orders whose status is 'return_pending' or 'returned', against its approved definition; its total rises by 5.5%, from 1,585 to 1,672 AUD

Customer lifetime value no longer leaves out payments on orders whose status is 'return_pending' or 'returned'.

- Effect on the repository's sample data (dbt seeds, not production): the total rises from 1,585 to 1,672 AUD (+5.5%), and 6 of 100 customers get a new value. For example, customer 1 goes from 23 to 33.
- Sign-off needed: the approved definition (Priya Shah, Head of Finance, 30 Oct 2026) says "Returned orders, and orders waiting to be returned, are left out." This change alters what it computes since that approval, so Priya Shah needs to approve it again, or the definition must be updated.
- Shown on: Customer dashboard (owner: Analytics).
- The change: In models/customers.sql, the filter NOT orders.status IN ('return_pending', 'returned') was removed. The formula SUM(payments.amount / 100) is unchanged.
```

`--format markdown` prints the pull request comment, `--format json` the document, and
`--json-file FILE` keeps the JSON as well. `--comment`, `--gate` and `--summary-url` work as `review`
has them.

### Choose the data

| Option | The data it runs on |
|--------|---------------------|
| `--warehouse WAREHOUSE`, or none | The warehouse the build read, with the models upstream as the warehouse holds them now |
| `--seeds` | The project's own dbt seeds, with no connection |
| `--synthesise` | Data Konstruct makes from the SQL, with no data read at all (see [The smallest data that shows a change](#the-smallest-data-that-shows-a-change)) |

**On a warehouse**, each number is measured at the nearest model the change alters, run as it is at
the base and as it is now, on the same rows. An altered model further up its way is named as not
included, so the number is not cleared.

**On seeds**, Konstruct builds two DuckDB files in a private temporary directory, one for the base and
one for the working tree. Each holds the seeds, and the measured model with every dbt model on its way,
built from their files as they are on that side. The measured model is then compared in the two, so the
effect includes every change on the number's way. A model that cannot be built is named in the notes.

Limits on a seeds run:

- A seed is copied into the temporary directory before it is read, and only when it is a regular file
  inside the project, outside `.git`, with no symbolic link on its path.
- DuckDB may read that directory alone, with its settings locked, a memory limit, two threads, a cap on
  what it spills to disk past that memory, and a time limit.
- No further model is built once its database file passes 1 GB.
- At most `--rows` rows of a model are compared.

### The smallest data that shows a change

With `--synthesise`, no data is read at all: Konstruct makes its own. This works on any repository,
including a public one that ships no data and no seeds.

```text
$ konstruct verify --effect --base main --synthesise
Konstruct: Order amount is now the sum of the distinct values of ([amount] divided by 100), not the sum of ([amount] divided by 100), against its approved definition

...

Smallest data that shows each change (made by Konstruct from the SQL, no warehouse):

- orders: 1 column changes under DuckDB semantics; the rows and 8 columns cannot change under DuckDB semantics (proved)
  - amount changes under DuckDB semantics: with 3 rows (raw_orders: (id 1, user_id 1, order_date '2024-01-01', status 'a'); raw_payments: (id 1, order_id 1, payment_method 'a', amount 1), (id 2, order_id 1, payment_method 'a', amount 1)) the base gives 0.02 and the head gives 0.01 for order_id 1
  - cannot change under DuckDB semantics (proved): the rows, order_id, customer_id, order_date, status, credit_card_amount, coupon_amount, bank_transfer_amount, gift_card_amount
```

It looks at each column of each dbt model the change alters, and of each model a number is measured
at. A model is altered when its file changed, or when it calls a macro the change alters, directly or
through other macros, and so renders differently. The model's SQL at the base and at the head is
rendered by Konstruct's sandbox, each side with its own macros, and composed down to source tables,
with every model on its way inlined.

Each column then gets one of three verdicts:

| Verdict | Meaning |
|---------|---------|
| Cannot change (proved) | The two composed queries, cut down to the column and the model's key, are the same query in canonical form, or the same apart from the column's expression, which the formula identity test finds equal up to floating-point rounding (`a * 2 + 1` and `1 + 2 * a`) |
| Changes | Konstruct found small source rows on which the base and the head differ, and shows them with what each side gives |
| No difference found (not proved) | The search found no difference within its budget. The change may still alter the column on data the search did not try, or it may not |

Every verdict holds under DuckDB's semantics, and says so.

#### What is never proved

- No proof relies on a column's type, which only the warehouse knows (a seed file's first rows, or a
  type Konstruct guessed, may not be it). So a cast is never proved to change nothing.
- A column that divides is never proved where the project's dialect divides integers to an integer
  (Postgres, Redshift, T-SQL, Trino, SQLite), since the result depends on those types. There
  `amount / 100` and `amount / 100.0` differ on integer amounts, and are shown to.
- A query that fails on a database (a cast of text that does not parse, a scalar subquery that returns
  more than one row) gives no output there. So a change that makes a query fail where it did not, or
  the other way round, is not shown.

#### How the data is made

- Small source tables, up to three rows each, are made in an in-memory DuckDB.
- Values are drawn from the SQL's own constants and those on either side of a comparison, NULL, zero,
  negative numbers, empty strings, and text a safe cast or a parse may fail on.
- Join keys are drawn from so few values that rows match, fan out and find no match.
- The data keeps the project's `unique` and `not_null` tests, of a source column or of a model column
  that renames one, so no difference is shown that those tests rule out.
- Types come from the seed files where a source is a dbt seed (or a source read through `source()`
  that one seed of the same name loads). Otherwise they come from how the SQL uses each column and
  from its name, and are changed until both queries run.
- Both queries run on each database, and their outputs are compared by the model's key (a key of the
  derived ontology, else the outermost `GROUP BY`). The rows are compared where a key has rows at one
  side only or more rows at one; each column is compared where a key has rows at both.

#### How an example is found and shrunk

- The search is random with a fixed seed, so it gives the same examples every time.
- It tries up to 2,000 databases or 5 seconds per model.
- A database that shows a difference is cut down by emptying tables, dropping rows and making values
  simpler while the difference stays, within as long again.
- The example is run again on a fresh connection before it is shown.
- An example the time ran out on before it was cut down is shown as found, and says so.

#### How the queries run

- The queries run with DuckDB's semantics, translated from the project's dialect by sqlglot.
- Each division the dialect makes an integer division is written as DuckDB's `//`, which divides
  integers the same way. A division of what may be an interval keeps `/`, and a division by zero gives
  NULL where the dialect's does.
- Only the two composed queries, each one query that only reads, run on the tables. They have no access
  to files, URLs or extensions, a memory limit and no disk to spill to, one thread, and an output of
  at most 10,000 rows.
- A query still running 5 seconds after the model's time is up is stopped. The model is then named as
  not synthesised, or its unfinished columns as not proved.
- All the models of one review take at most 5 minutes. A model not reached by then is named as not
  reached.

#### The JSON

The JSON document holds the verdicts under `examples`, one model at a time:

- the model's `key`;
- each column's `status` (`unchanged`, `changes` or `unknown`) and `proof`;
- each column's `example`: the `tables` with their rows, the `key` of the output row, what the base and
  the head give (`before` and `after`), and whether it was cut down as far as it goes (`minimised`);
- the source tables made, with their types, and the databases searched.

The rows of a model are the column `(rows)`.

## Data laws

The shape of a model's SQL implies facts about its data. Where a model sums an amount through joins
that can neither repeat nor drop a row, the total of its output must equal the total of its input.
`konstruct verify --laws` reads each dbt model's compiled SQL and each SQL-built table, proposes the
laws that follow, and checks them against the data, read-only.

```text
$ konstruct verify --laws
Data laws checked against jaffle_shop.duckdb (tolerance 1e-09)
16 laws checked against jaffle_shop.duckdb: 15 held on every partition, 0 broken, 1 not checked.

  holds     COUNT(*) of orders = COUNT(*) of raw_orders, per day of orders.order_date  (69 of 69 days)
  holds     orders.amount is additive: it may be summed across rows
  holds     SUM(stg_payments.amount) = SUM(raw_payments.amount) / 100  (1 of 1 partitions)
  ...

Measures with no law (7)
  orders.amount                      a join that drops rows of stg_payments with no match in stg_orders, where no relationships and not_null tests cover order_id
  ...
```

The checked laws are written to `konstruct-out/laws.json`, which [the gate](#laws-in-the-gate) reads.

| Option | Effect |
|--------|--------|
| `--propose` | Only propose the laws: read no warehouse and write nothing, so the laws that were checked are never replaced |
| `--tolerance X` | How far a floating-point total may part from its source's, as a share of the day's sum of magnitudes (default 1e-9) |
| `--rows N` | Rows sampled for the additivity probes |
| `--strict` | Exit with status 1 when a law is broken |
| `--json` | Print the result; measures with no law are listed in `blocked` |

### The kinds of law

| Kind | What it says |
|------|--------------|
| Conservation | A total is kept from source to model: `SUM(daily_revenue.revenue) = SUM(raw.payments.amount) / 100` |
| Count | A model that maps its input one row to one row has as many rows as its input, and a `COUNT` column adds up to the rows it counts |
| Additivity | Whether a measure may be summed across rows (an amount), across entities but not across days (a balance), or not at all (an average or a distinct count) |

A conservation law carries the factor of a unit conversion and the filters the SQL applies, a
`CASE WHEN` inside a `SUM` included. It is followed across models for as long as each keeps the total.
The total of a `UNION ALL` is the sum of its branches, each followed back to its own source, and each
branch may sum or count in its own way.

### When a join keeps a total

A join keeps a total only where something proves it can neither repeat nor drop rows.

It cannot repeat rows when the side joined to has a key from one of these:

- a `unique` or `unique_combination_of_columns` test;
- a primary key the warehouse enforces, and from dbt only under an enforced contract. Snowflake,
  BigQuery, Redshift, Databricks, Spark, Hive, Trino, Athena, ClickHouse (whose primary key is a sort
  key) and T-SQL (SQL Server, Synapse and Fabric) do not enforce one;
- in the same SQL, a `GROUP BY`, `DISTINCT ON` or `QUALIFY ROW_NUMBER() ... = 1` on it.

It cannot drop rows, where unmatched rows would be dropped, when `relationships` and `not_null` tests
cover the key that must match.

A `FULL` or `RIGHT` join adds the far side's unmatched rows. Those leave a sum alone and add to a row
count, so such a join keeps sums and gives no row-count law.

### What gives no law

Each measure with no law is listed with the reason. A path gives no law when it has:

- any other join, or a filter on another relation;
- `DISTINCT`, `LIMIT`, `HAVING`, `QUALIFY`, `UNION`, `INTERSECT` or `EXCEPT`;
- a window function or a set-returning function;
- a rounding cast or an integer division;
- an incremental model, whose table keeps rows its input no longer has;
- only a test with a `where`, which proves nothing about the whole relation.

### How laws are checked

Totals:

- Totals are compared per day, of a date column the path carries from the source. With no such column
  there is one partition.
- Integer and decimal totals must agree exactly. A floating-point total may part from its source's by
  `--tolerance` times the day's sum of magnitudes.
- A law holds when it held on every day. A broken law gives the first days it did not hold on, and the
  model where the totals first part.
- Totals need whole tables, so on a sampled remote warehouse they are left unchecked, as is a law with
  no rows to compare.

Additivity:

- It is probed on a sample of the model's input, up to `--rows` rows, rerun through the model's SQL:
  every input row twice, one row twice, and the input split into two halves whose totals must add up.
- The probes can only show that a column is less additive than it looks. A column the SQL makes
  non-additive or semi-additive, and that the probes cannot fault, is left unchecked.
- A column of a model that keeps rows by comparing them with others (`DISTINCT`, `QUALIFY`, `LIMIT`,
  `OFFSET`, `HAVING` or a filter with a subquery) is left unchecked too.

### Laws in the gate

`konstruct gate` judges a change against the laws as they were recorded before it, without running
anything. A law that held on every day and that the change no longer gives fails the gate with
`data-law-broken`, naming the model. Changes that do this include a join on a key no test covers, a new
filter, another factor, a `SUM` become an `AVG`, a removed uniqueness test and a removed model.

To judge every pull request, run `konstruct verify --laws` on the main branch and commit
`konstruct-out/laws.json`. Where `konstruct-out/` is ignored, ignore `konstruct-out/*` instead and add
`!konstruct-out/laws.json`, so the file can be committed.

Where the laws come from:

- In a git repository, the laws are the `laws.json` committed at the base, and nothing else. A copy in
  the output directory does not stand in for it.
- Only with no git base to read is the output directory's `laws.json` used.
- The gate's result says where its laws came from, or that there were none and no data law was
  checked.

Only what the change touches is judged:

- Each step of a law records the files it follows from: its model's file (for a table, the SQL file
  that builds it), the files of the tests it relies on, and for a dbt model the files of the macros it
  calls, the YAML of its properties and of the sources it reads, `dbt_project.yml` and `packages.yml`.
- A step belongs to the change when the change alters one of those files. So a law broken on the base,
  by a change merged without recording the laws again, fails the change that broke it, and not every
  change after it.

When the gate runs without dbt, as an agent's gate and the hook do, the manifest is from before the
change:

- A dbt model whose file, or a macro it calls, is no longer what the manifest compiled is read from its
  files, rendered as `konstruct diff` renders it.
- A model whose file is gone is removed, unless a file of the same name moved elsewhere in the project,
  as dbt names a model by its file.
- A test the change's YAML no longer declares, on a model or a source's table, a package's included, no
  longer makes a join safe.

With dbt, a manifest that names a file no longer there, as after a model is deleted or moved, is
stale, so dbt regenerates it.

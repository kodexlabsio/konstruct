# How Much to Trust the Lineage

Static column lineage is a claim about SQL that is rarely checked. `konstruct verify` checks it against the data, using perturbation (the idea behind perturbation-based provenance): for every dbt model and SQL-built table in a DuckDB file, a Postgres database, or on a sample of Snowflake, BigQuery, Databricks or Trino, it copies the model's inputs, perturbs one input column at a time, reruns the model's SQL and records which output columns change.

- **Perturbations:** each input column, and each field of a struct column, is shifted (`x * a + b`, a suffix on strings, days added to dates), set to NULL, and shuffled between rows with a seeded permutation. The seed is recorded, so a run can be repeated exactly (on a remote sample, as long as the warehouse returns the same rows). The warehouse is read but never written: a model is run only when its SQL is a single query that reads, so a model with a second statement, a data-changing CTE, `SELECT INTO` or DDL is skipped with the reason; on DuckDB every statement is checked the same way before it runs, so none can detach the warehouse it attached read-only and attach it again to write; and on Postgres each statement stops after five minutes.
- **Detecting change:** an output column changes if its multiset of values changes; if values only moved between rows (a `ROW_NUMBER()` ordered by the input still yields 1..n), it is compared paired with the columns claimed not to depend on that input; and when a column identifies rows, rows are matched across runs, so changes are seen even when a perturbation also adds or removes rows.
- **Classification:** a claimed edge is *confirmed* when its output changed, or *not exercised* when no perturbation moved it on this data (genuine but masked, as with the second argument of a `COALESCE` whose first is never null). An observed influence the graph did not claim is either *via joins and filters* (the graph recorded it as a reference) or *unexplained*, a gap in the static analysis.

Results (seed 1729):

| Project | Models | Claimed column edges | Confirmed | Influences via joins and filters | Unexplained |
|---------|--------|----------------------|-----------|----------------------------------|-------------|
| `examples/jaffle_shop` | 7 | 40 | 40 (100%) | 39 | 0 |
| dbt Labs' jaffle-shop (pinned commit) | 13 | 87 | 87 (100%) | 61 | 0 |
| `examples/jaffle_shop` on Postgres (built with dbt-postgres) | 6 | 35 | 35 (100%) | not counted | 0 |
| 300 generated queries on generated data (differential test) | 300 | not counted | not counted | not counted | 0 |

The tests also make sure the verifier catches wrong lineage, not just confirms right lineage: a deleted edge is reported as unexplained, a fabricated edge as not exercised, and a deleted filter reference as an unexplained change in row count. Two further results:

- **Rendering dbt without dbt:** on jaffle-shop, lineage from konstruct's own Jinja rendering (used when there is no compiled SQL, and by `diff`) is identical to lineage from dbt's compiled SQL: 113 of 113 column edges and 9 of 9 join and filter references.
- **Airflow parsing:** the static parser reports exactly the same DAGs, tasks and dependencies as Airflow's own DagBag on every fixture DAG, including TaskGroups, TaskFlow and every dependency syntax.
- **Dagster parsing:** the static parser gives the same asset keys, dependencies, dbt selection and job selections as Dagster's own asset graph for the fixture definitions, the same op handles and op-to-op dependencies as Dagster's job graph (nested graphs and aliases included), and the same sensor and schedule targets.

## Keys and Relationships

The same run checks the [ontology](ontology.md) against the data. Each key of an entity is read over its whole table: it is confirmed when no value repeats and none is null. Each relationship is confirmed when every value of its referring column is found in the key it refers to, and that key is confirmed, so its cardinality holds as well. For one claimed one-to-one, the referring column is checked for repeated values too, apart: when it repeats, the relationship is many-to-one, and verified as that when every value is found, and when verify cannot check it, the evidence says that one-to-one is declared, not verified. The queries only read, in a read-only transaction on Postgres, and a value that is null refers to nothing, so it is not counted against a relationship. A confirmed key or relationship becomes `verified` in `ontology.yml`, `konstruct ontology` and the `entity`, `metric` and `relate` results; one that fails keeps the confidence its tests and joins give it and is marked `check failed`, with what verify found in its evidence:

```text
$ konstruct verify
...
Ontology: 6 of 6 keys confirmed, 0 failed, 0 not checked; 2 of 2 relationships confirmed, 0 failed, 0 not checked.
```

With `-m`, only the keys and relationships whose tables are all among the named models are checked, nothing outside them is read, and what earlier runs found of the others is kept. `--no-ontology` leaves the checks out. They read each table whole: on a table of 1,000,000 orders referring to 100,000 customers, checking the two keys and the relationship takes 0.12 s on DuckDB and 0.38 s on Postgres, and on 10,000,000 orders 0.96 s and 5.4 s (`uv run python .kodex/scripts/integrity_benchmark.py 1000000`, with `--postgres URL` for Postgres); `verify.json` gives the time each run took as `ontology_seconds`.

A key or relationship is not checked on a remote warehouse, whose sample can miss a repeated value or the row a value refers to, on an empty table, or where the warehouse cannot compare the two columns' types; the report says which and why. `verify.json` lists every check under `keys` and `links`, and `graph.json` records the confirmed and failed ones under `meta.integrity`, which the ontology reads.

## Mutation Testing

A test suite that passes says little until it is known to fail when a model is wrong. `konstruct verify --mutate` makes small changes to each dbt model's compiled SQL, of the kind a real bug makes, and checks whether the model's dbt tests notice:

- **Mutants:** an aggregate swapped (`SUM` to `MAX`, `COUNT(DISTINCT x)` to `COUNT(x)` and back), a `WHERE`, `HAVING` or join condition dropped or negated, an inner join made a left join and back, a comparison boundary moved (`>` to `>=`) or a comparison flipped (`=` to `<>`, `<` to `>`), a date literal moved a day later, a `COALESCE` removed, or a `CASE` branch or default dropped. Up to `--max-mutants` mutants (30 by default) are drawn per model with `--seed`, from each kind in turn, so a run repeats exactly; `--operators` chooses the kinds.
- **Running:** each mutant runs in the same read-only engines as `verify`, on up to `--rows` rows of each input (1000 by default), and then every dbt data test that reads the model, compiled from `manifest.json`, runs against the mutant's output. The model's dbt unit tests run too, each on its own given rows, comparing its expected rows as dbt does. A model's SQL, and each test's, runs only when it is a single query that reads.
- **Verdicts:** a mutant is *killed* when a test fails on it, and *survived* when its output differs from the original's but every test passes. It is *equivalent* when it is the same query as the original in canonical form, so no test could kill it, and *not distinguishable on this data* when its output is the same on the sample although the query differs: a gap in the sample rather than in the tests. A mutant that does not run, or does not give the same rows twice, is *invalid*.
- **Score:** killed over killed and survived, per model and per output column; the equivalent, indistinguishable and invalid mutants are left out. A test that already fails on the original is reported and not used, and a model none of whose tests can run is skipped, with a reminder to run `dbt compile`; a model with no tests at all scores 0%.
- **Suggestions:** for each survivor, a test that passes on the original output and fails on the mutant's: `not_null`, `unique`, `accepted_values`, `relationships` (to a key from the derived ontology or the column's lineage) or `dbt_utils.expression_is_true`, as YAML to add to the column's or the model's `data_tests`. Where none does, a dbt unit test built from the fewest sample rows on which the two disagree. No suggestion quotes a value of a sensitive column (see [Sensitive Data and Erasure](sensitivity.md)): such a column gets only `not_null` and `unique`, and a model that reads one gets no unit test. `--no-suggest` leaves them out.

The run writes `MUTATION.md` and `mutation.json` to `konstruct-out/`; `--markdown FILE` writes the report to another file as well, and `--json` prints the result. Survivors are listed with the most downstream reach first, since those are the changes that would break the most.

## The Rows Behind a Value

Column lineage says which columns a value is computed from; `konstruct verify --why` says which rows. `konstruct verify --why customer_ltv.lifetime_value --where customer_id=3` lists every source row that contributes to that one value, with its share, and every related source row that a filter or a join left out, with the reason:

- **The value:** `--where` names output columns of the column's model and the values that pick one row (repeat it for a key of several columns). The model's SQL is composed down to source tables, every model it reads inlined, and run read-only in the same engines as `verify`.
- **Shares:** exact for `SUM` (each addend), `COUNT` (one each, none for a null), `AVG` (each addend and the count) and `MIN` and `MAX` (the row that won, marked `*`). `MEDIAN`, `DISTINCT` aggregates and other aggregates are not decomposable, so each input value is listed instead. Where the value is the aggregate itself, the shares are checked against the value the model computes.
- **Rows left out:** a related row, one the key reaches directly or through a join equality, that a `WHERE`, `QUALIFY` or `HAVING` condition, a `DISTINCT ON`, or a join that found no match removed on the way, each with the model and the condition. A join written as a `WHERE` equality between two tables is treated as the join it is.
- **Reading only the key:** each source is copied for the key alone, the key's value followed through plain columns, group keys and join equalities to the source's own column, up to `--rows` rows (a million by default). A source the key does not reach exactly, through a window not partitioned by it, a `LIMIT`, an aggregate over other keys, a key that is not a plain column or a subquery inside an expression, is copied whole, with a note.

`-n/--limit` caps each table (50 rows by default), and `--json` prints the result. The value of a sensitive column (see [Sensitive Data and Erasure](sensitivity.md)) is shown as `<masked: personal>` in each source row; so is every share when any column the value is computed from is sensitive, and the value itself when the column asked about is; `masked` names what was masked. A `UNION`, a recursive CTE, `ROLLUP`, `CUBE` or `GROUPING SETS`, a `SEMI` or `ANTI` join, or a window over grouped rows on the way is refused rather than guessed at. Rows read only by a subquery inside an expression (`IN`, `EXISTS`, a scalar subquery) are not traced.

## The Effect of a Definition Change

`konstruct verify --effect --since REF` runs each changed model as it was before and after each commit in the range on today's data, and prints the release notes with the difference: the rows each version returns, the sum of a changed column in each and, with a key, how many rows changed value (see [The Effect on Today's Data](release-notes.md#the-effect-on-todays-data)). `--until`, `-m/--model`, `--rows` and `--format markdown` or `json` apply.

## Conflicts on the Data

[`konstruct conflicts`](conflicts.md) says how two columns that compute one idea differ in their SQL. `konstruct verify --conflicts` says what that does to the numbers: it runs both columns of each measure conflict on the same rows and reports where they disagree. `--all` runs the pairs that share only a name too.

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

- **The same rows:** each side's model is composed down to source tables, every model it reads inlined, as `--why` composes one, and each source table is copied once, up to `--rows` rows (a million by default), into the same engines as `verify`. Both sides read the same copies, so a difference is the two definitions' alone. Nothing runs unless every model on the way is a single query that only reads, and nothing is written to the warehouse.
- **What can run:** a dbt model runs from its compiled SQL in `target/manifest.json`, and a table from the SQL file that builds it. A model read from its files, with no compiled manifest, is not run: the pair says to run `dbt compile` or `dbt build` first. The [findings a build ends with](../getting-started.md#first-findings) offer `verify --conflicts` only for a pair it can run.
- **Seeds:** a dbt seed the DuckDB warehouse does not hold is read from its CSV file, with the seed's `delimiter` and `column_types` from its dbt config and the types DuckDB infers for the other columns, and with no warehouse at all the project's seeds alone are read. A project whose sources are seeds is checked before `dbt seed` or `dbt build` has run; `verify --why` reads seeds the same way, so the command each pair ends with runs too. The result names what was read. A seed is read only from a regular file inside the project, of at most 256 MB, with no other hard link, reached without a symbolic link and not through `.git` however it is spelled (`.git.`, `GIT~1`); a seed path that leaves the project, runs through a link, or names a FIFO or a device, is left out without being opened. DuckDB may open no file but the warehouse from before the warehouse is attached. The file is copied to a private temporary folder and read there, so its name is never read as a pattern, and the run then reads no file at all.
- **Matching rows:** the two outputs are matched by one column that identifies the rows of both: a key of either relation in the [ontology](ontology.md), or else a column named like an identifier, present in both outputs, unique and never null in each. By that key the run counts the keys whose values differ and the keys only one side has, gives both totals, and lists up to five rows that differ, the largest difference first, a row one side lacks counting as zero. Values compare as in `--effect`: 1 and 1.0 are one number, and NULL equals NULL. With no such column, as for a total per customer against one per order, only the row counts and the totals are compared, and the result says so, with why the grain a metric was asked for at matches no rows where that is the reason: its column is NULL on a row, as MetricFlow groups the rows with none, or repeats (`unkeyed` in the JSON). Totals are given only for amounts that add up over rows: a sum, a count, or an amount per row that is not an average, a ratio, a rate, a price, a minimum or a maximum. Two averages with no shared key are reported as *not comparable without a shared key* (`additive` is false in the JSON, and `agrees` is null).
- **A metric of dbt's semantic layer:** its side is the metric's formula over the rows of the model its semantic model reads, joined outer to the semantic models its filters read through an entity, as MetricFlow joins them, with its filters (`SELECT customer_id, SUM(orders.amount) ... WHERE orders.status = 'completed' GROUP BY customer_id`), at the other side's grain when the semantic model has it as an entity or a dimension, and matched by it; at another grain, the two grand totals are compared when both add up over rows, and otherwise the pair is not run, with the reason. The pair names the term (`term` in the JSON). A metric pair that is not a likely measure conflict is one of the findings a build ends with only once a run has shown the two disagree on the data.
- **Agreement:** a pair that differs in its SQL but not on these rows is reported as agreeing, with the number of keys and the total: on this data the difference does not matter, though it may on other data.
- **The next step:** the row that differs most comes with the `verify --why` command for it, on the side without the row where only one side has it, which lists the source rows and the filter or join that left it out.

Pairs are run in the order `konstruct conflicts` ranks them; `-n/--limit` takes the first N (50 by default) and `-m/--model` only the pairs with a column of that model. The values of a sensitive column (see [Sensitive Data and Erasure](sensitivity.md)) are masked in the rows listed. The run writes `konstruct-out/conflict_data.json`, which the [findings a build ends with](../getting-started.md#first-findings) read for that pair while its formulas are unchanged; `--json` prints the same document, and `--strict` exits with status 1 when a pair disagrees.

## The Effect of a Pull Request

`konstruct verify --effect --base REF` reviews the change from `REF` to the working tree as [`konstruct review`](github-action.md#what-the-comment-shows) does, metric by metric, and works out what each change of meaning does on the data: the rows and keys that change, the total before and after, and one example row, then ranks the changes again with what the data shows. `--format markdown` prints the pull request comment, `--format json` the document, and `--json-file FILE` keeps the JSON as well.

With `--seeds`, it runs on the project's own dbt seeds, so no connection is needed. It builds two DuckDB files in a private temporary directory, one for the base and one for the working tree, each with the seeds and the measured model with every dbt model on its way, from their files as they are on that side, and compares the measured model in the two: the effect includes every change on the number's way. A seed is copied into that directory before it is read, and only when it is a regular file inside the project, outside `.git`, with no symbolic link on its path; DuckDB may then read that directory alone, with its settings locked, a memory limit, two threads, a cap on what it spills to disk past that memory, and a time limit; no further model is built once its database file passes 1 GB, and at most `--rows` rows of a model are compared. A model that cannot be built so is named in the notes.

With `--warehouse`, or the warehouse the build read, the models upstream are as the warehouse holds them now: each number is measured at the nearest model the change alters, run as it is at the base and as it is now on the same rows, and an altered model further up its way is named as not included, so the number is not cleared.

```text
$ konstruct verify --effect --base main --seeds
Konstruct: Customer lifetime value now includes orders whose status is 'return_pending' or 'returned', against its approved definition; its total rises by 5.5%, from 1,585 to 1,672 AUD

Customer lifetime value no longer leaves out payments on orders whose status is 'return_pending' or 'returned'.

- Effect on the repository's sample data (dbt seeds, not production): the total rises from 1,585 to 1,672 AUD (+5.5%), and 6 of 100 customers get a new value. For example, customer 1 goes from 23 to 33.
- Sign-off needed: the approved definition (Priya Shah, Head of Finance, 30 Oct 2026) says "Returned orders, and orders waiting to be returned, are left out." This change alters what it computes since that approval, so Priya Shah needs to approve it again, or the definition must be updated.
- Shown on: Customer dashboard (owner: Analytics).
- The change: In models/customers.sql, the filter NOT orders.status IN ('return_pending', 'returned') was removed. The formula SUM(payments.amount / 100) is unchanged.
```

### The Smallest Data That Shows a Change

With `--synthesise`, no data is read at all: Konstruct makes its own, so the effect of a pull request can be worked out on any repository, including a public one that ships no data and no seeds. For each column of each dbt model the change alters (its file changed, or it calls a macro the change alters, directly or through other macros, and so renders differently), and of each model a number is measured at, the model's SQL at the base and at the head is rendered by Konstruct's sandbox, each side with its own macros, and composed down to source tables, every model on its way inlined. Each column then gets one of three verdicts:

- **Cannot change (proved):** the two composed queries, cut down to the column and the model's key, are the same query once put in canonical form, or the same but for the column's expression, which the formula identity test finds the same up to floating-point rounding (`a * 2 + 1` and `1 + 2 * a`). No proof relies on a column's type, which only the warehouse knows (a seed file's first rows, or a type Konstruct guessed, may not be it), so a cast is never proved to change nothing. A column that divides where the project's dialect divides integers to an integer (Postgres, Redshift, T-SQL, Trino, SQLite) is never proved either, since the result depends on those types: there `amount / 100` and `amount / 100.0` differ on integer amounts, as they are shown to.
- **Changes:** the smallest source rows found on which the base and the head differ, with what each side gives. Small source tables (up to three rows each) are made in an in-memory DuckDB with values drawn from the SQL's own constants and those on either side of a comparison, NULL, zero, negative numbers, empty strings, text a safe cast or a parse may fail on, and join keys drawn from so few values that rows match, fan out and find no match. Both queries run on each, and their outputs are compared by the model's key (a key of the derived ontology, else the outermost `GROUP BY`): the rows, where a key has rows at one side only or more rows at one, and each column, where a key has rows at both. The search is random with a fixed seed, so it gives the same examples every time, within 2,000 databases or 5 seconds a model. A database that shows a difference is cut down by emptying tables, dropping rows and making values simpler while the difference stays, within as long again, and is run again on a fresh connection before it is shown; an example the time ran out on before it was cut down is shown as found, and says so.
- **No difference found (not proved):** the search found none within its budget. The change may still alter the column on data the search did not try, or it may not; nothing more is claimed.

Every verdict holds under DuckDB's semantics, and says so. A query that fails on a database (a cast of text that does not parse, a scalar subquery that returns more than one row) gives no output there, so a change that makes a query fail where it did not, or the other way round, is not shown.

The data keeps the project's `unique` and `not_null` tests, of a source column or of a model column that renames one, so no difference is shown that those tests rule out. Types come from the seed files where a source is a dbt seed (or a source read through `source()` that one seed of the same name loads), else from how the SQL uses each column and from its name, and are changed until both queries run. The queries run with DuckDB's semantics, translated from the project's dialect by sqlglot, each division the dialect makes an integer division written as DuckDB's `//`, which divides integers the same way (a division of what may be an interval keeps `/`, and one by zero gives NULL where the dialect's does). The tables are made by Konstruct, and only the two composed queries, each one query that only reads, run on them, with no access to files, URLs or extensions, a memory limit and no disk to spill to, one thread, and an output of at most 10,000 rows; a query still running 5 seconds after the model's time is up is stopped, and the model is named as not synthesised or its unfinished columns as not proved. All the models of one review take at most 5 minutes; a model not reached by then is named as not reached.

```text
$ konstruct verify --effect --base main --synthesise
Konstruct: Order amount is now the sum of the distinct values of ([amount] divided by 100), not the sum of ([amount] divided by 100), against its approved definition

...

Smallest data that shows each change (made by Konstruct from the SQL, no warehouse):

- orders: 1 column changes under DuckDB semantics; the rows and 8 columns cannot change under DuckDB semantics (proved)
  - amount changes under DuckDB semantics: with 3 rows (raw_orders: (id 1, user_id 1, order_date '2024-01-01', status 'a'); raw_payments: (id 1, order_id 1, payment_method 'a', amount 1), (id 2, order_id 1, payment_method 'a', amount 1)) the base gives 0.02 and the head gives 0.01 for order_id 1
  - cannot change under DuckDB semantics (proved): the rows, order_id, customer_id, order_date, status, credit_card_amount, coupon_amount, bank_transfer_amount, gift_card_amount
```

The JSON document holds the verdicts under `examples`, a model at a time: its `key`, each column's `status` (`unchanged`, `changes` or `unknown`), `proof`, and `example` (the `tables` with their rows, the `key` of the output row, what the base and the head give `before` and `after`, and whether it was cut down as far as it goes, `minimised`), the source tables made with their types, and the databases searched. The rows are the column `(rows)`.

## Data Laws

Column lineage says which columns a value comes from; the shape of each model's SQL says more. Where a model sums an amount through joins that can neither repeat nor drop a row, the total of its output must equal the total of its input. `konstruct verify --laws` reads each dbt model's compiled SQL and each SQL-built table, proposes the laws that follow, and checks them against the data, read-only:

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

There are three kinds of law:

- **Conservation:** `SUM(daily_revenue.revenue) = SUM(raw.payments.amount) / 100`, with the factor of a unit conversion and the filters the SQL applies (a `CASE WHEN` inside a `SUM` included), followed across models for as long as each keeps the total. The total of a `UNION ALL` is the sum of its branches, each followed back to its own source, and each branch may sum or count in its own way.
- **Count:** a model that maps its input one row to one row has as many rows as its input, and a `COUNT` column adds up to the rows it counts.
- **Additivity:** whether a measure may be summed across rows (an amount), across entities but not across days (a balance), or not at all (an average or a distinct count).

A join keeps a total only where something proves it can neither repeat nor drop rows: a key on the side joined to, from a `unique` or `unique_combination_of_columns` test, a primary key the warehouse enforces (not on Snowflake, BigQuery, Redshift, Databricks, Spark, Hive, Trino, Athena, ClickHouse (whose primary key is a sort key) or T-SQL (SQL Server, Synapse and Fabric, taken together), and from dbt only under an enforced contract), or in the same SQL a `GROUP BY`, `DISTINCT ON` or `QUALIFY ROW_NUMBER() ... = 1` on it; and, where unmatched rows would be dropped, `relationships` and `not_null` tests on the key that must match. A `FULL` or `RIGHT` join adds the far side's unmatched rows, which leave a sum alone and add to a row count, so it keeps sums and refuses row counts. A test with a `where` proves nothing about the whole relation, so it gives no law, and neither does an incremental model, whose table keeps rows its input no longer has. A path with any other join, a filter on another relation, `DISTINCT`, `LIMIT`, `HAVING`, `QUALIFY`, `UNION`, `INTERSECT` or `EXCEPT`, a window function, a set-returning function, a rounding cast or an integer division gives no law either; each measure with none is listed with the reason, and `--json` lists them in `blocked`.

- **Totals:** compared per day, of a date column the path carries from the source (one partition when there is none). Integer and decimal totals must agree exactly; a floating-point total may part from its source's by `--tolerance` (1e-9 by default) times the day's sum of magnitudes. A law holds when it held on every day, and a broken law gives the first days it did not hold on and the model where the totals first part. Totals need whole tables, so on a sampled remote warehouse they are left unchecked, as is a law with no rows to compare.
- **Additivity:** probed on a sample of the model's input (up to `--rows` rows), rerun through the model's SQL: every input row twice, one row twice, and the input split into two halves whose totals must add up. The probes can show only that a column is less additive than it looks, so a column the SQL makes non-additive or semi-additive, and that the probes cannot fault, is left unchecked, as is a column of a model that keeps rows by comparing them with others (`DISTINCT`, `QUALIFY`, `LIMIT`, `OFFSET`, `HAVING` or a filter with a subquery).

The checked laws are written to `konstruct-out/laws.json`. `--propose` only proposes the laws, reading no warehouse and writing nothing, so it never replaces the laws that were checked. `--strict` exits with status 1 when a law is broken.

### Laws in the Gate

`konstruct gate` judges a change against the laws as they were recorded before it: a law that held on every day and that the change no longer gives (a join on a key no test covers, a new filter, another factor, a `SUM` become an `AVG`, a removed uniqueness test, a removed model) fails the gate with `data-law-broken`, naming the model, without running anything. In a git repository the laws are the `laws.json` committed at the base, and nothing else: a copy in the output directory does not stand in for it. Only with no git base to read at is the output directory's `laws.json` used. The gate's result says where its laws came from, or that there were none and no data law was checked. To judge every pull request, run `konstruct verify --laws` on the main branch and commit `konstruct-out/laws.json`; where `konstruct-out/` is ignored, ignore `konstruct-out/*` instead and add `!konstruct-out/laws.json`, so the file can be committed.

Only what the change touches is judged. Each step of a law records the files it follows from: its model's file (for a table, the SQL file that builds it), the files of the tests it relies on, and for a dbt model the files of the macros it calls, the YAML of its properties and of the sources it reads, `dbt_project.yml` and `packages.yml`. A step is the change's when the change alters one of them, so a law broken on the base, by a change merged without recording the laws again, fails the change that broke it, not every change after it.

When the gate runs without dbt, as an agent's gate and the hook do, the manifest is from before the change. A dbt model whose file, or a macro it calls, is no longer what the manifest compiled is read from its files, rendered as `konstruct diff` renders it; a model whose file is gone is removed, unless a file of the same name moved elsewhere in the project, as dbt names a model by its file; and a test the change's YAML no longer declares, on a model or a source's table, a package's included, no longer makes a join safe. With dbt, a manifest that names a file no longer there, as after a model is deleted or moved, is stale, so dbt regenerates it.

## Remote Warehouses

`konstruct verify --warehouse snowflake` (or `bigquery`, `databricks`, `trino`) checks the models on a sample, using the warehouse connection in `konstruct.toml` or the dbt profile; a connection the repository's own files name needs the project to be trusted (see [Trusting a Project's Connections](../reference/configuration.md#trusting-a-projects-connections)). A remote warehouse is read only when it is named this way. For each input the run reads up to `--rows` rows once: a BigQuery table through its table listing, which is not billed as a query, and a BigQuery view or external table, a Snowflake, Databricks or Trino relation with `SELECT * ... LIMIT`, which runs on the warehouse (a BigQuery view or external table is billed as a query, and Snowflake and Databricks resume a suspended warehouse). The sample is copied into an in-memory DuckDB database in types that hold its values exactly (structured values as JSON), every model that reads the input uses the same copy, and each model's SQL is translated to DuckDB and perturbed there. Nothing is written to the warehouse.

A sample is not the whole table, and without an order the warehouse may return different rows on another run, so a remote run repeats exactly only when the warehouse returns the same rows. Inputs sampled separately may no longer join, and a model that returns no rows on its sample is reported as skipped; raise `--rows` to keep more. A model whose SQL does not translate to DuckDB, or uses a function DuckDB does not have, is skipped with the error. The report names the warehouse with `(sampled)`.

Each result is a test in the suite (`test_verify`, `test_realworld`, `test_airflow_parity`, `test_dagster`), so CI checks them on every change.

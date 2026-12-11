# Limitations

What Konstruct does not read, or reads only in part, grouped by area. Each gap Konstruct meets in a
build is listed under Warnings in `REPORT.md`.

## Lineage from SQL

- Lineage is static. SQL built at run time, Python models, stored procedures and the insides of
  UDFs are not followed.
- `SELECT *` over a relation whose columns Konstruct cannot learn (no warehouse, no catalog) still
  gets lineage for the columns the query goes on to use.
  - Where the star's columns are the output's, the build warns. The columns passed straight through
    are only those other queries were seen to read, so the relation it writes is taken to have
    columns not listed too.
  - Where the output names each of its columns, as a staging model's `select * from source` CTE
    followed by a list of renamed columns does, there is no warning. The relation's columns are
    known, so a `SELECT *` over it expands.
- An unqualified column in a scope that reads one relation whose columns Konstruct cannot learn, or
  knows only in part, is taken to be that relation's column, as SQL looks a name up in the innermost
  scope first.
- In a subquery, where such a name could be an outer query's column, the build warns, naming the
  column, whenever a relation of the outer query has or may have that name. Qualify a subquery's
  references to the outer query (`o.id`, not `id`) to trace them to the outer relation.
- A query's readings of one relation are numbered by what the query says of each.
  - Of six or more readings said exactly the same of, at most 120 numberings are compared. Those
    still tied are numbered in the order the query names them, so writing them in another order can
    read as a change.
  - Adding a column that tells two readings apart, such as `MAX(a.amount)` in a symmetric self-join,
    can renumber them, and so reads as a change to the join too.
- Conditions are compared as written, apart from the order of their operands. One written another
  way that means the same, such as `NOT a >= b` for `a < b`, or a `BETWEEN` for two comparisons,
  reads as a change.
- A CTE the query defines but never reads still has its conditions listed, and its relations count
  as read, so adding or removing one reads as a change.
- A column whose rows the query makes itself, from a table function (`range`, `generate_series`),
  `VALUES` or `UNNEST`, has no source. So `explain` lists no sources for a formula composed from it,
  and `conflicts` finds none shared through it.
- A table function's column is named in formulas and conditions by the call that makes its rows,
  `"range(0, 3)".x`, with a number for each reading of the same call (`"range(0, 3)#2".x`), so the
  columns of two such calls are not taken for one. A column of `VALUES` or an `UNNEST` is named by
  its column alone.
- A scalar subquery in a select list (`(select max(d) from t) as last_date`) is kept in the column's
  formula as written, with its columns named as the query names them. `explain` does not compose
  through it and lists no sources for it.
- Map keys are read at run time, so `attrs['colour']` on a map traces to the `attrs` column, and not
  to a key.
- A positional `UNNEST ... AS t(a, b)` over rows, without field names, traces to the list column.
- A statement that reads one relation more than 16,384 times, through CTEs referenced more than once
  (each CTE joined to itself doubles the readings of what it reads), gets no column lineage for any
  of its columns.
  - The build warns that it reads that relation so many times.
  - `konstruct diff` and `konstruct review` name the model or SQL file as not read, never as
    unchanged.
  - The cost doubles with each level: on a four-core cloud machine 8,192 readings take 3.3 s and
    190 MB, and 16,384 take 7 s and 300 MB (`tests/test_sql.py` builds the statement).
- Identifiers are matched case-insensitively. Two relations whose names differ only by case are
  treated as one.
- With several repositories, `SELECT *` over a relation another repository builds is not expanded,
  since each repository's SQL is analysed on its own. Name the columns, or let the warehouse supply
  them, to get their lineage.

## Files read by path

- A column of files read by a path that is not a literal has no source. That covers
  `read_parquet(getvariable('path'))`, a parameter, or a path computed when the query runs. A dbt
  `var()` or Jinja that the SQL has already rendered is a literal.
- Files read from a Snowflake stage (`@stage/path`), whose columns are positional (`$1`), are not a
  relation, and have no column lineage.
- The columns of files read by a path are read from the files only for Parquet and CSV files that
  git tracks in the repository.
  - A build where git cannot list the files reads none, and warns.
  - A symbolic link and the files of a submodule are not read.
  - JSON files, and files elsewhere, have the columns the queries read.
- Reads of one path with other options (a header, a delimiter, names, a partition key, the file's
  name) share one node. Its columns are those of the read that leaves them the file's.
- Paths are matched whatever their case, as relation names are.

## dbt and Jinja

- Jinja that dbt has not compiled is rendered by Konstruct. Without compiled SQL, macros that query
  the warehouse while compiling (`run_query`, an introspective `dbt_utils.get_column_values`) render
  as empty results, so models that depend on them may differ from dbt's compiled SQL.
- Without a manifest, a dbt model's dependencies are the models its `ref()` calls name as written.
  Where the project's override of `ref` sends a name on to another model (`ref('old')` to
  `ref('new')`), the SQL and column lineage read the model the override chose. The model the call
  names, when there is one, is also listed as feeding it.
- Konstruct's Jinja renderer reads no file but the macros of the project and its packages (files
  inside the project, and not links out of it), runs no query and reaches no environment.
- The renderer does not implement the `random` filter, since a random value has no place in lineage.
- Integers beyond 128 bits are an error in the renderer, where Python has none.
- A macro file whose top level fails is skipped as a whole.
- `target` is the same for every model, and one model cannot change it.
  - Its `name` is `[dbt] target` in `konstruct.toml`, else `DBT_TARGET`, else the `target` of the
    project's profile (a target written as a template is not read), else `prod`, as the models the
    business reads are built.
  - Its `schema` and `database` are empty.
- A render stops when it nests more than 200 levels, builds a string or list larger than 16 MB
  (64 MB in all), or takes more than 5 million steps (100 million for all the models of a build).
  Whenever Jinja cannot be rendered, the model is read from its raw SQL as it is.

## Airflow and Dagster

- Airflow parsing covers the common ways of writing DAGs. Task ids or SQL built in loops or from
  runtime values, dynamic task mapping over computed lists, and DAG factories are skipped with a
  warning.
- dbt selections by `--selector`, `state:`, `result:` and `source_status:` in Airflow tasks are not
  resolved.
- Dagster ops compose statically only. A graph body built in a loop is counted once, with a warning.
- Ops created by factories are not seen.
- Sensors that choose a job at run time (`RunRequest(job_name=...)` without `job=`) are not linked.
- Dagster op inputs and outputs are not tracked as data. Lineage comes from the SQL an op runs.

## Spark

- Spark code is read for the SQL it runs and the DataFrames it writes, on an object named like a
  session (`spark`, `session`). `sqlContext.sql(...)` and `SparkSession.builder.getOrCreate().sql(...)`
  are not read.
- A DataFrame is followed through the operations listed in the [Spark guide](../guide/inputs-spark.md#dataframe-code).
  `pivot`, `unpivot`, `mapInPandas`, RDD code, `createDataFrame` and `spark.range` are not.
- A table or path built at run time is reported and skipped.
- A Python UDF's body is not read, so its column depends on the columns it is given.
- A `withColumn` or rename on a DataFrame whose columns are not known moves the column to the end.
  - So `union`, `unionAll`, `intersect`, `subtract` and `toDF` over it, or over a join or a temporary
    view made of it, which match by position, are reported and skipped.
  - A table written from it is reported, as what reads that table by position in another file is not
    followed.
- `unionByName` is read only where both sides' columns are known.
- A column of one DataFrame used in another's `select` is read only through a join that names both.
- `insertInto` and a Delta `merge` give the tables and no column lineage.
- `MERGE INTO` gives the table it writes but not its column lineage.
- A list or dict changed in place, a name declared `global` or `nonlocal`, and a name that a loop's
  `break` or `continue` makes differ are not followed.
- These are reported and skipped: a chain of more than 200 transformations, a value of more than
  1 MB, more than 5,000 temporary views or 8 MB of them in one file, and a statement that reads views
  to more than 1 MB.
- SQL held in a class attribute counts as built at run time.

## BI tools

- Looker explores and joins, references to another view's fields, Liquid and `@{constants}` in SQL,
  native derived tables (`explore_source`) and persistent derived tables that read other views are
  not followed.
- A Looker derived table's fields are tied to the view, and not to its columns.
- Power BI is read from TMDL only, not from `.pbix` files or a published dataset.
- A Power BI table whose partition is a native query, or that merges several tables, reads those
  tables as a whole, not column by column.
- Power BI M steps that rename or add columns, relationships, calculation groups and row-level
  security are not followed.
- A Power BI partition whose M builds its table name from parameters has no warehouse table.

## Alteryx and Informatica

- Alteryx is read from the workflow XML only, not from Alteryx Server or the Gallery.
- Python, R, Run Command and the Alteryx tools not listed in the [Alteryx](../guide/alteryx.md)
  guide are opaque.
- A Cross Tab's columns named by data values are one column.
- An Alteryx macro whose file is not in the repository is opaque.
- Alteryx formulas use the functions the guide lists. Any other function stays a function of the
  fields it names.
- Informatica PowerCenter is read from exported repository XML only, not from a live repository.
- A connected or unconnected lookup is read as SQL would read it. A lookup source with several rows
  for a key gives all of them, where PowerCenter picks the first or last match.
- A variable port that reads itself or one listed after it is row dependent and keeps lineage only.
- A `FIRST` or `LAST` aggregate keeps lineage and no formula.
- Transformations the [Informatica PowerCenter](../guide/informatica.md) guide does not list (Java, Custom,
  Stored Procedure) are opaque.
- Parameter files are not read: `$$PARAMETER` stays a parameter.
- A session's own SQL query, source filter, user defined join or target table name is not read, and
  is a warning.

## Loaders

- Airbyte keeps no lineage in the warehouse. Without its connection's configuration (Octavia, an API
  export or Terraform), Airbyte tables get a sync task but no source system, and there is no column
  lineage from a raw table to the final one.
- An Airbyte stream with mappers gets table lineage only.
- Fivetran lineage needs the Platform Connector to land in the same warehouse as the tables it
  describes, or its Terraform schema configuration.
- Loader configuration is read for the names it spells out. These give no tables: a dlt pipeline's
  data built at run time, a Meltano `select`, Sling stream or DMS selection with wildcards, a
  Lakeflow `schema` object, a Terraform value from a variable or another module, and SQL a loader
  runs.
- Loader columns are linked only by name, so a column a loader renames on the way is not linked.
- Hevo, Datastream, Openflow, Matillion, Rivery, Polytomic, PeerDB, Segment, RudderStack, Snowplow,
  Census and Hightouch tables are recognised in the warehouse with a sync task, but get no source
  system or column lineage.
- In the warehouse, DMS is recognised only by its control tables.
- Lakeflow Connect, Portable, Supermetrics, Windsor.ai and Azure Data Factory are recognised in the
  warehouse only when a dbt source names them as its `loader:`. DMS and Lakeflow Connect tables are
  also read from their configuration files.

## Warehouses and verify

- A dbt-trino profile is read for the `none`, `ldap` and `jwt` methods. For other methods, set the
  Trino connection in `konstruct.toml`.
- `verify` runs against a DuckDB file, a Postgres database (in a transaction that is rolled back),
  or a sample of Snowflake, BigQuery, Databricks or Trino copied into DuckDB.
- On a sample, models whose SQL DuckDB cannot run are skipped.
- On a sample, models that unnest or index into a nested column (an array or record) are skipped,
  since a sample keeps such columns as JSON.
- `verify` does not support Iceberg catalogues.
- `verify` perturbs columns one at a time, so influences that need two inputs to change together are
  not observed.
- A Trino sample keeps timestamps to the microsecond, and a timestamp with a time zone as an instant,
  without the zone's name.

## Synthesised data

These apply to `verify --effect --synthesise`:

- It runs the composed queries with DuckDB's semantics, translated from the project's dialect by
  sqlglot. Where the warehouse behaves otherwise, a difference only the warehouse shows is not
  found. Examples are BigQuery's timestamp casts, which refuse text without seconds that DuckDB's
  accept, and ClickHouse functions and user-defined functions DuckDB does not have.
- A model whose SQL DuckDB cannot run is named as not synthesised.
- A source column holding JSON or nested data is made as plain values, so a change that reads inside
  it is seldom shown.
- A column it neither proves unchanged nor finds an example for is not shown to be unchanged.
- A query that fails on a database (a failing cast, a scalar subquery with more than one row) gives
  no output there. So a change that only makes a query fail, or stop failing, is not shown.
- A column that divides, where the project's dialect divides integers to an integer, is never proved
  unchanged.
- SQL of such a dialect run in DuckDB (by `--synthesise`, or on a sample of a remote warehouse) keeps
  DuckDB's `/` for a division of what may be an interval, such as the difference of two columns or
  an aggregate of one. It also keeps it for every division of a query DuckDB refuses to divide with
  `//` (one of an interval column). Where the values are integers, it gives a fraction where the
  dialect gives an integer.
- A model whose macros are called through a package's dispatch is found only when its own file, or a
  macro it calls by name, changes.

## History and change review

- `history` renders old versions of a dbt model with today's macros and the current manifest. So a
  change made only in a macro is not listed, and a ref to a model renamed since is noted as a formula
  it could not work out.
- The SQL inside a DAG task (not a SQL file it runs) has no history.
- `diff` reads dbt YAML for tests, descriptions, sources and exposures, but not for other
  configuration (materialisation, contracts, meta).
- `diff` counts a removed column as still read wherever a downstream model's SQL names it. So it can
  call a change breaking that would not break the model, for example:
  - a CTE that selects the column but that nothing reads;
  - a select-list alias of the same name that a later item, the `GROUP BY` or `QUALIFY` uses;
  - a `RENAME` in a star (DuckDB passes over a name it cannot find).

## Search and the ontology

- `query` ranks by words. It finds `customer_lifetime_value` from "lifetime value" but not from "how
  much a customer is worth". The agent is expected to follow up with `search` or `describe`.
- The ontology names entities from their key columns and relations by convention (`customer_id`,
  `stg_customers.id`, `stg_stripe__payments.id`). A term of kind `entity` names one that convention
  gets wrong.
- A relationship from an entity to itself, such as a customer's referrer, is not recorded.
- A relationship's evidence lists every test and join between columns of the same names.

## Checks

- `conform` compares a metric with an approved definition's required filters and with other
  implementations of the same concept. A `definitions.yml` term states no formula, so a metric that
  reads a term's column and nothing else the term states is `unbound`.
- `conform` leaves these `unbound`, without comparing them: a metric built on other metrics or on
  facts that read other facts, a metric that aggregates a parent table's column at its own table's
  grain, a metric that is non-additive by a dimension, a Databricks metric view whose `source` is a
  query, a field over a join nested below another join, and window measures.
- In `conform`, a required filter is held when `check-sql`'s rules show it on the rows the metric
  reads, by resolved column and reading. A filter on another table's column of the same name does
  not count.
- In `conform`, only the parts of a view-level filter (a Databricks metric view's `filter`) and of a
  metric's own `FILTER (WHERE ...)` or `CASE WHEN ... THEN x END` conditions are matched to a required
  filter by what they compute, with table names ignored.
- `check-sql` compares a measure with a term only when the output is named for the term or one of
  its synonyms. An unnamed `SELECT sum(order_total) / 100` is not compared with revenue, so name each
  output for what it computes.
- `check-sql` knows a column holds cents only from the project: every column that divides it by a
  constant divides it by 100 (or 1000), and either the column or a copy is named for minor units, or
  a term with `unit: currency` is computed from the divided column.
- A threshold on a column in cents is checked against a term's filter only when the query uses the
  term's own value, unscaled.
- A key that a unique test shows is unique under the type the test compares it in. `check-sql` does
  not look at the types a join compares. A join that casts the key, as an equality between a
  `varchar` key holding `'1'` and `'01'` and an integer does, can match several rows of a key shown
  unique, and is not reported as a fan-out.

## Assurance

- An audit by `konstruct assure` is not a statutory audit opinion by a licensed firm.
- Each line is proved over the rows the company committed to. The audit does not prove they are all
  the rows that should have counted.
- The revenue sample is vouched to an invoice reference and the committed customer master. Contracts,
  deliveries and payments are not examined.
- Cost of sales, deferred revenue, and receivables other than the confirmed balances are proved but
  not sampled.
- A checker sees every journal line a test flagged, opened from the commitment. Without the rows, a
  checker cannot see a line the tests should have flagged and did not.
- The company's run states the support set of `unsupported_revenue`, whether that test could run, and
  the entry counts of `rare_user`.
- The company's run also states the journal's columns, revenue accounts and support relations. The
  opinion names those that are not the defaults.
- The run states which column each line was mapped to. A checker sees the mapping, and judges whether
  it is the company's definition.
- The lines an audit was asked for are what the audit states.
- Procedures the audit does not run, such as the cut-off of costs, valuation, disclosures and the
  controls around the systems, are not covered.
- A reconciliation's matched total is decrypted by the auditor. A checker verifies the receipt's
  digest and the arithmetic, and cannot repeat the decryption.
- The auditor's state file is erased once the run writes the audit, so each confirmation serves one
  run.
- Who made an audit rests on its signature. Without the auditor's `--public-key`, `assure verify`
  shows only that the audit is self-consistent, which anyone with a key of their own can make.
- Without `--seed`, the sample's draw is computable from the commitment's root, so a company that
  commits to many sets of rows could choose among them. The auditor's seed removes that, for a reader
  who holds it (`verify --seed`).
- A misstatement two procedures find is counted by each in the opinion's total.
- `--no-model` maps a line only by its names.

## Diligence packs

- A diligence pack proves each figure over the rows the company committed to. It does not prove they
  are all the rows that should have counted.
- A sample bounds how many committed rows can be wrong, not how many are missing.
- Deviations are computed only for the cases of the standard KPIs: a one-off or services charge in
  recurring revenue; an expansion, downgrade, cancellation or new customer in retention and churn;
  a charge with its cost in gross margin.
- Deviations are computed from the columns the proof reads, so a departure in another column, or one
  no case covers, is not found.
- A KPI whose proof is nested (a ratio over a grouped subquery, as revenue concentration usually is)
  has its cases undecided and needs `--accept nested`.
- The customers behind a concentration figure are checked only through `diligence match`.
- `--no-model` maps a KPI only by its names, and a model's period column only by its name.
- A monthly model's flow KPI is missing from a quarterly pack.

## Collateral pledge checks

- A pledge check compares the keys two lenders give it. An asset written with different keys in the
  two schedules (a VIN in one, only an asset tag in the other) is not found.
- A VIN's check digit is tested only for VINs made for North America (starting 1 to 5). A wrong check
  digit is reported and the VIN matched as written.
- Invoice dates must be written year first, and amounts as decimals with at most commas between
  thousands.
- A receipt shows what both lenders signed, and its commitments let each lender show later which
  schedule file it used and how it read it. It does not show that a schedule held every pledged
  asset, and a lender that runs modified code can commit to any file.
- The count and the answerer's encrypted total rest on the lender that offered: the answerer checks
  them against what it sent (no more shared assets than it sent, the threshold, the counts by kind) but
  cannot compute them itself.
- Consent to reveal matches binds a lender that offers as the protocol says. One that blinds each key
  with a different secret learns which of its own rows are shared without it.
- In a small book, the answerer's total and the count can single out which of its assets are shared,
  since few subsets of its amounts give both. A larger `--min-overlap` makes it harder; only an offer
  made with `--no-sum` rules it out.
- The rows revealed with `--reveal-matches` rest on the other lender answering as the protocol says.
  The count does not.
- A total is at most 2^40 - 1 in minor units; a schedule whose amounts add up to more is answered with
  `--no-sum` or a lower `--scale`.
- A lender that chooses what it sends can learn whether the other holds one asset it names (see the
  [threat model](../guide/pledge.md#threat-model)).

## Attest ledgers

- A ledger attests Konstruct's own runs: the runs of `ask`, `crew` and `agent` that wrote a run
  record. A run made outside Konstruct leaves no receipt, and a record deleted before the build
  leaves no trace in the ledger.
- A run record carries digests and no signature. Whoever can write to `konstruct-out/runs/` can add
  a record that reads as a run, or delete one before the build; the ledger's signature attests what
  the signer gathered.
- Without the records, `attest verify` checks the ledger's form, totals, root, time of making, drift
  and signature, not that the ledger holds every run. Only with `--receipts` does it check each
  run's measures against its record and find a record of the period, in the folders given, missing
  from the ledger.
- The money at stake counts the traced numbers that read a result whose definition is in a currency,
  and leaves out those the guard formats as a percentage. A number the answer guard refused has no
  stake.
- A sample by value never draws a run with no money at stake, such as a run of `konstruct agent` or
  one whose numbers the guard all refused; a uniform sample reaches every run.
- A sample is only as unpredictable as its seed: one the signer knew before signing lets it choose
  the runs drawn. The relying party chooses the seed after it receives the ledger.
- Drift compares each definition a run cited with the project's definition now, by its text and
  attributes. A change to the SQL beneath an unchanged definition is not reported as drift.
- A record is read up to 16 MiB, and a ledger up to 1 GiB.

## File sizes

- `graph.json` is read only up to 2 GiB. A larger file is refused with an error that says so. A
  2,000-model project's is about 30 MB.
- A YAML file nested more than 250 levels deep, with its aliases expanded, is not read, nor is one
  whose aliases add more than a million values.
- A stream of YAML documents is limited to 100 levels.

## Not yet supported

- Column-level lineage for dbt Python models and through UDFs.
- Incremental warehouse metadata. It is read again on every build, which is fast for local
  warehouses and slow for large remote ones.

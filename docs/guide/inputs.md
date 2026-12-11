# Inputs and how lineage works

Konstruct builds its graph from the files in your repository and, when you configure one, from your
warehouse. This page lists every input it reads, says in a few lines what each one adds to the graph,
and explains how column lineage is worked out. Inputs with more to say have a page of their own.

Konstruct reads Python, notebooks and pipeline definitions as syntax and never imports them. It
reads XML and JSON as data, and renders dbt's Jinja in a sandbox. It runs dbt (`dbt docs generate`) only in a
project you have trusted, when the dbt artefacts are missing or stale (`[dbt] run`).

## Every input

| Input | What Konstruct reads | More |
|-------|----------------------|------|
| dbt | `manifest.json` and `catalog.json`, or the project's files | [dbt](#dbt), [Reading dbt projects](inputs-dbt.md) |
| SQL files | `.sql` files and the SQL inside other inputs | [SQL files](#sql-files), [The SQL dialect](inputs-dialect.md) |
| Warehouses | Metadata from DuckDB, Postgres, Snowflake, BigQuery, Databricks, Trino and Iceberg | [Warehouses](#warehouses) |
| Airflow | DAG files | [Airflow](inputs-orchestrators.md#airflow) |
| Dagster | Definition files: assets, ops, jobs, schedules and sensors | [Dagster](inputs-orchestrators.md#dagster) |
| Spark and Databricks | PySpark files, notebooks, Delta Live Tables pipelines and asset bundles | [Spark and Databricks](inputs-spark.md) |
| Looker | LookML files | [Looker](inputs-bi.md#looker) |
| Power BI | Semantic models saved as TMDL | [Power BI](inputs-bi.md#power-bi) |
| Azure Data Factory, Synapse and Fabric | Pipeline JSON, ARM templates and Fabric item folders | [Azure Data Factory, Synapse and Fabric](data-factory.md) |
| SSIS | `.dtsx` packages, `.conmgr` files and `Project.params` | [SSIS](ssis.md) |
| Alteryx | Workflows, apps and macros | [Alteryx](alteryx.md) |
| Informatica PowerCenter | Repository exports (`POWERMART` XML) | [Informatica PowerCenter](informatica.md) |
| Loaders | The marks ingestion tools leave on the tables they land | [Loaders](#loaders) |
| Loader configuration | dlt, Meltano, Singer, Airbyte, Fivetran, Kafka Connect, Estuary, Sling, Lakeflow Connect and AWS DMS files | [Loader files and lineage](inputs-loaders.md) |
| Fivetran lineage | The Fivetran Platform Connector's lineage tables | [Fivetran lineage](inputs-loaders.md#fivetran-lineage) |
| dlt lineage | Each dataset's `_dlt_version` table | [dlt lineage](inputs-loaders.md#dlt-lineage) |
| Business definitions | `definitions.yml` files | [Business Definitions](definitions.md) |
| Vocabularies | SKOS concepts and OWL classes in RDF files | [Vocabularies](definitions.md#vocabularies) |
| Business glossary | Glossary files in JSON Lines, YAML or CSV | [Business Glossary](glossary.md) |
| dbt's semantic layer | MetricFlow semantic models and metrics in the manifest | [dbt's Semantic Layer](definitions.md#dbts-semantic-layer) |
| Apache Ossie | `*.ossie.yaml` semantic models | [Apache Ossie Models](ossie.md) |
| Query history | Snowflake, BigQuery and Databricks query history | [Column usage from query history](usage.md) |

Where a setting below names a `paths` key, it replaces discovery for that input: Konstruct reads the
files and directories you list. The [configuration reference](../reference/configuration.md) lists
every key.

## dbt

Konstruct reads a dbt project's `target/manifest.json` and `catalog.json`:

- models, seeds, snapshots and sources;
- tests, attached to the columns they test;
- `primary_key` constraints, exposures, descriptions and column types.

It analyses each model's compiled SQL for lineage. Where only raw SQL is available, it resolves
`ref()` and `source()` from the manifest. Without a manifest, it reads the models from their files
and renders their Jinja in its sandbox.

[Reading dbt projects](inputs-dbt.md) covers rendering, macros, packages, vars and disabled models.
`[dbt] projects` chooses the projects; by default every `dbt_project.yml` is read.

## SQL files

Konstruct follows column lineage through SQL with [sqlglot](https://github.com/tobymao/sqlglot): in
dbt models, warehouse views, Airflow tasks and standalone `.sql` files. It reads `CREATE ... AS`,
`INSERT ... SELECT`, `MERGE`, `UPDATE`, `DELETE` and `COPY`.

`[sql] paths` chooses the standalone files. By default these are the `.sql` files outside dbt folders
that no DAG uses. [The SQL dialect](inputs-dialect.md) explains which dialect the SQL is read in.

## Warehouses

Konstruct reads the metadata of each warehouse `[[warehouse]]` configures, and only reads. Setting any
warehouse turns warehouse discovery off.

| Warehouse | What Konstruct reads | Install |
|-----------|----------------------|---------|
| DuckDB | Tables, views, columns, types, comments, primary keys, foreign keys and view definitions | Included |
| Postgres | The same, with materialised views and partitioned tables | Included |
| Snowflake | Tables, views, columns, types, comments and view definitions from each database's `information_schema` | `konstruct[snowflake]` |
| BigQuery | Datasets, tables, views and view queries through the client API, with nested `RECORD` fields and their descriptions | `konstruct[bigquery]` |
| Databricks | Unity Catalog `information_schema` for each catalogue, struct columns included | `konstruct[databricks]` |
| Trino and Starburst | Tables, views, columns, types (`row` fields as `parent.child`), view definitions and column comments from each catalogue's `information_schema`; table comments from `system.metadata.table_comments` when the user may read it. SQL is read in the Trino dialect | `konstruct[trino]` |
| Iceberg | Any PyIceberg catalogue, REST included: namespaces, tables, columns (nested struct fields as `parent.child`), field ids, identifier fields, partitioning and the current snapshot. No data files are read | Included |

A build can also read the values of chosen text columns from DuckDB or Postgres: see
[Category values](#category-values). The connections a repository's configuration names are used
only once you trust the project (see
[Trusting a Project's Connections](../reference/configuration.md#trusting-a-projects-connections)).

## Airflow

Konstruct parses DAG files as syntax and never imports them. Each DAG is a `dag` node and each task a
`task`, with the tables and dbt models it reads and writes. See
[Airflow and Dagster](inputs-orchestrators.md#airflow). `[airflow] dags` chooses the files.

## Dagster

Konstruct parses Dagster definition files as syntax and never imports them. Assets join the dbt
models and tables of the same name, and op-based jobs become tasks with the column lineage of their
SQL. See [Airflow and Dagster](inputs-orchestrators.md#dagster). `[dagster] paths` chooses the files.

## Spark and Databricks

Konstruct reads PySpark files, Databricks notebooks, Delta Live Tables pipelines and Databricks asset
bundles as syntax. It follows `spark.sql(...)` strings and DataFrame code as the queries they build,
so each table they write gets column lineage. See [Spark and Databricks](inputs-spark.md).

## Looker and Power BI

Each Looker view and each Power BI table is an exposure that reads the warehouse columns its fields
name, so `impact` on a column reaches the dashboards' fields built on it. See
[Looker and Power BI](inputs-bi.md).

## Microsoft and legacy ETL tools

Konstruct reads the pipelines of four ETL tools from the files they are saved in and never runs them.
Each table they write gets column lineage and a formula for each column.

- [Azure Data Factory, Synapse and Fabric](data-factory.md): pipelines, datasets, linked services,
  Mapping Data Flows and triggers.
- [SSIS](ssis.md): packages, their data flows and Execute SQL Tasks.
- [Alteryx](alteryx.md): workflows, analytic apps and macros.
- [Informatica PowerCenter](informatica.md): mappings, sessions and workflows from repository exports.

## Business terms

These inputs add business terms (`term` nodes) bound to the columns they describe.

| Input | What Konstruct reads |
|-------|----------------------|
| [Business definitions](definitions.md) | `definitions.yml`: each term's name, kind (entity, measure or term), synonyms, definition, owner, status (draft, agreed, approved or retired), approval date, grain, bound columns, required filters, unit, currency, related terms and exceptions. The build warns when a bound column or filter column no longer exists |
| [Vocabularies](definitions.md#vocabularies) | SKOS concepts and OWL classes in Turtle, N-Triples or RDF/XML files named in `[vocabularies] paths`, with their labels, definitions and broader concepts. Needs `konstruct[rdf]` |
| [Business glossary](glossary.md) | `glossary.*` and `*.glossary.*` files (or `[glossary] paths`) in JSON Lines, YAML or CSV. Each entry's name, description, definition or formula, synonyms and acronym make a term; its `uses` become edges between terms. Unknown terms and cycles are reported |
| [dbt's semantic layer](definitions.md#dbts-semantic-layer) | MetricFlow `semantic_models:` and `metrics:` in the manifest. Each metric (simple, ratio, derived, cumulative or conversion), and each measure no metric is named for, becomes a term with its label, description, type, formula composed to the model's columns, filters (rendered from `{{ Dimension(...) }}` templates in the sandbox) and the one column it holds. A filter that names nothing a semantic model gives is a build warning |
| [Apache Ossie](ossie.md) | `*.ossie.yaml` models (0.1.1 and the 0.2.0 draft). Each metric becomes a `measure` term bound to the source columns it reads; primary keys mark entity keys and relationships link entities. Anything that does not resolve is a build warning |

## Loaders

Ingestion tools such as Fivetran, Airbyte and dlt land tables in the warehouse. Konstruct recognises
those tables by the marks each tool leaves, and adds the tool to the graph:

- Each schema a tool lands gets one sync task, `task.<loader>.<schema>`, that feeds its tables.
- Each landed table records its loader in `loaded_by`.
- Landed tables are roots. They count towards no lineage coverage, their formulas stop there, and,
  fed by their sync task, they are not orphans in `REPORT.md`.

The files that configure loaders add the source system's tables in front of them: see
[Loader files and lineage](inputs-loaders.md).

### How a loader's tables are recognised

- A table is a loader's only when it carries the full set of marks the loader documents. An
  application's own `op`, `deleted` or `received_at` column, or its own `tracks` table, is left alone.
- A mark that several tools share names the family (`singer`, `segment_spec`). A companion table
  that only one of them leaves in the same schema refines it.
- A dbt source's `loader:` also refines the family. A dbt source whose `loader:` names a tool is that
  tool's landed table even with no mark in the warehouse, or with no warehouse at all. The name is
  written in lower case with words joined by `_` (`Fivetran` is `fivetran`).

| Loader | `loaded_by` | What marks its tables in the warehouse |
|--------|-------------|----------------------------------------|
| Fivetran | `fivetran` | `_fivetran_synced` |
| Airbyte | `airbyte` | `_airbyte_raw_id` and `_airbyte_extracted_at` (Destinations V2), or `_airbyte_ab_id` and `_airbyte_emitted_at` (V1). A raw table in `airbyte_internal` (`<namespace>_raw__stream_<stream>` or `raw_<namespace>__<stream>`) feeds the task of its namespace |
| Singer (Meltano, PipelineWise and other Singer targets) | `singer` | `_sdc_received_at`, `_sdc_batched_at`, `_sdc_sequence` and `_sdc_table_version`, or `_sdc_extracted_at`, `_sdc_batched_at` and `_sdc_deleted_at` |
| Stitch | `stitch` | The Singer columns, in a schema that also holds `_sdc_rejected` (or `sdc_rejected`) |
| Meltano | `meltano` | The Singer columns, on a table the project says Meltano lands (a dbt source's `loader:`) |
| dlt | `dlt` | `_dlt_load_id` and `_dlt_id`; nested tables `_dlt_id`, `_dlt_parent_id` and `_dlt_list_idx`; its `_dlt_loads`, `_dlt_pipeline_state` and `_dlt_version` tables, as bookkeeping |
| Hevo | `hevo` | `__hevo__ingested_at` (or `__hevo_ingested_at`) |
| Estuary Flow | `estuary` | `flow_published_at` with `flow_document` or `_meta/op` |
| Debezium change events | `debezium` | `__op` or `__deleted`, with a field of the event's source block that its `ExtractNewRecordState` transformation adds, such as `__source_ts_ms`, `__source_table` or `__lsn` |
| Kafka Connect | `kafka_connect` | `RECORD_METADATA` and `RECORD_CONTENT`, as the Snowflake connector for Kafka writes a table without schematisation |
| AWS DMS | `dms` | Its control tables (`awsdms_apply_exceptions`, `awsdms_status`, `awsdms_suspended_tables`, `awsdms_history`), as bookkeeping. Its rules name the columns it adds to replicated tables, so those columns mark nothing |
| Google Datastream | `datastream` | The `datastream_metadata` struct, with `uuid` and `source_timestamp` |
| Snowflake Openflow | `openflow` | `_SNOWFLAKE_INSERTED_AT`, `_SNOWFLAKE_UPDATED_AT` and `_SNOWFLAKE_DELETED` (the Snowflake connectors for PostgreSQL and MySQL too); its journal tables (`<table>_JOURNAL_<timestamp>_<number>`) as bookkeeping |
| Databricks Lakeflow Connect | `lakeflow` | Nothing of its own; its tables come from its pipelines' configuration (see [Loader files and lineage](inputs-loaders.md)) |
| Matillion Data Loader | `matillion` | `MTLN_CDC_LAST_CHANGE_TYPE`, `MTLN_CDC_LAST_COMMIT_TIMESTAMP` and `MTLN_CDC_SEQUENCE_NUMBER` (change log), or `MTLN_CDC_DELETED` (soft deletes) |
| Rivery (Boomi Data Integration) | `rivery` | `_rivery_last_update`, `_rivery_run_id` and `_rivery_river_id` |
| Polytomic | `polytomic` | `_polytomic_created_at`, `_polytomic_updated_at` and `_polytomic_deleted_at` |
| PeerDB | `peerdb` | `_peerdb_synced_at` or `_peerdb_is_deleted` |
| Sling | `sling` | `_sling_loaded_at`, `_sling_synced_at` with `_sling_synced_op`, or `_sling_deleted_at` |
| Segment-spec event tables (Segment, RudderStack) | `segment_spec` | `received_at`, `sent_at`, `uuid_ts` and `anonymous_id`, with `event` and `event_text` on each event's table (`tracks` included) or as `identifies`, `pages`, `screens`, `groups` or `aliases`; `users` and `accounts` beside them |
| RudderStack | `rudderstack` | The Segment-spec tables, in a schema that also holds `rudder_discards` |
| Segment | `segment` | The Segment-spec tables, on a table the project says Segment lands |
| Snowplow | `snowplow` | The atomic `events` table: `app_id`, `platform`, `etl_tstamp`, `collector_tstamp`, `event_id`, `v_collector`, `v_etl`, `domain_userid` and `network_userid` |
| Census | `census` | Its `sync_log` (`log_id`, `sync_id`, `sync_run_id`, `_census_logged_at`), with `source_objects`, `destination_objects` and `destinations` beside it, as reverse ETL logs |
| Hightouch | `hightouch` | `sync_runs`, `sync_changelog` and `sync_snapshot` in `hightouch_audit`, as reverse ETL logs |

### Bookkeeping tables and tools without marks

- A loader's bookkeeping tables and reverse ETL logs have `loader_role` set (`metadata`, or `raw` for
  Airbyte's raw tables). They are fed by its task and are not counted as landed tables.
- Any schema where a loader landed data is evidence for an [ontology pack](ontology.md). Census and
  Hightouch are the exception: they only log what they sent.
- Portable, Supermetrics, Windsor.ai, Azure Data Factory and Databricks Lakeflow Connect leave no
  documented mark on the tables they write: the user or the source chooses the names and columns.
  Their tables are recognised in the warehouse only when a dbt source names the loader. Lakeflow
  Connect's tables are also read from its pipelines' configuration.

## Category values

`[categories] columns` lists text columns whose values a build reads, so that `describe` shows an
invoice's `status` as `Paid`, `Overdue` and `Disputed`, with how often each occurs, spelt as the
warehouse spells them. Values are read from a DuckDB file or a Postgres database the build already
reads.

```toml
[categories]
columns = ["orders.status", "customers.segment", "orders.*_type"]
```

| Setting | Default | What it sets |
|---------|---------|--------------|
| `columns` | none | `relation.column` patterns in the shell's style (`*` and `?`, any case). The relation may carry its schema (`main.orders.status`). Nothing is read without a list |
| `max_values` | 20 | The most distinct values a category may have |
| `max_rows` | 100000 | The rows read of each table |
| `seconds` | 30 | The time the whole build is given for these reads, at most a day |

### Who may turn it on

- The list is honoured only from trusted configuration, like the settings that reach outside the
  project: after `konstruct trust`, or with `--trust-config`.
- An untrusted repository's list is ignored, and the build says so in a warning.

### What a category holds

- A listed text column of a base table is a category when it has at most 20 distinct values and
  each value repeats at least twice on average. Identifiers, names and notes are not categories.
- The values are stored on the column as `attrs.categories` in `graph.json`:
  - `values`: each a `value`, cut at 80 characters, with its `count`, most frequent first;
  - `rows`: the rows read;
  - `nulls`: when there are any;
  - `sampled`: when the table is larger than the rows read, so the counts are those of its first
    rows.
- The values are copied into `graph.json`, `graph.html`, `describe`, `brief` and the MCP tools, which
  people share. List only columns whose values you are content to share.

### How the values are read

- Each read is one query over at most 100,000 rows of a table.
- The whole build is given 30 seconds for all the reads, taken in the order of the relations' keys.
- The reads run in the sandbox of [`konstruct verify`](verify.md): a DuckDB file attached read-only,
  or a Postgres transaction that only reads.

### Columns that are never read

- A column [`konstruct sensitivity`](sensitivity.md) marks: a term with a `sensitivity`, a warehouse
  tag, a masking policy, or a column computed from one.
- A column whose name looks like personal data, a special category of it or a secret: an email,
  phone, address, birth date, password, token, key, hash, a diagnosis, blood type, gender,
  ethnicity, religion or salary, a social security or medical record number, a contact, next of kin
  or owner, a location's latitude and longitude, a user agent, a person's name, and the like.
- A view, a materialised view, a Postgres foreign table (which may run a program on the server or
  query another server), an array or a nested field.

The name check is a heuristic safety net. It matches whole words, so a word that says what kind of
thing a column is (`product_name`, `card_type`, `city_tier`, `sort_key`) passes, and
`product_owner_name` does not. It misses names it does not know and flags some it should not
(`race_category`), so your list is the control. A pattern that names every column (`*`, `*.*`)
leaves the name check as the only protection, and the build warns about it.

### When a read fails

- A failed read does not fail the build, with `--strict` too.
- `meta.categories` in `graph.json` lists `notes` (a column that could not be read and why, a
  warehouse that could not be reached, the time limit) and `not_profiled` (the relations the time
  ran out before).
- Two builds of the same input give the same graph unless a limit was reached.

## Several repositories

`repositories` in `konstruct.toml` lists other repositories to build into the same graph. For
example, a marketing dbt project may read tables that a finance repository builds:

```toml
repositories = ["../marketing", "../platform/airflow"]
```

`impact` and `trace` then cross from one repository to the next.

### How each repository is built

- Each repository is built with its own configuration (its own `konstruct.toml`, if it has one).
- The options of the build that lists it apply to every repository: `--no-dbt`, `--no-warehouse` and
  `--dialect`.
- Its analyses are cached under `konstruct-out/repositories/<name>/` of the repository that lists
  it. The name is the folder's, with its parent's added when two folders share one (`b-analytics`).
- Konstruct writes nothing to the other repositories. dbt writes its usual `target/` there when it
  runs.
- The repositories a listed repository lists in turn are not followed.

### How the graphs are joined

- A relation two repositories share is one node.
- A model one repository builds and another reads as a dbt source is linked column by column.
- A business term in one repository's `definitions.yml` can name a column another repository builds,
  so two repositories can share one definition of revenue. A term defined in more than one
  repository is a build warning.
- Each repository's SQL is analysed before the graphs are merged. A `SELECT *` over a relation
  another repository builds is therefore not expanded, and a build warning says so. Columns the SQL
  names are linked.
- Two different things with the same id stay apart, such as two dbt packages both called `shop`
  with a model `stg` in different schemas. The later repository's keeps its id with `@<name>` added
  (`model.shop.stg@marketing`).

### What you see

- Nodes from another repository carry its name in `repository`, and their paths relative to this
  one.
- The build watches their files for `--update` and `konstruct status`.
- `konstruct status` lists what it finds in each repository.
- Their warnings are prefixed with the repository's name.

## How lineage works

Konstruct reads every input into one graph of tables, columns and the tasks that move data between
them. Column lineage comes from the SQL each input runs or stands for.

- **Columns are qualified first.** Each statement is qualified against the columns Konstruct knows:
  from the dbt catalogue, the warehouse, or the lineage of upstream models, processed in dependency
  order. So `SELECT *` expands. A relation whose columns only the queries that read it, or its YAML,
  name is not taken to have only those columns.
- **Every output column is followed** through CTEs, subqueries, aliases, unions and window functions
  to physical columns.
- **Each step is `direct` or `transformed`.** A path made only of column references and renames is
  `direct`. Anything else (arithmetic, functions, aggregates, `CASE`, window functions) is
  `transformed`.
- **Columns that choose rows are references.** Join keys, filters, `GROUP BY`, `HAVING`, `QUALIFY`,
  `DISTINCT` and `DISTINCT ON`, the columns a `UNION` without `ALL`, an `INTERSECT` or an `EXCEPT`
  compares, and the `ORDER BY` of a `LIMIT` change which rows a model returns without being
  selected. They are recorded as `feeds` edges with `role: reference`, traced through CTEs. `impact`
  reports the relations that use them, and leaves the downstream columns unmarked so the answer
  stays readable.
- **Nested data is followed.** `o.customer.address.city`, `customer['country']`, `items[1].sku`,
  `unnest(items)` and `FROM t, UNNEST(t.items) AS i` with `i.sku` trace to the nested column
  (`orders.items.sku`), in outputs and in conditions, through CTEs. Reading a field or unnesting a
  list counts as a direct pass-through. Struct columns, and the structs inside lists and map
  values, are listed field by field for every engine, named the way SQL reads them.
- **One relation is one node across tools.** dbt models, warehouse tables with the same relation
  name, Airflow SQL targets and Iceberg tables merge into one node. A column computed in dbt, copied
  into a reporting table by an Airflow task and used by a dashboard is one chain.

How dbt models are rendered, and how their packages are fetched, is on
[Reading dbt projects](inputs-dbt.md). The dialect the SQL is read in is on
[The SQL dialect](inputs-dialect.md).

### Data files read by path

A query can read files by a literal path with DuckDB's `read_parquet`, `read_csv`, `read_csv_auto`,
`read_json` and `read_ndjson`. Those files are a relation of their own, a
[`file` node](../reference/outputs.md). Their columns are the sources that `explain`, `impact`,
`conflicts`, the pull request review and `check-sql` see. Two models that read the same files read
the same columns.

Which columns a file node has:

- The columns of the first file the path matches that git tracks, with the extension `.parquet`,
  `.csv` or `.tsv`: a Parquet file's schema, or a CSV file's header.
- This holds for a read that leaves the columns as the file gives them: no `columns`, `names`,
  `header=false` or `delim`, no option that adds columns (`hive_partitioning`, `union_by_name`,
  `filename`), and no option that is not a literal (`names=getvariable('n')`).
- Otherwise the file node has the columns the queries read.
- A call that lists its columns (`columns={...}`) has those columns for itself, whatever the files
  hold.

Which files are read:

- Only files git tracks. A file the workspace holds and the repository does not (a credential, a
  build's output) is never read.
- Where git cannot list the files (no git repository, no `git`, a repository another user owns),
  none is read, with a warning.
- A build of the working tree counts the files in git's index, a file added and not yet committed
  among them. A build of a commit (the gate's base, the timeline) counts the files that commit
  holds. Both sides of a comparison read the same kind of file.
- Never read as data: a symbolic link, a submodule's files, a file whose name is not UTF-8, a Git LFS
  pointer, and, in a commit, a file a `filter` attribute stores as other text (the working tree has
  the real file). A build that meets one warns and lists it in the graph's `meta.unread_files`. The
  gate cannot tell what such a base file held, so it reports a change that makes a sensitive term's
  column disappear as one it cannot judge.
- Nothing is read through a symbolic link or in `.git`, and a URL is never fetched.

How paths match:

- A path is matched as DuckDB matches it. `?` is one byte. `**` stands for any number of folders and
  may appear once. A trailing `**` is every file below.
- A path of over 64 parts or 1,024 bytes matches nothing.

Size limits:

- A Parquet footer over 16 MiB, or a schema of over 100,000 elements, is not read.
- A CSV header of over 20,000 fields or 256 KiB is not read.

### Changes to data files

- A pull request that edits, adds or deletes a data file such a relation reads is a changed relation
  in `konstruct diff`, the pull request review and the gate.
- The columns are compared at each side, as the first file the path matches at that side gives
  them. A deleted file, or a new one that sorts before the others, changes them as an edit does.
- A column that is gone is breaking when a model reads it, or reads it from a model that passes
  every column on (`select *`).
- A side whose file is over 256 MiB in a commit, or cannot be read, is not compared. The columns a
  model reads that the other side's file lacks are still reported as breaking.

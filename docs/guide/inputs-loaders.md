# Loader files and lineage

Ingestion tools copy tables from source systems into the warehouse. Konstruct recognises the tables
they land by the marks they leave (see [Loaders](inputs.md#loaders)). This page covers the two ways
it also learns where those tables came from:

- **Loader configuration files**: the dlt, Meltano, Singer, Airbyte, Fivetran, Kafka Connect,
  Estuary, Sling, Lakeflow Connect and AWS DMS files in your repository.
- **Lineage tables in the warehouse**: Fivetran's Platform Connector and dlt's `_dlt_version`.

Either way, the source system's tables are added outside the warehouse, named after the system
(`postgres.app.public.orders`), with column lineage into the tables they land. `trace` then reaches
the source system.

## Loader configuration files

Each file gives the loader's task, the source system's tables it reads and the tables it lands, with
column lineage where the file names the columns.

```toml
[ingestion]
paths = ["pipelines/", "meltano.yml"]
```

`[ingestion] paths` chooses the files. By default Konstruct reads the files discovery recognises,
which link tables the graph already has and add none (see
[Found files and listed files](#found-files-and-listed-files)).

| File | Loader | Details |
|------|--------|---------|
| dlt pipeline: a `*.py` that imports `dlt` and creates a pipeline | `dlt` | [dlt](#dlt) |
| dlt schema: a `*.schema.yaml` with `engine_version` and `tables` | `dlt` | [dlt](#dlt) |
| `meltano.yml` | `meltano` | [Meltano](#meltano) |
| Singer catalog: a `*.json` with `tap_stream_id` | `singer` | [Singer](#singer) |
| Singer state: a `*state*.json` of stream bookmarks | `singer` | [Singer](#singer) |
| Airbyte Octavia project, or a connection exported from its API | `airbyte` | [Airbyte](#airbyte) |
| Terraform: `*.tf` with `fivetran_` or `airbyte_` resources | `fivetran`, `airbyte` | [Terraform](#terraform) |
| Kafka Connect connector: JSON with `connector.class`, or a `.properties` file | `debezium`, `kafka_connect` | [Kafka Connect](#kafka-connect) |
| Estuary Flow catalog: `flow.yaml`, `*.flow.yaml` | `estuary` | [Estuary Flow](#estuary-flow) |
| Sling replication: YAML with `source`, `target` and `streams` | `sling` | [Sling](#sling) |
| Databricks asset bundle with Lakeflow Connect pipelines: YAML with `ingestion_definition` | `lakeflow` | [Databricks Lakeflow Connect](#databricks-lakeflow-connect) |
| AWS DMS table mappings: a `*.json` with `rule-type` and `object-locator` | `dms` | [AWS DMS](#aws-dms) |

### How files are found

- Discovery reads a file only when its name and a look at its text show one of these formats. Other
  Python, YAML and JSON files cost one read and are left alone.
- Files over 2 MB are not read.
- Nothing is imported, run or connected to. dlt pipelines are parsed with Python's `ast`.
- A file Konstruct cannot read, such as one nested too deeply or with a value of the wrong shape, is
  a warning, and the build goes on without it.
- A table name filled in when the loader runs (`$VAR`, `${VAR}`, a Terraform expression) is a
  warning, and that table's lineage is left out.

### Found files and listed files

- A file's tables refine what the warehouse shows: Singer columns on a table `meltano.yml` lands make
  it Meltano's.
- When the warehouse already has the loader's sync task for a landed table, the file's source tables
  feed that task. The task records the file in `path` and the pipeline in `pipeline`.
- Otherwise the task is the pipeline's own (`task.dlt.shop`).
- Each edge from a file carries it as `evidence` (`pipelines/shop.py:4`).
- A file that discovery found reaches only the tables the warehouse, dbt or SQL already show, since
  an application's own file can look like a loader's.
- A file listed in `[ingestion] paths` also adds the tables it lands: a table the warehouse does not
  have, or every table when there is no warehouse, as an inferred table.
- A column the file names is linked to the source system's column of the same name when the landed
  table has it, or when Konstruct knows no columns of the landed table.

### YAML limits

These apply to every YAML file Konstruct reads: loader files, dbt projects, profiles, definitions,
Ossie files and ontology packs. A file cannot be read when:

- its aliases would add more than a million values once expanded;
- it is nested more than 250 levels deep, aliases expanded;
- it holds a value YAML cannot give, such as a date that does not exist, an integer of more than
  4,300 digits or an escaped lone surrogate.

A dbt project, profile, definitions, Ossie or pack file also cannot be read when it is neither UTF-8
nor UTF-16.

## Each loader file

### dlt

**Pipelines.** Each `dlt.pipeline(...)` assigned to a name, with its `pipeline_name` and
`dataset_name` (or `<pipeline>_dataset`), and what each `run` loads:

- `@dlt.resource` functions (`name`, `table_name`, `columns`);
- `@dlt.source` functions and the resources they return;
- `.with_resources(...)`;
- `sql_database` and `sql_table` with literal tables. The system and database come from a literal
  connection URL (`postgres.app.public.orders`);
- `rest_api_source` with a literal configuration. The system is the API's host.

`table_name=` on `run` names the landed table. Data built any other way is a warning.

**Schemas.** Each table and the resource it comes from. Nested tables and dlt's own tables are left
out. The file does not name the dataset, so the tables are found by name.

### Meltano

From `meltano.yml`:

- Each extractor is paired with the loader that follows it in a job's `tasks`, with a schedule's
  loader, or with the only loader.
- Plugins take what they `inherit_from`.
- The streams its `select` names without wildcards (`public-orders.*`, `public-customers.id`, `!`
  excluding a column) are each landed as their table (`public-orders` is `orders`).
- The landed schema and database are the loader's `default_target_schema` and `database`, from the
  file or else from the defaults in the lock files `meltano lock` writes (`plugins/loaders/*.lock`,
  `plugins/extractors/*.lock`).
- `$MELTANO_EXTRACT__LOAD_SCHEMA` is the extractor's `load_schema`, or its namespace (`tap_postgres`
  for `tap-postgres`).
- Without a schema, the table is found by its name.
- The source database is the extractor's `database`.

### Singer

**Catalogs** (`*.json` with `tap_stream_id`): each selected stream, its source schema
(`schema-name` or `database-name`), table and selected columns. The tap comes from a `tap-<name>` in
the file's path.

**State files**: the streams the file holds bookmarks for. A `*state*.json` is read as Singer state
when its `bookmarks` map each stream to an object and it is one of these:

- Meltano's `singer_state`;
- a file with `currently_syncing`;
- a file in a `tap-<name>` directory, or named `tap-<name>.<...>`;
- a file holding `replication_key`, `replication_key_value` or `lsn` bookmarks.

### Airbyte

**Octavia projects** (`definition_type: connection`, with the `sources/` and `destinations/` it
points to):

- Each selected stream, with its namespace and fields: the selected fields, or every property of its
  schema.
- The source connector (`airbyte/source-postgres` is `postgres`) and its `database`.
- The landed schema, from `namespace_definition`: the stream's namespace, the destination's `schema`
  or `dataset_id`, or `namespace_format` with `${SOURCE_NAMESPACE}`.
- The landed table, from `prefix` and the stream's name.
- A stream without a namespace reads the source's schema when its `schemas` lists one. Otherwise it
  lands in the destination's default, as Airbyte lands it. So does a blank `namespace_format`.
- A namespace definition, format or prefix that is not a literal (`${VAR}`, a Terraform expression)
  is a warning.

**Connections exported from the API** (`*.json` with `syncCatalog`, or with `sourceId`,
`destinationId` and `configurations`):

- The same, from the configuration API's `syncCatalog` or the public API's
  `configurations.streams`.
- A file may hold one connection, a list, or a `data` list.
- Without the source's type, the system is named after the connection.

### Terraform

Konstruct reads `*.tf` files with `fivetran_` or `airbyte_` resources, a directory at a time.

- **Airbyte**: `airbyte_connection`, with the `airbyte_source_<type>` and
  `airbyte_destination_<type>` resources it refers to, and its `configurations.streams`
  (`selected_fields`).
- **Fivetran**: `fivetran_connector_schema_config` (its `schemas` map, or the older `schema` blocks),
  with the `fivetran_connector` or `fivetran_connection` it configures.
  - Each enabled table and column is read; a hashed column is marked `transformed`.
  - A database connection lands in `<prefix>_<schema>`; others land in their `destination_schema`
    `name`.
- Expressions Terraform evaluates (variables, references, and functions other than `jsonencode`) are
  not evaluated.

### Kafka Connect

Konstruct reads a connector from a `*.json` with `connector.class` (alone, with `name` and `config`,
or in a list), or from a `.properties` file.

**Debezium source connectors** (PostgreSQL, MySQL, MariaDB, SQL Server, Oracle, Db2, MongoDB):

- Each table its `table.include.list` (or `collection.include.list`) names, with its database.
- The columns `column.include.list` names.
- The topic it writes: `<topic.prefix>.<schema>.<table>`, with the database for SQL Server.
- Topics are renamed by `RegexRouter` and `ByLogicalTableRouter` transformations, with Java's `$1`
  and `${name}` replacements.

**Sink connectors**: each topic in `topics` and the table it writes, by the connector's rules:

| Sink | How the table is named |
|------|------------------------|
| Debezium JDBC | `collection.name.format`: `${topic}` with the topic's dots as underscores (or unchanged with the passthrough naming strategy), and `${source.schema}` and `${source.table}`, which only a `<prefix>.<schema>.<table>` topic fills, from its last two names. Any other placeholder is a warning. The database comes from `connection.url` |
| Confluent JDBC | `table.name.format` |
| Snowflake | `snowflake.topic2table.map`, or the topic in capitals, in `snowflake.database.name` and `snowflake.schema.name` |
| BigQuery | `topic2TableMap`, `sanitizeTopics` and `defaultDataset` |
| Iceberg | `iceberg.tables` |

Topics are nodes of their own (`kafka.app.public.orders`), so a connector and the sink that reads its
topics make one chain.

**Routing limits.** The routing expressions run in time linear in the topic, with `\w`, `\d`, `\s`
and `(?i)` matching ASCII as Java's do by default. These are warnings, and the connector's topics are
left out:

- an expression with a backreference, lookaround, a possessive repeat or a Unicode class;
- an expression that compiles to more than 64 KiB;
- a connector with more than 32 transformations;
- a file with more than 64 distinct expressions;
- a topic longer than Kafka's 249 characters, before or after routing.

Include lists with patterns, `topics.regex` and dynamic routing are also warnings.

### Estuary Flow

From `flow.yaml` and `*.flow.yaml`:

- Each capture's bindings (`namespace` and `stream`) into collections.
- Each materialization's bindings from collections into tables: `table`, with the binding's or the
  endpoint's `schema` or `dataset`, and `database`.
- The system comes from the connector image (`ghcr.io/estuary/source-postgres` is `postgres`).
- Collections are nodes of their own (`estuary.acme/public/orders`).

### Sling

A Sling replication is YAML with `source`, `target` and `streams`, no top-level keys but those and
`defaults`, `env` and `hooks`, and an `object`.

- Each stream (`schema.table`, or a file URL) that is not `disabled`.
- It lands in the `object` its stream or `defaults` names, with its runtime variables filled in:
  `{stream_schema}`, `{stream_table}`, `{stream_name}` and `{stream_file_name}`. `{target_schema}` is
  left for the table to be found by name.
- The columns its `select` names.
- The source system is named after the source connection.
- Wildcard streams, streams with their own `sql`, and objects with variables known only at run time
  are warnings.

### Databricks Lakeflow Connect

From a Databricks asset bundle with Lakeflow Connect pipelines (YAML with `ingestion_definition`):

- Each pipeline's `table` objects: `source_catalog`, `source_schema`, `source_table`,
  `destination_catalog`, `destination_schema`, `destination_table`, and
  `table_configuration.include_columns`.
- The system is named after its `connection_name`, or its gateway's for a database connector.
- A `schema` object ingests tables it does not list, so it is a warning.

### AWS DMS

From table mappings (`*.json` with `rule-type` and `object-locator`):

- Each table a selection rule includes by name and no rule excludes.
- It lands under the names its transformation rules give: `rename`, `add-prefix`, `add-suffix`,
  `remove-prefix`, `remove-suffix` and case conversion.
- The columns its rules rename.
- The task and system are named after the file.
- A selection by `%` pattern is a warning.

## Fivetran lineage

When a warehouse holds the Fivetran Platform Connector's lineage tables, Konstruct adds each
connection's source tables and columns, with column lineage into the tables it lands in that
warehouse.

- The tables are `source_schema`, `source_table`, `source_column`, `destination_*`, `table_lineage`
  and `column_lineage`, in `fivetran_log` or `fivetran_metadata`.
- Source tables are outside the warehouse and named in full after the connection
  (`salesforce_prod.Salesforce.Account`). Short names such as `account.name` keep meaning the landed
  table.
- Both the current `connection` table and the older `connector` are read.
- Only the warehouse's own destination is read: the only one the log describes, or else the one that
  lands the lineage schema. The account's other destinations are left out, and so are tables and
  schemas deleted from the source.
- An unreadable lineage schema, or one whose destination is not clear, is a warning.
- `[fivetran] lineage = false` turns the queries off.

## dlt lineage

Konstruct reads each dataset's `_dlt_version` table with one query, taking the newest version of
each schema dlt loaded into it.

- Each table's resource is a source table outside the warehouse (`dlt.github.issues`), feeding the
  dataset's dlt sync task, with the table as evidence.
- Nested tables and dlt's own tables are left out.
- An unreadable table is a warning.
- `[dlt] lineage = false` turns the query off.

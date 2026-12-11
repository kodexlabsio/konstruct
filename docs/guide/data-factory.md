# Azure Data Factory, Synapse and Fabric

Konstruct reads the pipelines of Azure Data Factory, Synapse pipelines and Microsoft Fabric Data
Factory from the files git keeps them in, and never runs them. Each pipeline becomes a `dag` and each
activity a `task`. The tables the activities write get columns, column lineage and a formula for each
column, so `trace`, `impact`, `explain` and `identity` follow them as they follow SQL.

## Run it

Build in the repository that holds the factory's files:

```text
$ konstruct build
  adf       pipeline/DailyLoad.json  DailyLoad

  graph     1 dag, 8 tables, 6 tasks; 17 columns

$ konstruct explain sales.revenue
Formula of sales.revenue

  = SUM(orders.price * orders.qty)

Step by step (3)
  sales.revenue = SUM(orders.price * orders.qty)
  orders.price = adls_gen2.contosolake.dfs.core.windows.net."landing/orders/daily/orders".csv.Price
  orders.qty = adls_gen2.contosolake.dfs.core.windows.net."landing/orders/daily/orders".csv.Qty
```

Here a Copy activity lands a CSV file from storage in `orders`, and a Mapping Data Flow aggregates it
into `sales`.

## Files Konstruct reads

| Layout | What is read |
|--------|--------------|
| ADF git repository | `pipeline/`, `dataset/`, `linkedService/`, `dataflow/` and `trigger/`, one JSON file for each resource |
| ARM template export | `ARMTemplateForFactory.json` and `ARMTemplateForWorkspace*.json`: the pipelines, datasets, linked services, data flows and triggers in `resources` |
| Synapse workspace | The same folders and resource types (`Microsoft.Synapse/workspaces/...`). A pipeline with a Synapse notebook or SQL pool activity is a Synapse pipeline |
| Fabric item folders | `<name>.DataPipeline/pipeline-content.json`, named from the item's `.platform` file. Datasets are the `datasetSettings` kept in each activity |

- A file in those folders is a resource only if its JSON has the shape of one (a pipeline's
  `properties.activities`, a dataset's `type`, and so on). Any other file there is left alone.
- To read only some files or directories, list them:

```toml
[adf]
paths = ["factory/"]
```

## What each activity becomes

| Activity | What Konstruct reads |
|----------|----------------------|
| Copy | The source and sink tables or files, and the column each sink column reads. See [Copy activities](#copy-activities) |
| Execute Data Flow | The data flow's script. See [Mapping Data Flows](#mapping-data-flows) |
| Script, Lookup | T-SQL, or the dialect of the linked service, through the SQL path: the tables a script writes and reads, with column lineage. A Lookup's query or dataset is read |
| Stored Procedure | The procedure's name, on the task. The body is not read |
| Notebook (Databricks, Synapse, Fabric) | A task with the notebook's path or name |
| Execute Pipeline | A `runs` edge to the pipeline it starts |
| ForEach, If Condition, Until, Switch | The activities inside, as tasks the container runs. See [Containers](#containers) |
| Any other activity | A task, ordered by `dependsOn` |

### Order and schedules

- `dependsOn` becomes a `precedes` edge from each activity to the one that depends on it.
- A condition other than `Succeeded` is the edge's `on`.
- Triggers (schedule, tumbling window and event) set the `schedule` and `triggers` of the pipelines
  they start.

### Copy activities

- The source and sink datasets are resolved to a table through the dataset and its linked service,
  with the database from the connection string's `Initial Catalog`, or to a file in storage.
- The `translator` mappings give each sink column the source column it reads, `path` mappings and
  the older `columnMappings` string included.
- A mapping by `source.ordinal` reads the column at that place.
- A delimited file with no header row and no mapping is mapped by position.
- With no mapping, columns are mapped by name once the source's columns are known, from its declared
  schema or from the graph.
- A `sqlReaderQuery` (or `query`) of a relational source is analysed as SQL in the source's dialect.
  The query of a document store (Cosmos DB, MongoDB) is not SQL a database reads, and is left alone.

### Containers

- A ForEach whose items are a literal list (a parameter's default, `createArray`) is read once for
  each item, so `@item().name` in a dataset resolves.
- A data flow read for the same datasets is read once.

## Mapping Data Flows

The script is read statement by statement: `source`, `derive`, `select`, `filter`, `join`, `lookup`,
`exists`, `aggregate`, `union`, `window`, `rank`, `surrogateKey`, `cast`, `split`, `alterRow`,
`sort`, `assert` and `sink`. Each column keeps the formula of what it is made of, so a sink's column
is a formula over the columns of the sources, down to the tables and files.

### Expressions

These parts of the data flow expression language are translated to SQL:

- arithmetic, comparison and boolean operators;
- `iif`, `iifNull`, `case`, `coalesce` and `isNull`;
- `toString`, `toInteger` and the other conversions;
- string, maths and date functions;
- the aggregates: `sum`, `avg`, `count`, `countDistinct`, `first`, `collect`, and the `If` forms.

A function with no SQL equivalent is kept as a call of that name, apart from those below.

### Formulas

A formula is kept only when it says what the expression does.

- `+` and `concat` are `||`, so a `NULL` makes the whole `NULL`, as in the data flow language.
- A string with `{name}` in it (`"{name}-{region}"`) is its parts joined the same way.
- These have no exact SQL, so the column keeps the columns it reads and no formula: a conversion
  with a format (`toDate(x, 'MM/dd/yyyy')`, `toString(x, 'yyyy')`), `dayOfWeek`, `first` and `last`.
- A `window` column (`over`) is a formula of the window, and has no formula of the whole stream.
- Each item of a `derive` is evaluated in order. A column made earlier in the same `derive` is read
  from that column, and a source column of the same name is not.
- A formula longer than 16 KiB is dropped with a warning, and the columns it reads are kept.

### Rows, drift and parameters

- The columns a join key, a filter or a grouping reads decide which rows reach the sink. They are
  recorded as references to it.
- Schema drift reads a column the script never declared from the source table.
- `$parameter` is its literal default when the script declares one, or the activity passes one.
- A data flow is read once for each distinct set of resolved datasets and parameters, however many
  ForEach items or callers use it.
- A data flow that costs too much to follow is read as far as its budget goes, with a warning.

## Limits

Konstruct resolves everything that is a literal and guesses nothing else. Each of these is a build
warning that names the pipeline and the activity, and the lineage stops there.

### Values known only at run time

- A table, file, query or mapping built from something only known at run time: `@item()` of a list a
  lookup builds, a parameter with no default, `@activity(...)`.
- A parameter that an Execute Pipeline activity or a trigger passes, and a variable that a Set
  Variable or Append Variable activity sets. The default in the file is not what runs, so what is
  built from it is not read.
- A table, schema or name that is empty, and a linked service parameter that neither the dataset nor
  the linked service gives a value.

### Missing resources

- A dataset or data flow that is not in the repository.
- A stored procedure source in a Copy activity, whose columns are not known.

### Data flows

The columns keep what they read and have no formula, and the warning says so, for:

- a data flow expression or script that cannot be read;
- a `#` variable, a lambda, or a pattern rule (`each(match(...))`);
- a transformation that changes the columns without a rule above: `pivot`, `unpivot`, `foldDown`,
  `flatten` and `parse`.

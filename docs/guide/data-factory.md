# Azure Data Factory, Synapse and Fabric

Konstruct reads the pipelines of Azure Data Factory, Synapse pipelines and Microsoft Fabric Data
Factory from the files git keeps them in, and never runs them. Each pipeline is a `dag`, each
activity a `task` it runs, and the tables the activities write get columns, column lineage and a
formula for each column, so `trace`, `impact`, `explain` and `identity` follow them as they follow
SQL.

## Files

| Layout | Read |
|--------|------|
| ADF git repository | `pipeline/`, `dataset/`, `linkedService/`, `dataflow/` and `trigger/`, one JSON file for each resource. A file is a resource only if its JSON has the shape of one (a pipeline's `properties.activities`, a dataset's `type`, and so on); any other file in those folders is left alone |
| ARM template export | `ARMTemplateForFactory.json` and `ARMTemplateForWorkspace*.json`: the pipelines, datasets, linked services, data flows and triggers in `resources` |
| Synapse workspace | the same folders and resource types (`Microsoft.Synapse/workspaces/...`); a pipeline with a Synapse notebook or SQL pool activity is a Synapse pipeline |
| Fabric item folders | `<name>.DataPipeline/pipeline-content.json`, with the name from the item's `.platform` file (the folder ends in `.DataPipeline`); datasets are the `datasetSettings` kept in each activity |

`[adf] paths` in `konstruct.toml` names files or directories instead of discovering them.

## Activities

| Activity | What Konstruct reads |
|----------|---------------------|
| Copy | The source and sink datasets, resolved to a table through the dataset and its linked service (the database from the connection string's `Initial Catalog`), or to a file in storage. The `translator` mappings give each sink column the source column it reads, including `path` mappings and the older `columnMappings` string. A `sqlReaderQuery` (or `query`) is analysed as SQL in the source's dialect, for a relational source; the query of a document store (Cosmos DB, MongoDB) is not SQL a database reads and is left. A mapping by `source.ordinal` reads the column at that place, and a delimited file with no header row and no mapping is mapped by position. With no mapping, columns are mapped by name once the source's columns are known, from its declared schema or from the graph |
| Execute Data Flow | The data flow's script, below |
| Script, Lookup | T-SQL (or the dialect of the linked service) through the SQL path: the tables a script writes and reads, with column lineage; a Lookup's query or dataset is read |
| Stored Procedure | The procedure's name, on the task. The body is not read |
| Notebook (Databricks, Synapse, Fabric) | A task with the notebook's path or name |
| Execute Pipeline | A `runs` edge to the pipeline it starts |
| ForEach, If Condition, Until, Switch | The activities inside, as tasks the container runs. A ForEach whose items are a literal list (a parameter's default, `createArray`) is read once for each item, so `@item().name` in a dataset resolves; a data flow read for the same datasets is read once |
| Any other activity | A task, ordered by `dependsOn` |

`dependsOn` becomes a `precedes` edge from each activity to the one that depends on it; a condition other than
`Succeeded` is the edge's `on`. Triggers (schedule, tumbling window and event) set the `schedule` and
`triggers` of the pipelines they start.

## Mapping Data Flows

The script is read statement by statement: `source`, `derive`, `select`, `filter`, `join`, `lookup`,
`exists`, `aggregate`, `union`, `window`, `rank`, `surrogateKey`, `cast`, `split`, `alterRow`, `sort`, `assert` and
`sink`. Each column keeps the formula of what it is made of, so a sink's column is a formula over the
columns of the sources, down to the tables and files. Expressions of the data flow language are
translated: arithmetic, comparison and boolean operators, `iif`, `iifNull`, `case`, `coalesce`,
`isNull`, `toString`, `toInteger` and the other conversions, string, maths and date functions, and
the aggregates (`sum`, `avg`, `count`, `countDistinct`, `first`, `collect`, and the `If` forms). A function with no SQL
equivalent is kept as a call of that name, apart from those below.

A formula is only kept when it says what the expression does. `+` and `concat` are `||`, so a
`NULL` makes the whole `NULL` as in the data flow language, and a string with `{name}` in it (`"{name}-{region}"`) is
the parts joined the same way. A conversion with a format
(`toDate(x, 'MM/dd/yyyy')`, `toString(x, 'yyyy')`), `dayOfWeek`, `first` and `last` have no exact SQL, so the
column keeps the columns it reads and no formula. A `window` column (`over`) is a formula of the window, not of the
whole stream, and also has no formula. Each item of a `derive` is evaluated in order, so a column made earlier in the same
`derive` is read from that column, not from a column of that name in the source. A formula longer than
16 KiB is dropped with a warning and the columns it reads are kept.

The columns a join key, a filter or a grouping reads decide which rows reach the sink, and are recorded as
references to it. Schema drift reads a column the script never declared from the source table.
`$parameter` is its literal default when the script declares one, or the activity passes one.

A data flow is read once for each distinct set of resolved datasets and parameters, however many
ForEach items or callers use it. A data flow that costs too much to follow is read as far as its budget
goes, with a warning.

## What is a warning

Konstruct does not guess. Each of these is a build warning that names the pipeline and the activity,
and the lineage stops there:

- a table, file, query or mapping built from something only known at run time (`@item()` of a list built by a lookup,
  a parameter with no default, `@activity(...)`), though everything that is a literal is resolved;
- a parameter that an Execute Pipeline activity or a trigger passes, and a variable that a Set Variable or Append
  Variable activity sets: the default in the file is not what runs, so what is built from it is not read;
- a table, schema or name that is empty, and a linked service parameter that neither the dataset nor
  the linked service gives a value;
- a dataset or data flow that is not in the repository;
- a data flow expression or script that cannot be read, a `#` variable, a lambda, a pattern rule
  (`each(match(...))`) and a transformation that changes the columns without a rule here (`pivot`, `unpivot`, `foldDown`, `flatten`,
  `parse`): the columns keep what they read and have no formula, and the warning says so;
- a stored procedure source in a Copy activity, whose columns are not known.

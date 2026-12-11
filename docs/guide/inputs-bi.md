# Looker and Power BI

Konstruct reads Looker's LookML and Power BI's semantic models as text and evaluates nothing in
them. Each Looker view and each Power BI table becomes an exposure that reads the warehouse columns
its fields name, so `impact` on a column reaches the dashboard fields built on it, and no others.

| Setting | What it sets |
|---------|--------------|
| `[looker] paths` | The LookML files or folders. Default: every `*.lkml` file |
| `[powerbi] paths` | The TMDL files or folders. Default: every `*.tmdl` file |

## Looker

Konstruct parses LookML files (`*.lkml`) with the `lkml` parser and never runs them.

### Views across files

- A refinement (`view: +orders`) adds to its view.
- A view that `extends` others takes their table and fields.
- An abstract view (`extension: required`) is a base for other views only.

### What each view reads

- Each view is an exposure.
- A view over a table (`sql_table_name`, or the view's own name) reads that table.
- A view over a derived table reads the tables its SQL reads.
- Each field reads the columns its SQL names as `${TABLE}.column`, in `sql`, `sql_start`, `sql_end`,
  `sql_latitude` and `sql_longitude`.
- A field also reads through the view's other fields (`${field}`, `${view.field}`, a dimension
  group's `${created_date}`), and through the fields a measure filters on.

### Warnings

- A table name built with Liquid or parameters.
- A native derived table.
- A field that reads a column the table does not have.

## Power BI

Konstruct reads semantic models saved as TMDL (`*.tmdl`), as a Power BI project keeps them under
`<name>.SemanticModel/definition/`. Files may be indented with tabs or spaces. No M or DAX is
evaluated.

### Tables

- Each table is an exposure named after its model and table, with its description.
- Automatic date tables are left out.

### The warehouse table a partition reads

A table reads the warehouse table its partition's source points to:

- **M navigation**: `Source{[Schema="dbo",Item="orders"]}` after `Sql.Database("server",
  "database")`, or `{[Name=...,Kind="Database"]}`, `{[Name=...,Kind="Schema"]}` and
  `{[Name=...,Kind="Table"]}` navigation (Snowflake, Databricks, BigQuery). The navigation may be
  direct or through a shared expression in `expressions.tmdl`.
- **Native query**: the tables a native query reads (`Value.NativeQuery` or `[Query="..."]`), in the
  connector's SQL dialect (T-SQL for SQL Server).
- **Direct Lake**: the partition's `schemaName` and `entityName`.
- **Incremental refresh**: the policy's `sourceExpression`.

### Columns, measures and calculated tables

- Each column reads the warehouse column its `sourceColumn` names.
- Measures, calculated columns and calculated tables read the columns their DAX names, resolved
  across the model:
  - `Table[Column]` on any table;
  - `[Measure]` through the columns that measure reads;
  - a calculated column through its own DAX.
- Names bound with `VAR` are not tables.
- A measures table built on other tables is an exposure of their columns.

### Warnings

- A partition with no warehouse table.
- A native query that reads no table.
- A column the table does not have.

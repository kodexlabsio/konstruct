# SSIS

Konstruct reads SQL Server Integration Services packages as XML and never runs them. Each package
becomes a `dag` and each executable a `task`, ordered by precedence constraints. Data Flow tasks give
the tables their destinations write column lineage and a formula for each column, so `trace`,
`impact`, `explain` and `identity` follow them as they follow SQL.

## Run it

Build in the repository that holds the SSIS project:

```text
$ konstruct build
  ssis      LoadCustomers.dtsx  LoadCustomers
  ssis      LoadSales.dtsx      LoadSales

  graph     2 dags, 7 tables, 4 tasks; 22 columns
  warnings  1
            - ssis: LoadCustomers.dtsx: LoadCustomers.Load Customers: Clean Names: Script Component is not read; reads name, email and writes name_clean

$ konstruct impact orders.price
Downstream of orders.price (table)
3 columns, 3 relations and 2 tasks downstream.

Lineage
  orders.price                                              table
  `- LoadSales.Load Sales.OLE DB Source.price  direct       table  via LoadSales.Load Sales
     `- segment_revenue.revenue                transformed  table  via LoadSales.Load Sales
        `- daily_summary.revenue               transformed  table  via LoadSales.Refresh Summary
```

Here a Data Flow task reads `orders` through an OLE DB source and writes `segment_revenue`, and an
Execute SQL Task then builds `daily_summary` from it.

## Files Konstruct reads

| File | What is read |
|------|--------------|
| `.dtsx` | Packages, in the 2012 format and later. Packages saved as UTF-16 are read |
| `.conmgr` | The project's connection managers |
| `Project.params` | The project's parameters |
| `.dtproj` | The project file |

- A document type declaration in a package is refused, so no entity is declared, expanded or
  fetched.
- To read only some files or directories, list them:

```toml
[ssis]
paths = ["etl/"]
```

### Names

- A task whose name another executable of the package also has is named by its place
  (`Sequence A/Data Flow Task`).
- Packages of one name in different folders are told apart by their path.
- A project's connection managers and `$Project::` parameters belong to the folder of the project
  (its `Project.params` and `.conmgr` files). Two projects that share a name for either do not read
  each other's.

### Parameters

- `$Project::` and `$Package::` parameters take the value the file holds as their design-time value.
- These have no value here, and what is built from them is a warning:
  - a sensitive parameter;
  - a parameter marked required (`DTS:Required="True"`), whose value a run is given;
  - a parameter an Execute Package task passes.

## What each component becomes

A data flow is followed through its components by lineage id. Every column has one, and a component
that makes a column gives it the formula of what it reads.

| Component | What Konstruct reads |
|-----------|----------------------|
| OLE DB, ADO.NET, ODBC and Flat File source | A table (`OpenRowset`, `TableOrViewName`, `TableName`, or a variable that holds a literal), or a SQL command analysed as T-SQL. The database is the connection manager's `Initial Catalog`; a project connection manager is found by its id |
| Derived Column | The expression, as SQL. See [Derived Column expressions](#derived-column-expressions) |
| Data Conversion | A cast to the column's type |
| Lookup | The reference table (or the command's table), the columns it copies or replaces, and the join columns, which decide the rows |
| Merge Join, Union All, Merge | The columns of each input that an output column is made from. An input column is named by its reference id as well as by lineage id. A Merge Join's sort keys decide the rows. A Union All column has a formula only when every input gives it the same one |
| Aggregate | `GROUP BY`, `COUNT`, `COUNT(*)`, `COUNT DISTINCT`, `SUM`, `AVG`, `MIN` and `MAX`, by the numbers SSIS saves them as (0 to 7 in that order). Any other number keeps the columns read and has no formula |
| Conditional Split | Its conditions decide the rows of every destination below it |
| Character Map, Copy Column | Upper and lower case are `UPPER` and `LOWER`, in place or as a new column. Other mappings keep the columns read and no formula |
| Sort, Multicast, Row Count, Sampling | Columns pass on under their names |
| OLE DB Command | The statement is SQL the task runs, with `?` read as `NULL`. Its columns pass on |
| OLE DB, ADO.NET, ODBC, SQL Server and Flat File destination | The table the destination writes, and for each column the formula it holds |
| Script Component | Opaque: a warning with its input and output columns. Its output columns read every input column and have no formula |
| Any other component | A warning that it is not followed. Its output columns read every input column and have no formula |

### Derived Column expressions

- Columns are named by lineage id.
- Translated to SQL: arithmetic, `?:` as `CASE`, casts (`(DT_WSTR, 50)`), string, maths and date
  functions (a function may be written in brackets, `[UPPER](...)`), and variables and parameters
  that hold a literal.
- `+` of strings is `||`, so a `NULL` makes the whole `NULL`. `?:` with a `NULL` condition is `NULL`.
- String escapes are SSIS's: `\a`, `\b`, `\f`, `\n`, `\r`, `\t`, `\v`, `\"`, `\\` and `\xHHHH`. Any
  other escape makes an expression that cannot be read.

### A column replaced on one path

- A column a Derived Column replaces has the new formula in the components below it, on that path
  only.
- Another branch of a Multicast or Conditional Split keeps the old formula.
- A Union All or destination reached by both branches reads the columns of each input in turn.
- Where a component is not below the one that replaces the column, the column keeps what both read
  and has no formula.

## What each executable becomes

| Executable | What Konstruct reads |
|------------|----------------------|
| Execute SQL Task | The statement, direct or from a variable that holds a literal, analysed as T-SQL. `?` markers are read as `NULL` |
| Execute Package Task | Runs the package it names. A parameter it assigns is not the child's default |
| Expression Task | Its assignments (`@[User::Name] = ...`) make a variable one whose value is not its design-time default, so what is built from it is a warning |
| Sequence, For Loop and Foreach Loop containers | The tasks inside them |
| Script Task | Opaque, with a warning |

## Limits

Each of these is a build warning, and the lineage stops there:

- a connection whose string, server or catalogue is set by an expression, and anything read or
  written through it;
- a property of a component or of an Execute SQL Task set by a property expression
  (`[Source].[OpenRowset]`, `SqlStatementSource`). The value in the file is not what runs, so it is
  not read;
- a table or query that is a variable holding no literal;
- a variable a loop, a result binding, a script or a for loop assigns, since its value in the file
  is not what runs;
- a variable declared in two scopes;
- a SQL file connection;
- an expression that cannot be read;
- Script Tasks and Script Components, with the columns a component reads and writes;
- a destination whose table is not a literal.

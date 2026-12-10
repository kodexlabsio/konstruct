# Alteryx

Konstruct reads Alteryx workflows (`*.yxmd`), analytic apps (`*.yxwz`) and macros (`*.yxmc`) as XML and never runs them. Each workflow or app is a task in the graph. Each table or file it writes gets columns, column lineage and a formula, so `trace`, `impact`, `explain`, the formula identity test and the review of a change work on what Alteryx builds as they do on a dbt model.

```text
$ konstruct build
  alteryx   customer_master.yxmd    13 tools, 2 written
  alteryx   revenue_by_region.yxmd  10 tools, 2 written
  alteryx   macros/mask_email.yxmc  macro, used by 1 workflow

$ konstruct explain analytics.revenue_by_region.revenue
Formula of revenue_by_region.revenue

  = SUM(orders.amount - orders.discount)

Step by step (1)
  revenue_by_region.revenue = SUM(orders.amount - orders.discount)
      grouped by       file.csv.[data/customers.csv].region
      inner joined on  dbo.orders.customer_id = file.csv.[data/customers.csv].customer_id
      filtered by      orders.status <> 'cancelled'
```

## What Is Read

Konstruct turns each workflow into SQL, one statement for each table or file the workflow writes, with one query for each tool, and analyses that SQL as it analyses a dbt model. Where a workflow reads a table, the table is the same node the rest of the build holds, so lineage continues into and out of the workflow.

| Tool | How it is read |
|------|----------------|
| Input Data | A database table is a relation. A query is parsed as SQL, in the dialect of the connection. A CSV, Excel, JSON, Parquet, Avro, XML or Alteryx database file is a file relation, with the columns the tool lists |
| Text Input | Its fields, as columns with no source |
| Select | Renames, drops and retypes the fields it names, and keeps the rest where it keeps unknown fields. Where the fields of its input are not known, a field it drops or renames may still pass through, with a warning |
| Formula | Each formula is translated from Alteryx's expression language to a SQL expression: operators, `IF`, `ELSEIF`, `IIF`, `Switch`, `IsNull`, `IsEmpty`, `Contains` (which ignores case), `StartsWith`, `EndsWith` (`%` and `_` in the text are themselves), string, number and date functions and regular expressions. A function Konstruct does not translate stays a function of the fields it names, so lineage is kept. A field that reads one computed earlier in the same tool reads it as a column of its own step |
| Filter | Both outputs: the rows where the condition holds (True) and where it does not (False). A basic filter is read as the condition it builds |
| Join | The Left, Join and Right outputs, with the join fields and the fields each side keeps. A field of the right input with the name of one already kept is named `Right_<name>` |
| Union | By name, by position or by hand (read by name, with a warning) |
| Summarize | Group By, Sum, Count, Count Distinct, Min, Max, Avg, Concatenate and the like, as the aggregates they are. First and Last keep lineage to their field and no formula |
| Unique | The Unique output keeps the first row of each group of the fields it names; the Duplicate output keeps the others |
| Sort, Sample, Record ID | Read as the clauses they are. A Sample of the first rows of each group keeps every row, with a warning |
| Append Fields | A cross join of its two inputs |
| Transpose | A `Name` and a `Value` column made from the data fields it names, each value from its own field |
| Cross Tab | One column for the output columns that data values name, with a warning |
| Multi-Row Formula | Read with the previous and next row (`LAG`, `LEAD`) of the fields the tool receives and marked row dependent; a formula that reads another row of a field it does not receive (a running total reads its own new field) keeps lineage to the fields it names and no formula: a column that reads other rows is listed under the workflow's `row_dependent` attribute and is not equal to a formula over one row |
| Output Data | A database table or a file, written with the columns that reach it |
| In-DB tools | Connect In-DB, Select, Filter, Formula and Write Data In-DB (`LockInGui.*`) are read as the SQL they stand for; the other In-DB tools are opaque |
| Macros | A macro whose file (`*.yxmc`) is in the repository is expanded where the workflow uses it, with its inputs and outputs connected by name, or by place where the names differ and as many are connected as the macro has; an input with no stream has none. Macros that use macros are expanded to six levels |
| Browse, Comment, Text Box, Tool Container | Ignored: they hold no data |

A workflow is read with the dialect of its connections (Snowflake, SQL Server, Postgres, Oracle and others are named by the connection's driver or string) and the credentials in a connection are never kept: text before `|||`, and any text that holds a `key=value;` string, a `password=` or `pwd=`, or `user:password@host`, is never written to a table name, a file name, a warning or the graph.

## What Is a Warning

- A tool that Konstruct does not read is opaque: Python, R, Run Command and any other tool not listed above. Its output columns are those Alteryx recorded; a column of the same name as an input column passes through, and the others are computed from every column the tool receives, so `impact` is conservative and never misses a dependency. The warning names the tool and lists its columns.
- A macro whose `.yxmc` file is not in the repository is opaque, with a warning that names the file. So is one whose name two files of the repository share, when the path the tool gives does not say which.
- A tool with several inputs that is not read is computed from all of them.
- A connection string with no table or query (it may hold a password) is never read as a file, and is not quoted.
- A connection that leaves a tool by an anchor the tool has no output of is not followed, with a warning. A Union by position reads its inputs in the order of their connection numbers (`#1`, `#2`).
- An app's Action tool replaces settings of other tools when the app runs, which is not read: it is a warning.
- A workflow that makes more than 32 MiB of SQL, or that with its macros is more than 64 MiB of XML, is refused with a warning.
- A formula that cannot be translated keeps lineage to the fields it names and is a warning.
- A Cross Tab whose output columns are named by data values, a Join that pairs records by position (read as a cross join) and a Union that maps fields by hand (read by name) are read as stated, with a warning.
- A file that is not Alteryx XML, that has a document type declaration, or is larger than 128 MiB, nested more than 128 levels deep or holds more than four million nodes is refused with a warning; the other files are read.

## Configuration

By default every `*.yxmd`, `*.yxwz` and `*.yxmc` file in the repository is read. To read only some:

```toml
[alteryx]
paths = ["workflows/"]
```

A macro is found among the files read: by its path from the workflow that names it, else by its path from the root of the repository, else by its file name where only one file has it. A workflow's task id is `alteryx.task.<path>`, with its suffix, so `a.yxmd` and `a.yxwz` are two tasks; files whose ids come out the same are read once, with a warning.

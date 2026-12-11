# Alteryx

Konstruct reads Alteryx workflows, analytic apps and macros as XML and never runs them. Each workflow
or app becomes a `task`. Each table or file it writes gets columns, column lineage and a formula, so
`trace`, `impact`, `explain`, the formula identity test and the review of a change work on what
Alteryx builds as they do on a dbt model.

## Run it

Build in the repository that holds the workflows:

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

Konstruct turns each workflow into SQL, one statement for each table or file the workflow writes,
with one query for each tool, and analyses that SQL as it analyses a dbt model. A table the workflow
reads is the same node the rest of the build holds, so lineage continues into and out of the
workflow.

## Files Konstruct reads

| File | What it is |
|------|------------|
| `*.yxmd` | Workflows |
| `*.yxwz` | Analytic apps |
| `*.yxmc` | Macros |

By default every such file in the repository is read. To read only some:

```toml
[alteryx]
paths = ["workflows/"]
```

- A workflow's task id is `alteryx.task.<path>`, with its suffix, so `a.yxmd` and `a.yxwz` are two
  tasks. Files whose ids come out the same are read once, with a warning.
- A macro is found among the files read: by its path from the workflow that names it, else by its
  path from the root of the repository, else by its file name where only one file has it.

### Connections and credentials

- A workflow is read in the SQL dialect of its connections. Snowflake, SQL Server, Postgres, Oracle
  and others are named by the connection's driver or string.
- The credentials in a connection are never kept. Text before `|||`, and any text that holds a
  `key=value;` string, a `password=` or `pwd=`, or `user:password@host`, is never written to a table
  name, a file name, a warning or the graph.

## What each tool becomes

| Tool | How it is read |
|------|----------------|
| Input Data | A database table is a relation. A query is parsed as SQL, in the dialect of the connection. A CSV, Excel, JSON, Parquet, Avro, XML or Alteryx database file is a file relation, with the columns the tool lists |
| Text Input | Its fields, as columns with no source |
| Select | Renames, drops and retypes the fields it names, and keeps the rest where it keeps unknown fields |
| Formula | Each formula, translated to SQL. See [Formulas](#formulas) |
| Filter | Both outputs: the rows where the condition holds (True) and where it does not (False). A basic filter is read as the condition it builds |
| Join | The Left, Join and Right outputs, with the join fields and the fields each side keeps. A field of the right input with the name of one already kept is named `Right_<name>` |
| Union | By name, by position or by hand (read by name, with a warning) |
| Summarize | Group By, Sum, Count, Count Distinct, Min, Max, Avg, Concatenate and the like, as the aggregates they are. First and Last keep lineage to their field and no formula |
| Unique | The Unique output keeps the first row of each group of the fields it names; the Duplicate output keeps the others |
| Sort, Sample, Record ID | Read as the clauses they are |
| Append Fields | A cross join of its two inputs |
| Transpose | A `Name` and a `Value` column made from the data fields it names, each value from its own field |
| Cross Tab | One column for the output columns that data values name, with a warning |
| Multi-Row Formula | Read with the previous and next row of the fields it receives, and marked row dependent. See [Multi-Row Formula](#multi-row-formula) |
| Output Data | A database table or a file, written with the columns that reach it |
| In-DB tools | Connect In-DB, Select, Filter, Formula and Write Data In-DB (`LockInGui.*`) are read as the SQL they stand for. The other In-DB tools are opaque |
| Macros | Expanded where the workflow uses them. See [Macros](#macros) |
| Browse, Comment, Text Box, Tool Container | Ignored: they hold no data |

### Formulas

- Each formula is translated from Alteryx's expression language to a SQL expression.
- Translated: operators, `IF`, `ELSEIF`, `IIF`, `Switch`, `IsNull`, `IsEmpty`, `Contains` (which
  ignores case), `StartsWith`, `EndsWith` (`%` and `_` in the text are themselves), string, number
  and date functions, and regular expressions.
- A function Konstruct does not translate stays a function of the fields it names, so lineage is
  kept.
- A field that reads one computed earlier in the same tool reads it as a column of its own step.

### Multi-Row Formula

- The tool is read with `LAG` and `LEAD` over the fields it receives, and marked row dependent.
- A formula that reads another row of a field it does not receive keeps lineage to the fields it
  names and no formula. A running total, which reads its own new field, is one.
- A column that reads other rows is listed under the workflow's `row_dependent` attribute. It is not
  equal to a formula over one row.

### Macros

- A macro whose file (`*.yxmc`) is in the repository is expanded where the workflow uses it.
- Its inputs and outputs are connected by name, or by place where the names differ, as many as the
  macro has.
- An input with no stream has none.
- Macros that use macros are expanded to six levels.

## Limits

### Opaque tools

- A tool Konstruct does not read is opaque: Python, R, Run Command and any other tool not listed
  above. The warning names the tool and lists its columns.
- An opaque tool's output columns are those Alteryx recorded. A column with the name of an input
  column passes through, and the others are computed from every column the tool receives, so
  `impact` is conservative and misses no dependency.
- An opaque tool with several inputs is computed from all of them.
- A macro whose `.yxmc` file is not in the repository is opaque, with a warning that names the file.
  So is one whose name two files of the repository share, when the path the tool gives does not say
  which.
- An app's Action tool replaces settings of other tools when the app runs, which is not read. It is a
  warning.

### Read as stated, with a warning

- A Cross Tab whose output columns are named by data values.
- A Join that pairs records by position, read as a cross join.
- A Union that maps fields by hand, read by name.
- A Select whose input fields are not known: a field it drops or renames may still pass through.
- A Sample of the first rows of each group keeps every row.
- A formula that cannot be translated keeps lineage to the fields it names.

### Connections

- A connection that leaves a tool by an anchor the tool has no output of is not followed, with a
  warning.
- A Union by position reads its inputs in the order of their connection numbers (`#1`, `#2`).
- A connection string with no table or query (it may hold a password) is never read as a file, and
  is not quoted.

### Size limits

- A workflow that makes more than 32 MiB of SQL, or that with its macros is more than 64 MiB of XML,
  is refused with a warning.
- A file that is not Alteryx XML, has a document type declaration, is larger than 128 MiB, is nested
  more than 128 levels deep or holds more than four million nodes is refused with a warning. The
  other files are read.

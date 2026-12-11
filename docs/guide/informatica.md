# Informatica PowerCenter

Konstruct reads Informatica PowerCenter repository exports and never runs a mapping. Each mapping
becomes a `task`; each session that runs it is a task, and each workflow that schedules it a `dag`.
Each table a mapping loads gets columns, column lineage and a formula, so `trace`, `impact`,
`explain`, the formula identity test and the review of a change work on what PowerCenter builds as
they do on a dbt model.

## Run it

Build in the repository that holds the exports:

```text
$ konstruct build
  informatica  sales_dw.xml  2 mappings, 1 workflow, 3 targets loaded

$ konstruct explain fct_region_revenue.region
Formula of fct_region_revenue.region

  = customers.region

Step by step (1)
  fct_region_revenue.region = customers.region
      grouped by      customers.region
      left joined on  customers.cust_id = orders.cust_id
      filtered by     CASE orders.status WHEN 'P' THEN 'PAID' WHEN 'S' THEN 'SHIPPED' ELSE 'OPEN' END = 'PAID'
      filtered by     orders.status <> 'X'
```

Konstruct turns each mapping into SQL, one statement for each target it loads, and analyses that SQL
as it analyses a dbt model. A source or a target is a table named as the export names it, in the SQL
dialect of the source's database type, so the tables join the rest of the graph.

## Files Konstruct reads

Konstruct reads XML exports with a `POWERMART` root, as Repository Manager and `pmrep` write them. By
default every XML file that starts with a `POWERMART` element is read. To read only some:

```toml
[informatica]
paths = ["informatica/exports/"]
```

- The build reads and watches only an XML file that holds `<POWERMART` in its first 4 KiB. Any other
  file is not an export and is left alone.
- The document type declaration `pmrep` writes (`<!DOCTYPE POWERMART SYSTEM "powrmart.dtd">`) is
  accepted, and nothing it names is fetched.
- A workflow, task, session or mapping defined twice (in two exports of one folder) is read once,
  with a warning.

## What each transformation becomes

| Part of the export | How it is read |
|--------------------|----------------|
| Source Qualifier | The source's fields. A SQL override is parsed as SQL, and a user-defined join, source filter and `SELECT DISTINCT` become the conditions they are |
| Expression | Each output port's expression, translated to SQL. See [Expressions](#expressions) |
| Variable ports | Set in order. See [Variable ports](#variable-ports) |
| Filter, Router | A filter condition, and each router group's condition and its default group, apply to the rows that flow on |
| Joiner | Master and detail sides joined on its condition, with the join type. A filter or lookup before a side applies to that side, so an outer join keeps the rows it keeps |
| Lookup | A join or subquery on the lookup source. See [Lookups](#lookups) |
| Aggregator | The group-by ports and the aggregate expressions, including the filtered form `SUM(x, condition)`. With no group-by port, a port that only passes a value on holds the last row's |
| Sorter | Its rows and ports pass through |
| Update Strategy | Its ports pass through. When its expression can give `DD_DELETE` or `DD_REJECT`, the rows it gives them are not loaded |
| Union | Each input group stacked in the output group |
| Normalizer | Read, and the columns it produces are marked `normalized` on the mapping's task. An output takes the inputs of its name, with the `_in1`, `_in2` the designer adds to repeated ones |
| Sequence Generator | `NEXTVAL` and `CURRVAL` are generated values with no source, marked `row_dependent` on the mapping's task |
| Mapplets | Expanded where a mapping uses them, with their input and output ports connected |
| Reusable transformations, shortcuts | A reusable transformation of the folder is read where a mapping uses it. A shortcut to a source, target or transformation of the export is read as the object it refers to, and a source or target shortcut is the table of that object |
| Targets | Each target table, with the columns that reach it |
| Sessions, workflows | A workflow is a DAG. Each task instance in it (a session, a command, an email) is a task, and each link is a `precedes` edge that keeps its condition. A session task runs the mapping task it names |

### Expressions

- Each output port's expression is translated from the transformation language to SQL.
- Translated: `IIF`, `DECODE`, `ISNULL`, `TO_CHAR`, `TO_DATE`, `LTRIM`, `RTRIM`, `SUBSTR`, `INSTR`,
  `REPLACESTR`, `REG_REPLACE`, `CONCAT` and `||`, maths and date functions, `SYSDATE` and
  `$$PARAMETER` values.
- In `||`, a missing value is nothing to join. `+` and `-` bind tighter than `||`, which binds
  tighter than a comparison, as in PowerCenter.
- `FIRST` and `LAST` keep lineage to the port they name and no formula, since the order of the rows
  is not known.
- A function Konstruct does not translate stays a function of the ports it names, so lineage is
  kept.

### Variable ports

- Ports are set in order: input ports, then variables in the order listed, then outputs.
- A variable that reads itself, or one listed after it, holds a value of the row before. It is
  marked `row_dependent` on the mapping's task, its formula is not kept, and a warning names it.

### Lookups

- A connected lookup is a left join of the lookup source on the lookup condition. A SQL override is
  the source.
- An unconnected lookup (`:LKP.name(...)`) is a subquery on the condition.
- Where the source has several rows for a key, the join, or the subquery, reads every matching row.
  PowerCenter returns the one its multiple-match policy names.

## Limits

### Opaque transformations

- A transformation of a type Konstruct does not read (Java, Custom, Stored Procedure and others) is
  opaque. Ports of the same name pass through, and the others are computed from every input port.
  The warning names the transformation.
- An instance whose definition is not in the export is a warning, and nothing it makes is known.
- A Joiner whose condition is not read is opaque, with a warning.
- A Router group or a lookup whose condition is not translated is opaque, with lineage to the ports
  it names, and a warning.

### Expressions and ports

- An expression that cannot be translated keeps lineage to the ports it names, with a warning.
- A port built from other ports so many times over that it is larger than 8 KiB is cut. It is not
  read, and a port that reads it sees only its name, with a warning.
- An input port that nothing feeds is `NULL`, as PowerCenter reads it, with a warning.
- A Normalizer output that finds no input of its name (apart from the generated keys `GK_` and
  `GCID_`) is a warning.
- Both sides of a Joiner that read the same upstream are not told apart, with a warning.

### Sessions

- What a session sets on a transformation takes the place of the mapping's setting when it runs:
  a SQL query, a source filter, a user defined join, a target table name, a table name prefix or an
  owner name. Konstruct reads the mapping's setting, and each such session setting is a warning on
  the mapping.
- Parameter files are not read, so `$$PARAMETER` stays a parameter.

### Size and shape

- A Source Qualifier SQL override with more than one statement is not read, with a warning.
- A mapping in a loop of connectors is not read in full, with a warning.
- A mapping or an export that makes more than 32 MiB of SQL is not read, with a warning.
- An export that declares entities in a document type, is larger than 128 MiB, is nested more than
  128 levels deep or holds more than four million nodes is refused with a warning. The other files
  are read.

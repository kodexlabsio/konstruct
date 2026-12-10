# Informatica PowerCenter

Konstruct reads Informatica PowerCenter repository exports (XML with a `POWERMART` root, as Repository Manager and `pmrep` write them) and never runs a mapping. Each mapping is a task; each session that runs it and each workflow that schedules it is a task or a DAG too. Each table a mapping loads gets columns, column lineage and a formula, so `trace`, `impact`, `explain`, the formula identity test and the review of a change work on what PowerCenter builds as they do on a dbt model.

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

## What Is Read

Konstruct turns each mapping into SQL, one statement for each target it loads, and analyses that SQL as it analyses a dbt model. A source or a target is a table named as the export names it, in the SQL dialect of the source's database type, so the tables join the rest of the graph.

| Part of the export | How it is read |
|--------------------|----------------|
| Source Qualifier | The source's fields; a SQL override is parsed as SQL, and a user-defined join, source filter and `SELECT DISTINCT` become the conditions they are |
| Expression | Each output port's expression is translated from the transformation language to SQL: `IIF`, `DECODE`, `ISNULL`, `TO_CHAR`, `TO_DATE`, `LTRIM`, `RTRIM`, `SUBSTR`, `INSTR`, `REPLACESTR`, `REG_REPLACE`, `CONCAT` and `\|\|` (a missing value is nothing to join; `+` and `-` bind tighter than `\|\|`, which binds tighter than a comparison, as in PowerCenter), math and date functions, `SYSDATE` and `$$PARAMETER` values. `FIRST` and `LAST` keep lineage to the port they name and no formula, since the order of the rows is not known. A function Konstruct does not translate stays a function of the ports it names, so lineage is kept |
| Variable ports | Ports are set in order: input ports, then variables in the order listed, then outputs. A variable that reads itself or one listed after it holds a value of the row before: it is marked `row_dependent` on the mapping's task, its formula is not kept, and a warning names it |
| Filter, Router | A filter condition, and each router group's condition and its default group, apply to the rows that flow on |
| Joiner | Master and detail sides joined on its condition, with the join type; a filter or lookup before a side applies to that side, so an outer join keeps the rows it keeps. A condition that is not read makes the joiner opaque, with a warning |
| Lookup | Connected lookups are a left join of the lookup source on the lookup condition; a SQL override is the source. Where the source has several rows for a key, the join has several rows, where PowerCenter returns the one its multiple-match policy names. Unconnected lookups (`:LKP.name(...)`) are a subquery on the condition, which reads every row of the source that matches, where PowerCenter returns one by its multiple-match policy |
| Aggregator | The group-by ports and the aggregate expressions, including the filtered form `SUM(x, condition)`. With no group-by port, a port that only passes a value on holds the last row's |
| Sorter | Its rows and ports pass through |
| Update Strategy | Its ports pass through; when its expression can give `DD_DELETE` or `DD_REJECT`, the rows it gives them are not loaded |
| Reusable transformations, shortcuts | A reusable transformation of the folder is read where a mapping uses it, and a shortcut to a source, target or transformation of the export is read as the object it refers to, and a source or target shortcut is the table of that object. An instance whose definition is not in the export is a warning, and nothing it makes is known |
| Union | Each input group stacked in the output group |
| Normalizer | Read, and the columns it produces are marked `normalized` on the mapping's task. An output takes the inputs of its name, with the `_in1`, `_in2` the designer adds to repeated ones; an output that finds none (apart from the generated keys `GK_` and `GCID_`) is a warning |
| Sequence Generator | `NEXTVAL` and `CURRVAL` are generated values with no source, marked `row_dependent` on the mapping's task |
| Mapplets | Expanded where a mapping uses them, with their input and output ports connected |
| Targets | Each target table, with the columns that reach it |
| Sessions, workflows | A workflow is a DAG; each task instance in it (a session, a command, an email) is a task, and each link is a `precedes` edge that keeps its condition. A session task runs the mapping task it names |

## What Is a Warning

- A transformation of a type Konstruct does not read (Java, Custom, Stored Procedure and others) is opaque: ports of the same name pass through and the others are computed from every input port. The warning names the transformation.
- An expression that cannot be translated keeps lineage to the ports it names and is a warning.
- A Source Qualifier SQL override with more than one statement is not read, with a warning.
- A mapping in a loop of connectors is not read in full, with a warning.
- A port built from other ports so many times over that it is larger than 8 KiB is cut: it is not read, and a port that reads it sees only its name, with a warning. A mapping or an export that makes more than 32 MiB of SQL is not read, with a warning.
- An input port that nothing feeds is NULL, as PowerCenter reads it, with a warning. A Router group or a lookup whose condition is not translated is opaque with lineage to the ports it names, with a warning.
- What a session sets on a transformation (a SQL query, a source filter, a user defined join, a target table name, a table name prefix or an owner name) takes the place of the mapping's, which is what is read: each such setting is a warning on the mapping.
- Both sides of a Joiner that read the same upstream are not told apart, with a warning.
- A workflow, task, session or mapping defined twice (in two exports of one folder) is read once, with a warning.
- A file that does not have a `POWERMART` root is not an export and is left alone: the build reads and watches only an XML file that holds `<POWERMART` in its first 4 KiB. The document type declaration `pmrep` writes (`<!DOCTYPE POWERMART SYSTEM "powrmart.dtd">`) is accepted and nothing it names is fetched. An export that declares entities in a document type, is larger than 128 MiB, nested more than 128 levels deep or holds more than four million nodes is refused with a warning; the other files are read.

## Configuration

By default every XML file that starts with a `POWERMART` element is read. To read only some:

```toml
[informatica]
paths = ["informatica/exports/"]
```

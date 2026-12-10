# SSIS

Konstruct reads SQL Server Integration Services packages (`.dtsx`, the 2012 format and later), the
project's connection managers (`.conmgr`) and parameters (`Project.params`) as XML, and never runs them. Each
package is a `dag` and each executable a `task`, ordered by precedence constraints. Data Flow tasks
give the tables their destinations write column lineage and a formula for each column, so `trace`,
`impact`, `explain` and `identity` follow them as they follow SQL. A DTD in a package is refused,
so no entity is declared, expanded or fetched.

`[ssis] paths` in `konstruct.toml` names files or directories instead of discovering them. Packages
saved as UTF-16 are read. A task whose name another executable of the package also has is named by its
place (`Sequence A/Data Flow Task`), and packages of one name in different folders are told apart by their path.
A project's connection managers and `$Project::` parameters belong to the folder of the project (its
`Project.params` and `.conmgr` files), so two projects that share a name for either do not read each other's.
`$Project::` and `$Package::` parameters take the value the file holds as their design-time value, except one that
is sensitive or marked required (`DTS:Required="True"`), whose value a run is given, and one an Execute Package task
passes: those have no value here, and what is built from them is a warning.

## Data flows

A data flow is followed through its components by lineage id: every column has one, and a component that makes a
column gives it the formula of what it reads.

| Component | What Konstruct reads |
|-----------|---------------------|
| OLE DB, ADO.NET, ODBC and Flat File source | A table (`OpenRowset`, `TableOrViewName`, `TableName`, or a variable that holds a literal), or a SQL command analysed as T-SQL. The database is the connection manager's `Initial Catalog`; a project connection manager is found by its id |
| Derived Column | The expression, with its columns named by lineage id, as SQL: arithmetic, `?:` as `CASE`, casts (`(DT_WSTR, 50)`), string, maths and date functions (a function may be written in brackets, `[UPPER](...)`), and variables and parameters that hold a literal. A column it replaces has the new formula in the components below it on that path only: another branch of a Multicast or Conditional Split keeps the old one, and a Union All or destination reached by both reads the columns of each input in turn. Where a component is not below the one that replaces the column, the column keeps what both read and has no formula. `+` of strings is `||`, so a `NULL` makes the whole `NULL`; `?:` with a `NULL` condition is `NULL`. String escapes are SSIS's: `\a`, `\b`, `\f`, `\n`, `\r`, `\t`, `\v`, `\"`, `\\` and `\xHHHH`; any other is an expression that cannot be read |
| Data Conversion | A cast to the column's type |
| Lookup | The reference table (or the command's table), the columns it copies or replaces, and the join columns, which decide the rows |
| Merge Join, Union All, Merge | The columns of each input that an output column is made from, an input column named by its reference id as well as by lineage id; a Merge Join's sort keys decide the rows. A Union All column has a formula only when every input gives it the same one |
| Aggregate | `GROUP BY`, `COUNT`, `COUNT(*)`, `COUNT DISTINCT`, `SUM`, `AVG`, `MIN` and `MAX`, by the numbers SSIS saves them as (0 to 7 in that order); any other number keeps the columns read and has no formula |
| Conditional Split | Its conditions decide the rows of every destination below it |
| Character Map, Copy Column | Upper and lower case are `UPPER` and `LOWER`, in place or as a new column; other mappings keep the columns read and no formula |
| Sort, Multicast, Row Count, Sampling | Columns pass on under their names |
| OLE DB Command | The statement is SQL the task runs, with `?` read as `NULL`; its columns pass on |
| OLE DB, ADO.NET, ODBC, SQL Server and Flat File destination | The table the destination writes, and for each column the formula it holds |
| Script Component | Opaque: a warning with its input and output columns. Its output columns read every input column and have no formula |
| Any other component | A warning that it is not followed. Its output columns read every input column and have no formula |

## Other executables

An Expression Task's assignments (`@[User::Name] = ...`) make a variable one whose value is not its design-time default, so what is built from it is a warning. An Execute SQL Task's statement, direct or from a variable that holds a literal, is analysed as T-SQL; `?` markers are read as `NULL`. An Execute
Package Task runs the package it names; a parameter it assigns is not the child's default. Sequence, For Loop and Foreach Loop containers hold the tasks inside them. A Script Task is
opaque and is a warning.

## What is a warning

- a connection whose string, server or catalog is set by an expression, and anything read or written through it;
- a property of a component or of an Execute SQL Task set by a property expression (`[Source].[OpenRowset]`,
  `SqlStatementSource`): the value in the file is not what runs, so it is not read;
- a table or query that is a variable holding no literal, a variable a loop, a result binding, a script or a for loop
  assigns (its value in the file is not what runs), a variable declared in two scopes, or a SQL file connection;
- an expression that cannot be read;
- Script Tasks and Script Components, with the columns a component reads and writes;
- a destination whose table is not a literal.

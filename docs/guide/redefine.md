# Redefining a term

A company decides that an active customer is one who ordered in the last 30 days, where it used to
be 90, or that revenue leaves out refunds. The quantity is computed in a dbt model, in SQL an Airflow
DAG runs, in a LookML measure, in a Power BI measure and under other names besides. Each has to
change together or the numbers disagree. `konstruct redefine` takes the new meaning once, rewrites
every place that computes the term, and proves each rewrite before anything is written.

## Plan a redefinition

```text
$ konstruct redefine "active customers" --where "order_date >= current_date - 30"
Redefine Active customers
  where    the filter of the term
           now: order_date >= current_date - 30
           was: order_date >= CURRENT_DATE - 90
  found    3 implementation(s), 1 by meaning under another name; 1 similar and left alone

rewritten
  model.redefine_stack.active_users_90d#active_users_90d  [jinja sql]  models/active_users_90d.sql:7
    found by meaning, under another name
    proof    its formula is identical to the new definition
             now:  COUNT(DISTINCT CASE WHEN order_date >= CURRENT_DATE - 30 THEN customer_id END)
             want: COUNT(DISTINCT CASE WHEN order_date >= CURRENT_DATE - 30 THEN customer_id END)
             identity test error bound 8.5e-46
  table.redefine_stack.reporting.active_customers#active_customers  [airflow sql]  dags/sql/active_customers.sql:6
    found by binding and meaning
    ...
  looker.view.orders#active_customers  [lookml]  looker/orders.view.lkml:11
    found by meaning
    ...

similar, not changed
  table.redefine_stack.reporting.recent_orders#recent_orders  [airflow sql]  dags/sql/recent_orders.sql:5
    it has a condition of the term, but computes another quantity

the definition of the term
  definitions.yml  definitions.yml:3
    rewritten, and it now states the new filter

downstream
  3 column(s) checked and unchanged, 2 change because they depend on a rewritten column
    model.redefine_stack.active_users_90d#active_users_90d  (rewritten)
    table.redefine_stack.reporting.active_customers#active_customers  (rewritten)
  numbers that move:
    looker.view.orders  looker/orders.view.lkml

searched
  columns of Airflow SQL (files, strings)  2
  columns of SQL files with Jinja          1
  LookML measures                          1
  Power BI measures                        0
  the term in definitions.yml              1
  not searched: notebooks and Spark code; dbt macros; ...

verdict  proved
```

The output is a certificate. It:

- **finds every implementation** of the term: the columns bound to it in `definitions.yml` or a
  glossary, and every column, LookML measure and Power BI measure whose formula is the same by the
  [formula identity test](conflicts.md#what-the-same-means), whatever it is called;
- **plans a text edit** for each, in that tool's own syntax, at the span of the condition or the
  expression. Every other byte of every file is left as it is, Jinja included;
- **proves each rewrite** by building the project before and after the edits in a temporary copy.
  Each rewritten formula must be identical to the new definition, and no column that does not
  depend on a rewritten one may change;
- **lists what moves**: the downstream columns that change, and the dashboards and exposures that
  read them;
- **says what it searched**: each input and how much of it, the measures it found and could not
  read, with file and line, and what it does not search.

Nothing is written to the project unless you ask for it.

## Give the new meaning

Give exactly one of:

| Option | Changes | Example |
|--------|---------|---------|
| `--where CONDITION` | The term's filter: the condition its rows must satisfy. Each condition of the term's definition (its `filters` in `definitions.yml`, or the conditions of the column it is bound to) is replaced, in each implementation, by the new one | `--where "order_date >= current_date - 30"` |
| `--formula EXPRESSION` | The term's formula: the expression of the select item that computes it | `--formula "sum(amount) - sum(refunds)"` |

The term is a name or synonym from `definitions.yml` or a glossary, with at least one bound column
that has a formula. A column such as `orders.amount` also works, and is then its own reference.

These are not supported in the new text:

- a subquery in `--where` or `--formula`;
- a window function (`OVER`) in `--formula`;
- a comment marker (`--`, or an unclosed `/*`).

A new condition that holds `OR` is written in parentheses where it is joined to others.

## Apply the change

| Option | Effect |
|--------|--------|
| `--patch FILE` | Write the unified diff to FILE, only when the verdict is proved |
| `--apply` | Write the files |
| `--json` | Print the certificate and the `diff` |

```text
$ konstruct redefine "active customers" --where "order_date >= current_date - 30" --patch redefine.diff
$ git apply redefine.diff
```

`--apply` is refused when:

- the verdict is not proved;
- the project is not a git repository, or has uncommitted changes to tracked files. This keeps the
  edits apart from yours, so `git checkout` can undo them;
- a file to write is not tracked by git (untracked or ignored), or is reached through a link;
- a file is not as it was when the redefinition was planned, so a later change is never written
  over.

Each file is written to a temporary file beside it and moved into place, keeping its mode.

## Read the verdict

| Verdict | Means | Exit status |
|---------|-------|-------------|
| **proved** | Every rewrite is proved (see [How the proof works](#how-the-proof-works)) | 0 |
| **not proved** | Some check failed. The problems are listed, and `--apply` writes nothing | 1 |
| **nothing changed** | Nothing could be rewritten | 1 |

Each implementation is reported with how it was found: by being bound to the term, by its formula,
or both. When only the formula showed it, the certificate says it goes by another name.

| Section | Lists |
|---------|-------|
| rewritten | Each implementation edited, with its proof |
| similar, not changed | Columns that share the term's condition (or, for `--formula`, its expression) but compute another quantity, such as a count of rows where the term counts customers. They are not touched |
| found, not rewritten | Implementations that cannot be rewritten exactly, with file and line (see [What is found but not rewritten](#what-is-found-but-not-rewritten)) |
| the definition of the term | The term's `filters` in `definitions.yml`, rewritten so the definition and the code agree |
| downstream | Columns checked and unchanged, columns that change because they depend on a rewritten one, and the numbers that move |
| searched | Each input searched, with a count, and what is not searched |

## Interfaces

| Interface | Use |
|-----------|-----|
| `konstruct redefine TERM` | As above. Exit status 0 when proved, 1 otherwise |
| MCP `redefine_plan` | `term`, `where` and `formula`, returning what `--json` gives. It writes nothing to the project, so an agent shows the `diff` and `verdict` to a person before anyone applies it |
| Python | `Project.redefine(term, where=..., formula=...)` returns a `Redefinition` with `certificate`, `diff`, `files`, `proved` and `apply()` |

## Details

### What counts as an implementation

An implementation is a column, a LookML measure or a Power BI measure that computes what the term's
bound column does: the same aggregate over the same rows.

- The conditions the rows run under are written into the aggregate before comparing.
  `COUNT(DISTINCT customer_id) ... WHERE order_date >= current_date - 90` and
  `COUNT(DISTINCT CASE WHEN order_date >= current_date - 90 THEN customer_id END)` are one.
- The comparison ignores how a file spells a column (an alias, a qualified name) and the order of
  operands, so `current_date - 90 <= o.order_date` is the same condition as
  `order_date >= current_date - 90`.
- Only an aggregate that skips NULL rows (`SUM`, `COUNT`, `MIN`, `MAX`, `AVG` and their kin) is
  compared. Only for those is a condition on the rows the same as a condition inside the aggregate.
- A term whose formula is not an aggregate, or is `ARRAY_AGG`, is refused with the reason.

### What it searches

The certificate's `searched` field names each input searched, with a count:

| Input | What is read |
|-------|--------------|
| Columns of SQL files, dbt models (Jinja included), and Airflow SQL files and strings | Every column of the built graph that has a formula that is an aggregate, with the conditions of its rows. The file that holds it is read for the conditions and the select item |
| LookML measures | Each measure's type and `sql:`, with the `${field}` references to the view's own dimensions written out, and its `filters: [field: "value"]` as conditions |
| Power BI measures | Each measure of a TMDL table as `CALCULATE(aggregate, filter, ...)` or a bare aggregate: `SUM`, `AVERAGE`, `MIN`, `MAX`, `COUNT`, `COUNTA`, `DISTINCTCOUNTNOBLANK` and `COUNTROWS` of the table, over the table's own columns, with filters that are comparisons, arithmetic and `TODAY()`, read as the SQL they resemble |
| `definitions.yml` | The term's `filters` |

Every LookML or Power BI measure that is read and cannot be compared is listed under `not_read`,
with its file, line and reason. The count of measures searched is the measures compared plus those
listed. A measure is not read when it is:

- a LookML measure that names a field of another view, or one that does not exist (a dimension group
  among them);
- a LookML measure with a `filters:` value that is a Looker filter expression (`-x`, `%x`, `a,b`,
  `90 days`, `before 2020`);
- a LookML measure filtered on a field that is not a string or a number, or on one that ignores case
  (`case_sensitive: no`, on the dimension or in any model);
- in a view that is refined elsewhere in the project (`view: +name`), extends another, or has no
  `sql_table_name` (a derived table);
- a DAX aggregate such as `DISTINCTCOUNT`, which counts a blank as a value where
  `COUNT(DISTINCT ...)` does not;
- a measure of more than one `CALCULATE`, or with a filter that is not a condition SQL states;
- in a file nested so deeply that its sites would repeat its text many times over.

A task whose SQL file the build could not parse, and a LookML or TMDL file it read no view or table
from, are listed there too, by file. The verdict does not cover what is not read.

It does not search, and the certificate names:

- notebooks and Spark code;
- dbt macros;
- a condition applied in a model before the one that holds the aggregate (a condition is rewritten
  only in the select that holds the aggregate it filters);
- a formula that is not an aggregate, or that keeps NULL rows;
- SQL files that no task, model or dbt project reads;
- a LookML explore's `sql_always_where` and `always_filter`;
- any tool that keeps no formula in the graph.

### What it can rewrite

| Where the implementation is | What is edited |
|-----------------------------|----------------|
| A dbt model, or a `.sql` file | The condition in the `WHERE`, or the select item that computes the term, at its span. Jinja around it is left as it is |
| A `.sql` file an Airflow task runs | The same, in the file the task names |
| SQL in a DAG file's string | The same, between the quotes, so the quoting is as the file has it. Only strings that hold their SQL byte for byte are edited: not an f-string, and not one with an escape |
| A LookML measure | The condition in its `sql:`. In `filters: [field: "value"]`, the value, when the new condition is another value of the same field (`status = 'refunded'`) |
| `definitions.yml` | The term's `filters`, so the definition and the code agree. Prose in `definition:` that states the old number is yours to change |

### How columns in the new text are written

Each column of `--where` and `--formula` is resolved against the select it is written into.

- **A column with a table** (`customers.tier`, or `raw.customers.tier` as the `FROM` writes it) names
  the table. Each file writes it with its own alias, quotes and case.
- An alias of one file (`c.tier`), a table the select does not read, or a schema other than the one
  the `FROM` names is not a table of another file. That implementation is found and not rewritten,
  and needs a change of its own.
- **A column with no table** is written with the table the old condition gives that column, or bare
  where the select reads one table.
- Where the select reads more than one table, or sees the tables of a select around it, a column
  with no table is refused: name the table.
- A bare column is also not written where an item of the same select has its name, which some
  dialects read in a `WHERE`.
- In `definitions.yml`, a table that the old filter does not use is dropped, so no file's alias is
  copied into the definition.

### When a select reads one table

A condition inside a SQL `SELECT` is rewritten only when its aggregate is in the same select. A
select reads one table only when:

- its `FROM` is exactly one table or subquery, with an alias at most, followed by the next clause;
- the `FROM` comes after the `SELECT`. A `FROM`-first select, as DuckDB and Hive write it, counts as
  reading more.

These count as reading more than one table, and a bare column of the new condition is not given a
table of its own:

- a `JOIN` of any kind, a comma, a bracketed join, `CROSS APPLY`, `LATERAL VIEW` or a table function;
- a select inside an expression (`IN (...)`, `EXISTS (...)`, a select item) or after `LATERAL` or
  `APPLY`, and every select inside one of those, because it sees the tables of the select around it.
  A CTE body and a derived table in a `FROM` do not, unless they are inside one;
- a Jinja call in the `FROM` that may write tables and joins. A Jinja expression names a table only
  as `source(...)`, `ref(...)` or `this`.

A Jinja statement (`{% if %}`) in the `FROM` is refused with its own reason, because it may add
tables.

### What is found but not rewritten

What cannot be rewritten exactly is reported as **found, not rewritten**, with its file and line, and
left alone:

- a condition built with Jinja (`{{ var('days') }}`);
- a condition that appears more than once in its file, that is in another select than the aggregate
  it filters, or that is not written out in it (it lives in a macro or another file);
- a `WHERE` that also filters columns that are not the term, since changing it would move them too;
- SQL that dialects read differently (a backslash before a quote, a `#` comment, a dollar-quoted
  string);
- a file larger than 8 MiB;
- a new condition that needs quoting the file's string cannot hold;
- a LookML filter given a condition that is not another value of its field, or a value that Looker
  reads as an expression (`-1`, `EU_WEST`, `%x`, `90 days`);
- a LookML measure's formula under `--formula`;
- under `--formula`, an aggregate that holds a condition of its own (`CASE WHEN`, `IF`,
  `FILTER (WHERE ...)`, an unknown function), which replacing the whole formula would drop;
- every Power BI measure (see [Power BI](#power-bi));
- a file that is outside the project or reached through a link. It is never read or written.

### Power BI

A Power BI measure is found and listed, with the file and line of its `CALCULATE` and the filter that
would replace its own. It is never edited, and no certificate is proved on a DAX rewrite. DAX differs
from SQL in ways a proof that read DAX back as SQL could not see:

- a blank is not NULL: `<>` and `<=` keep blank rows that the SQL condition drops;
- `=` on text ignores case;
- a filter added to `CALCULATE` replaces the report's own filters on its column.

So the edit is left to you.

### How the proof works

The verdict is **proved** when all of these hold:

- Every rewritten implementation's formula, read again from the project built after the edits, is
  identical by the identity test to the new definition. The new definition is the old one changed in
  the formula, and not in the text, so the proof does not rest on the edit.
- The identity test reads columns without their tables, so each condition and formula written into
  SQL is also read again from the file as written. Every column in it must resolve to the table and
  column that were asked for, through the select's own `FROM`, with quotes exact and case ignored only
  where unquoted. A column with no table must be in a select that reads one table and sees no other.
  A column that resolves anywhere else, or nowhere, is not proved.
- No column changed that neither is a rewritten one nor depends on one (or on the rows of its
  relation). A source column that a rewritten column started or stopped reading, and so is in only
  one of the two builds, is listed under `inputs` of the certificate's `downstream`, and not counted
  against it.
- The text outside the edits is byte for byte what it was.

The identity test is exact up to a stated bound on the error (see
[Finding conflicting definitions](conflicts.md#what-the-same-means)). A formula it does not find the
same comes with a witness of values or the function applied differently.

The two builds for the proof run in temporary copies of the project:

- dbt is not run and no warehouse is read, so the project is rebuilt from its files as
  `konstruct build --no-warehouse` reads them;
- links are copied as links, and DuckDB files are left out;
- nothing in the project is imported or executed;
- `konstruct redefine` and the MCP tool `redefine_plan` write only to those copies, which are
  removed afterwards.

# Redefining a Term

A company decides that an active customer is one who ordered in the last 30 days, not 90, or that revenue leaves out refunds. The quantity is computed in a dbt model, in SQL an Airflow DAG runs, in a LookML measure, in a Power BI measure and under other names besides, and each has to change together or the numbers disagree.

`konstruct redefine` takes the new meaning once and changes every place that computes the term:

```text
$ konstruct redefine "active customers" --where "order_date >= current_date - 30"
```

It

- **finds every implementation** of the term's current definition among the inputs it searches (listed under [What it searches](#what-it-searches)): the columns bound to the term in `definitions.yml` or a glossary, and every column, LookML measure and Power BI measure whose formula is the same by the [formula identity test](conflicts.md), whatever it is called;
- **plans a text edit** for each, in that tool's own syntax, at the span of the condition or the expression: SQL, Jinja SQL, the SQL in an Airflow DAG's strings or in a `.sql` file it runs, and a LookML measure's `sql:` and `filters:`. A Power BI measure is found and reported, with the filter that would replace its own, and is not edited (see [Power BI](#power-bi)). Every other byte of every file is left as it is, Jinja included;
- **proves each rewrite** by building the project before and after the edits in a temporary copy, and checking that each rewritten formula is identical to the new definition, and that no column that does not depend on a rewritten one has changed;
- **lists what moves**: the downstream columns that change, and the dashboards and exposures that read them;
- **says what it searched**: the certificate names each input searched and how much of it, lists the measures it found and could not read, with file and line, and states what it does not search.

Nothing is written to the project unless you ask: `--patch FILE` writes the unified diff, and `--apply` writes the files.

## The new meaning

Give exactly one of:

| Option | Changes | Example |
|--------|---------|---------|
| `--where CONDITION` | The term's filter: the condition its rows must satisfy. Each condition of the term's definition (its `filters` in `definitions.yml`, or the conditions of the column it is bound to) is replaced, in each implementation, by the new one. | `--where "order_date >= current_date - 30"` |
| `--formula EXPRESSION` | The term's formula: the expression of the select item that computes it. | `--formula "sum(amount) - sum(refunds)"` |

The term is a name or synonym from `definitions.yml` or a glossary, with at least one bound column that has a formula. A column such as `orders.amount` also works, and is then its own reference.

## What it finds

An implementation is a column, a LookML measure or a Power BI measure that computes what the term's bound column does: the same aggregate over the same rows, with the conditions the rows run under written into the aggregate, so that `COUNT(DISTINCT customer_id) ... WHERE order_date >= current_date - 90` and `COUNT(DISTINCT CASE WHEN order_date >= current_date - 90 THEN customer_id END)` are one. The comparison ignores how a file spells a column (an alias, a qualified name) and the order of operands, so `current_date - 90 <= o.order_date` is the same condition as `order_date >= current_date - 90`.

Each is reported with how it was found: by being bound to the term, by its formula, or both, and, when only the formula showed it, that it goes by another name. A column that shares the term's condition (or, for `--formula`, its expression) but is another quantity, such as a count of rows where the term counts customers, is listed as **similar, not changed**, and is not touched.

Only an aggregate that skips NULL rows (`SUM`, `COUNT`, `MIN`, `MAX`, `AVG` and their kin) is compared, because only for those is a condition on the rows the same as a condition inside the aggregate. A term whose formula is not an aggregate, or is `ARRAY_AGG`, is refused with the reason.

## What it searches

The certificate's `searched` field names each input that was searched, with a count:

| Input | What is read |
|-------|--------------|
| Columns of SQL files, dbt models (Jinja included), and Airflow SQL files and strings | Every column of the built graph that has a formula that is an aggregate, with the conditions of its rows. The file that holds it is read for the conditions and the select item |
| LookML measures | Each measure's type and `sql:`, with the `${field}` references to the view's own dimensions written out, and its `filters: [field: "value"]` as conditions |
| Power BI measures | Each measure of a TMDL table as `CALCULATE(aggregate, filter, ...)` or a bare aggregate: `SUM`, `AVERAGE`, `MIN`, `MAX`, `COUNT`, `COUNTA`, `DISTINCTCOUNTNOBLANK` and `COUNTROWS` of the table, over the table's own columns, with filters that are comparisons, arithmetic and `TODAY()`, read as the SQL they resemble |
| `definitions.yml` | The term's `filters` |

Every LookML or Power BI measure that is read and cannot be compared is listed under `not_read` with its file and line and the reason, so that the count of measures searched is the measures compared plus those listed: a LookML measure that names a field of another view or one that does not exist (a dimension group among them), a `filters:` value that is a Looker filter expression (`-x`, `%x`, `a,b`, `90 days`, `before 2020`) is on a field that is not a string or a number, or on one that ignores case (`case_sensitive: no`, on the dimension or in any model), a view that is refined elsewhere in the project (`view: +name`), extends another or has no `sql_table_name` (a derived table), a DAX aggregate such as `DISTINCTCOUNT` (which counts a blank as a value, which `COUNT(DISTINCT ...)` does not), a measure of more than one `CALCULATE`, a filter that is not a condition SQL states, or a file nested so deeply that its sites would repeat its text many times over. A task whose SQL file the build could not parse, and a LookML or TMDL file it read no view or table from, are listed there too, by file. The verdict does not cover what is not read.

It does not search notebooks and Spark code, dbt macros, a condition applied in a model before the one that holds the aggregate (a condition is rewritten only in the select that holds the aggregate it filters), a formula that is not an aggregate or that keeps NULL rows, SQL files that no task, model or dbt project reads, a LookML explore's `sql_always_where` and `always_filter`, or any tool that keeps no formula in the graph. These are named in the certificate.

## What it can rewrite

| Where the implementation is | What is edited |
|-----------------------------|----------------|
| A dbt model, or a `.sql` file | The condition in the `WHERE`, or the select item that computes the term, at its span. Jinja around it is left as it is |
| A `.sql` file an Airflow task runs | The same, in the file the task names |
| SQL in a DAG file's string | The same, between the quotes, so the quoting is as the file has it. Only strings that hold their SQL byte for byte are edited: not an f-string, and not one with an escape |
| A LookML measure | The condition in its `sql:`; and, in `filters: [field: "value"]`, the value, when the new condition is another value of the same field (`status = 'refunded'`) |
| `definitions.yml` | The term's `filters`, so that the definition and the code agree. Prose in `definition:` that states the old number is yours to change |

A subquery in `--where` or `--formula`, and a window function (`OVER`) in `--formula`, are not supported, and new text that holds a comment marker (`--`, an unclosed `/*`) is not written. A new condition that holds `OR` is written in parentheses where it is joined to others. Each column of `--where`, and of `--formula`, is resolved against the select it is written into. A table you name is the table's name (`customers.tier`, or `raw.customers.tier` as the `FROM` writes it), and each file writes it with its own alias, quotes and case as the file has them; an alias of one file (`c.tier`), a table the select does not read, or a schema other than the one the `FROM` names is not a table of another file, so that implementation is found and not rewritten, and needs a change of its own. A column with no table is written with the table the old condition gives that column, or bare where the select reads one table; where it reads more, or sees the tables of a select around it, it is refused: name the table. A bare column is also not written where an item of the same select has its name, which some dialects read in a `WHERE`. In `definitions.yml` a table that its old filter does not use is dropped, so that no file's alias is copied into the definition.

A condition inside a SQL `SELECT` is rewritten only when its aggregate is in the same select. A select is taken to read one table only when its `FROM` is exactly one table or subquery, with an alias at most, followed by the next clause, and the `FROM` comes after the `SELECT` (a `FROM`-first select, as DuckDB and Hive write it, is taken to read more). A select inside an expression (`IN (...)`, `EXISTS (...)`, a select item) or after `LATERAL` or `APPLY`, and every select inside one of those, is taken to read more, because it sees the tables of the select around it; a CTE body and a derived table in a `FROM` do not unless they are inside one. A Jinja expression names a table only as `source(...)`, `ref(...)` or `this`; any other macro in the `FROM` may write tables and joins. Anything else (a `JOIN` of any kind, a comma, a bracketed join, `CROSS APPLY`, `LATERAL VIEW`, a table function, a Jinja call that writes a join) counts as more than one table, and a bare column of the new condition is not given a table of its own. A Jinja statement (`{% if %}`) in the `FROM` is refused with its own reason, because it may add tables.

### Power BI

A Power BI measure is found, and listed as found, with the file and line of its `CALCULATE` and the filter that would replace its own. It is never edited, and no certificate is proved on a DAX rewrite. DAX is not SQL: a blank is not NULL (`<>` and `<=` keep blank rows that the SQL condition drops), `=` on text ignores case, and a filter added to `CALCULATE` replaces the report's own filters on its column. A proof that read Konstruct's own DAX back as SQL could not see any of these, so the edit is left to you.

What cannot be rewritten exactly is reported, as **found, not rewritten**, with its file and line, and left alone:

- a condition built with Jinja (`{{ var('days') }}`);
- a condition that appears more than once in its file, that is in another select than the aggregate it filters, or that is not written out in it (it lives in a macro or another file);
- a `WHERE` that also filters columns that are not the term: changing it would move them too;
- SQL that dialects read differently (a backslash before a quote, a `#` comment, a dollar-quoted string) and files larger than 8 MiB;
- a new condition that needs quoting the file's string cannot hold, and a LookML filter given a condition that is not another value of its field;
- a LookML measure's formula under `--formula`;
- under `--formula`, an aggregate that holds a condition of its own (`CASE WHEN`, `IF`, `FILTER (WHERE ...)`, an unknown function), which replacing the whole formula would drop;
- a LookML filter given a value that Looker reads as an expression (`-1`, `EU_WEST`, `%x`, `90 days`);
- every Power BI measure (below);
- a file that is outside the project or reached through a link: it is never read or written.

## The certificate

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

The verdict is **proved** when

- every rewritten implementation's formula, read again from the project built after the edits, is identical by the identity test to the new definition, which is the old one changed in the formula and not in the text, so that the proof does not rest on the edit;
- the identity test reads columns without their tables, so each condition and formula written into SQL is also read again from the file as written, and every column in it must resolve to the table and column that were asked for, through the select's own `FROM`, with quotes exact and case ignored only where unquoted, and a column with no table only in a select that reads one table and sees no other; a column that resolves anywhere else, or nowhere, is not proved;
- no column changed that neither is a rewritten one nor depends on one (or on the rows of its relation); a source column that a rewritten column started or stopped reading, and so is in only one of the two builds, is listed under `inputs` of the certificate's `downstream`, not counted against it;
- the text outside the edits is byte for byte what it was.

Otherwise it is **not proved**, with the problems listed, and `--apply` writes nothing. When nothing could be rewritten, the verdict is **nothing changed**. The identity test is exact up to a stated bound on the error (see [Conflicts](conflicts.md)); a formula it does not find the same comes with a witness of values or the function applied differently.

## Applying it

```text
$ konstruct redefine "active customers" --where "order_date >= current_date - 30" --patch redefine.diff
$ git apply redefine.diff
```

`--patch` writes the diff only when the verdict is proved. `--apply` writes the files itself. It is refused when the verdict is not proved; when the project is not a git repository or has uncommitted changes to tracked files, so that the edits can be told apart from yours and undone with `git checkout`; when a file to write is not tracked by git (untracked or ignored) or is reached through a link; and when a file is not as it was when the redefinition was planned, so that a later change is never written over. Each file is written to a temporary file beside it and moved into place, keeping its mode.

The project is built twice in temporary copies for the proof, with dbt not run and no warehouse read, so a project is rebuilt from its files as `konstruct build --no-warehouse` reads them; links are copied as links and DuckDB files are left out. Nothing in the project is imported or executed. `konstruct redefine` and the MCP tool `redefine_plan` write only to those temporary copies.

## Interfaces

| Interface | Use |
|-----------|-----|
| `konstruct redefine TERM` | As above. `--patch FILE`, `--apply`, `--json` (the certificate and the `diff`). Exit status 0 when proved, 1 otherwise |
| MCP `redefine_plan` | `term`, `where` and `formula`, returning what `--json` gives; it writes nothing to the project (the proof builds in a temporary directory that is removed), so an agent shows the `diff` and `verdict` to a person before anyone applies it |
| Python | `Project.redefine(term, where=..., formula=...)` returns a `Redefinition` with `certificate`, `diff`, `files`, `proved` and `apply()` |

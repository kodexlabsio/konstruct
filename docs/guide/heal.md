# Healing After a Source Changes Shape

`konstruct heal` takes a statement of a change to a source table, such as a renamed column, a number stored in other units, a column moved to another table or a recoded status, and rewrites every model, plain SQL file and Airflow SQL task that reads it so that it reads the new shape. It then proves the rewrite: it runs the old project on synthetic twins of the old shape, runs the healed project on the same twins turned into the new shape, and shows that every output column of every relation the project builds is identical, row for row, across several independent twins. The proof is on twins, under the assumptions the receipt states, not on your data.

```console
$ konstruct heal "rename raw.orders.amount to total"
```

It does not need dbt. Plain SQL files, Airflow SQL tasks and dbt models are rewritten and run the same way, in a DuckDB that can read nothing but the twin, and no user code is run. It writes only its own directory, and never changes a file of the project: the result is a patch for `git apply`.

## The Change

A change is one or more statements separated by `;`. A statement is one of four forms.

| Form | Meaning |
|------|---------|
| `rename COLUMN to NAME` | the column has a new name: `rename raw.orders.amount to total` |
| `COLUMN = EXPRESSION` | the column is replaced by an expression of one new column of the same table, with `+`, `-`, `*`, `/`, parentheses and numbers: `raw.orders.amount = amount_cents / 100` |
| `move COLUMN to TABLE.COLUMN via KEY` | the column moved to another table that the key joins: `move raw.orders.email to raw.customers.email via customer_id` |
| `recode COLUMN 'a' -> 'b'` | a value is stored as another: `recode raw.orders.status 'completed' -> 'done'` |

A column is a column of a table that the project reads and no model builds. A name written into the SQL (the new name of a rename, the columns of an expression, the key of a move) is letters, digits and underscores and does not start with a digit; a name in double quotes with capitals (`"Total"`) keeps its quotes in the patch, written with the quote the project's dialect uses. A new name that the dialect reads as a keyword or as a value (`user`, `current_date`, `date`) is written quoted, so that it is the column. Two renames of one table to the same name are refused. A change that names anything else is refused with the reason, and so is a text that is not the grammar. A number has no exponent, and a text has no backslash.

## What It Rewrites

Every relation keeps its output columns, their names and what they hold, so that nothing downstream has to change. The graph's column lineage finds the relations that read the changed columns, and the rewrite is made in the file that defines each one.

- A rename keeps the old name as the output name where a select item is the column: `o.amount` becomes `o.total AS amount`. A reference in a filter, a join, an aggregate or a window is renamed.
- A replacement reads the new columns: `o.amount` becomes `o.amount_cents / 100 AS amount`, in parentheses where it is part of an expression. A division is written through the type of the column it replaces, as `CAST(CAST(o.amount_cents AS DECIMAL(38, 8)) / 100 AS DECIMAL(12, 2))` for a `DECIMAL(12, 2)`, so that the quotient has the type and scale the old column had: whole numbers divide to a whole number in the dialects sqlglot marks as typed in their division (PostgreSQL, Redshift, SQL Server, Trino, Presto, Athena, SQLite, Teradata, Dremio, Drill, Dune and others, and Druid, which sqlglot marks otherwise and which truncates), and a dialect Konstruct does not know is taken to be one of them. The quotient is always cast back to the type of the old column, an integer included, and a decimal of scale 0 (Snowflake's bare `NUMBER`, `DECIMAL(10, 0)`) is a whole number. The type is the one the warehouse or a dbt catalog reported for the old column, spelled as the dialect spells it; a type written in a dbt YAML file is not used. A bare `NUMERIC` in BigQuery is `NUMERIC(38, 9)` and `BIGNUMERIC` is `(76, 38)`. ClickHouse casts are written as `Nullable(...)`. Where the dialect truncates and no such type is known (or it is not a `DECIMAL(p, s)`, a floating-point type or an integer), the statement is refused. It is also refused for a `DECIMAL` of more than 15 digits in DuckDB, which divides a decimal as a double, and where the digits of the column and of every divisor together exceed 32. A new column that the old one is divided out of (`amount_cents / 100`) holds whole numbers, and the twin draws it as an integer.
- A move joins the table the column went to, on the key, with a left join placed after the table that held it: the column is read as `heal_customers.email`.
- A recode changes the value in a comparison or an `IN` list (`status = 'done'`), and maps it back where the column is output or otherwise used (`CASE WHEN status = 'done' THEN 'completed' ELSE status END`).
- A `SELECT *` over the changed table, or beside it, is written out as the relation's listing: the columns the warehouse or a dbt catalog reported for it, in their order (or a seed's header, split at the seed's `delimiter`), which the build records on the relation. Columns the graph holds beyond it (one a query inferred, one a YAML file documents, a struct's fields) are not in it. A column the warehouse or a catalog reported is written quoted, in the case it was reported in, so that a column called `user` or `CustomerName` is that column; a column of a seed's header is written as dbt loaded it (quoted where dbt quotes the seed's columns, which Snowflake's adapter does not by default, and as it is, to be folded, where it does not). A relation two warehouses list differently has no listing. Without a listing the statement is refused, with the advice to connect the warehouse or give a dbt catalog: a table definition in the project's files does not say what the table holds now, so it is not used. The twin draws a listed table with exactly its listing.

The rewrite is made one statement at a time. A statement that cannot be followed is left as it is, and reported with the reason: a bare column name that two tables could own, a table name or alias an inner `SELECT` also binds to another table, `USING (column)`, a `*` with `EXCLUDE`, `REPLACE` or `RENAME`, `COLUMNS(...)`, a Jinja expression that names the column, an alias of the same `SELECT` that a bare name may mean, brackets nested more than 512 deep, and text it cannot read exactly. A rewrite that would add or take away a statement of its file is not made.

## What Is Proved

For each of `--runs` independent twins (default 3, at most 20), Konstruct draws a twin of the old shape ([A Synthetic Twin](twin.md)), runs every relation of the old project over it, turns the same data into the new shape (a renamed column, the new columns computed from the old, the column moved with one value for each key, the value recoded), and runs every relation of the healed project over that. Each output column of each relation is compared as a digest of its values, and so is each whole row, so that a column that moved, a row that appeared and a row that went are all found.

Each statement is counted on the old twin: the rows that hold a value in the column (or, for a recode, the old value). A statement that touches no row of any twin proves nothing, so what reads it is `unproved`, and `--rows` raises the chance of rows.

A relation is `healed` when it is identical on every twin. The patch holds the rewrites of the healed relations only, and a rewrite is kept only with the rewrites of the relations it reads from, so that a healed relation is never built from one that is not.

| Status | Meaning |
|--------|---------|
| `healed` | rewritten and identical on every twin |
| `refused` | the rewrite cannot be made, with the reason |
| `unproved` | rewritten, but a column differed on a twin, or its name or order differed, so the rewrite is not written (for example a number cast to text, which a division gives with other digits); or the relation reads a changed table and cannot be built over the twin (it reads a file, for example), so nothing says it did not move |
| `blocked` | rewritten and identical, but it reads a relation that is not healed |
| `missed` | the lineage did not name it as a reader, and the proof found that it reads the column; or a SQL file of the project reads the column and no relation of the graph is built from it |
| `unchanged` | built, and does not read the change |

Columns compare by name, order, type and value. A column whose type differs between the shapes (a `DECIMAL` and a `DOUBLE`, or another scale) is a difference, because the text built from it and what it is added to follow the type; integers of another width are noted, not counted as one. A decimal is compared by its scale and not its precision, which the twin does not keep: where the precision of a divisor decides the scale of a quotient (SQL Server, Trino), a model that divides by the column can give other digits than the proof saw. Values compare exactly where the type is the same, and a floating-point column compares at 10 significant digits.

## What Is Assumed

The proof holds under what each twin is made to satisfy, and the receipt (`assumptions`) and the result list each one with the statement it belongs to:

- **recode**: no row holds the new value before the change, so a row recoded to it comes only from the old value. If the project's SQL, its tests or its warehouse profile name the new value of the column, that statement is refused alone, and the others go on.
- **move**: the column the tables join on is unique in the table it moves to, so each key names one row, and the rows with the same key hold the same value of the moved column.
- **replace**: the new column holds the old one's values in other units (the receipt says how), and is a whole number where the old one is divided out of it.

They are made true in the twin, not read from a warehouse, so a table that breaks one (a recoded value already in the data, a key that repeats) can move a number the proof did not show moving.

## The Result

```console
$ konstruct heal "raw.orders.amount = amount_cents / 100" --runs 5 -o healed
$ git apply healed/heal.patch
```

The heal's own directory (`-o/--out`, default `konstruct-out/heal`) holds

- `heal.patch`, a unified diff of the proved rewrites, written only when there is one; a patch an earlier heal left there is removed;
- `heal.json`, the receipt: the change, the twins and their seeds, the relations and their statuses, the files with their digests before and after, every comparison and the digest of the patch.

`--patch FILE` also writes the patch to a file of your choice, outside the project and readable only by you, in place of any file or link that is there (a link is replaced, not followed; with nothing proved the file is removed). The file is written beside its target and renamed over it, so a heal that fails leaves what was there. `--json` prints the receipt on the standard output. `--seed N` (0 to 2^62) is the seed of the first twin, and `--rows N` the number of rows in each table that refers to no other.

Exits 0 when every statement was made and every relation that reads the change is healed and proved, 1 when some relation could not be healed (the patch holds the proved rest), and 2 when any statement is refused (the others are still healed and the patch holds what was proved, and what reads a refused statement is named) or the heal cannot run. A refused statement is never counted as proved: the output and `heal.json` give its reason.

## Where It Stops

- What is not SQL is not rewritten or proved. A Looker view or measure, a dbt exposure or any other node of the graph that reads a changed column or its table is listed as `missed`, with the subject it reads: change it by hand.
- A relation that more than one statement of its file builds (a `CREATE TABLE ... AS` and an `INSERT INTO ... SELECT`) is refused: only one statement of a relation is run over the twin.
- An edit inside a Jinja block (`{% if %}`, `{% for %}`) is not proved: the proof renders one branch of it, so the relation is `unproved`.
- A relation that is empty on every twin is `unproved`: its rows show nothing; raise `--rows`.
- A name written against a single colon (`payload:amount`, a semi-structured path in Snowflake or Databricks, or `:amount`, a bound parameter) is not read as a column.
- A `SELECT *` over a table whose columns the warehouse or a dbt catalog did not list is refused, not guessed.
- A replacement has one new column in its expression.
- A file that is not valid UTF-8 is not rewritten, and a table of which the project's SQL names no column is drawn with one placeholder column, so that a query that only counts its rows still runs.
- A statement an Airflow task holds inline in Python, not in a file, is reported and not rewritten. The search for readers the lineage missed reads `.sql` files only: SQL held in a Python file or a notebook is not searched.
- The search reads up to 5000 `.sql` files of up to 4 MiB, 64 MiB in all, in an eighth of the time the heal has; when it cannot read them all, the files it did not read are reported as one relation that is `unproved`.
- A `SELECT` that lists more than 256 relations in its `FROM`, and reads a changed column, is refused.
- A moved column that a join condition reads before the join that brings the new table is refused.
- A relation that reads a file or another thing the twin's DuckDB cannot reach is reported `unproved`.
- The proof runs in DuckDB, so a rewrite that depends on how another warehouse compares text, or rounds, is checked for DuckDB's reading of it; the types of the outputs are compared as DuckDB holds them.
- The definition of the changed table itself is not rewritten: the change says what it became.

## From an Agent

The MCP tool `heal_plan` takes the same change, `runs`, `rows` and `seed`, and returns the diff, the healed relations and the ones that are not, with the reasons, and the assumptions the proof holds under. It writes only its own directory in `konstruct-out/`.

```python
from konstruct import Project

result = Project('.').heal('rename raw.orders.amount to total')
print(result.diff)
for relation in result.unhealed:
    print(relation.relation, relation.status, relation.reason)
```

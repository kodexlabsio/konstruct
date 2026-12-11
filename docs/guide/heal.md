# Heal after a source changes shape

When a source table changes shape (a column is renamed, a number is stored in other units, a column
moves to another table, or a status is recoded), `konstruct heal` rewrites every model, plain SQL
file and Airflow SQL task that reads it so that it reads the new shape. It then proves the rewrite on
synthetic data and gives you a patch to apply.

```console
$ konstruct heal "rename raw.orders.amount to total"
$ git apply konstruct-out/heal/heal.patch
```

The proof runs the old project on synthetic twins of the old shape, runs the healed project on the
same twins turned into the new shape, and checks that every output column of every relation the
project builds is identical, row for row, across several independent twins. The proof is on twins,
under the assumptions the receipt states, not on your data.

- It does not need dbt. Plain SQL files, Airflow SQL tasks and dbt models are rewritten and run the
  same way, in a DuckDB that can read nothing but the twin.
- No user code is run.
- It writes only its own directory, and never changes a file of the project. The result is a patch
  for `git apply`.

## Describe the change

A change is one or more statements separated by `;`. Each statement has one of four forms.

| Form | Meaning | Example |
|------|---------|---------|
| `rename COLUMN to NAME` | The column has a new name | `rename raw.orders.amount to total` |
| `COLUMN = EXPRESSION` | The column is replaced by an expression of one new column of the same table, with `+`, `-`, `*`, `/`, parentheses and numbers | `raw.orders.amount = amount_cents / 100` |
| `move COLUMN to TABLE.COLUMN via KEY` | The column moved to another table that the key joins | `move raw.orders.email to raw.customers.email via customer_id` |
| `recode COLUMN 'a' -> 'b'` | A value is stored as another | `recode raw.orders.status 'completed' -> 'done'` |

Rules for the statements:

- A column is a column of a table that the project reads and no model builds.
- A name written into the SQL (the new name of a rename, the columns of an expression, the key of a
  move) is letters, digits and underscores, and does not start with a digit.
- A name in double quotes with capitals (`"Total"`) keeps its quotes in the patch, written with the
  quote character the project's dialect uses.
- A new name that the dialect reads as a keyword or a value (`user`, `current_date`, `date`) is
  written quoted, so that it is the column.
- A number has no exponent, and a text has no backslash.

These are refused, with the reason:

- two renames of one table to the same name;
- a change that names anything else;
- text that does not follow the grammar.

## Apply the result

```console
$ konstruct heal "raw.orders.amount = amount_cents / 100" --runs 5 -o healed
$ git apply healed/heal.patch
```

The heal's own directory (`-o/--out`, default `konstruct-out/heal`) holds:

- `heal.patch`, a unified diff of the proved rewrites, written only when there is one. A patch an
  earlier heal left there is removed.
- `heal.json`, the receipt: the change, the twins and their seeds, the relations and their statuses,
  the files with their digests before and after, every comparison, and the digest of the patch.

### Options

| Option | Default | Effect |
|--------|---------|--------|
| `-o/--out DIR` | `konstruct-out/heal` | The heal's own directory |
| `--patch FILE` | | Also write the patch to this file |
| `--runs N` | 3 | How many independent twins to prove on, at most 20 |
| `--rows N` | | The number of rows in each table that refers to no other |
| `--seed N` | | The seed of the first twin, 0 to 2^62 |
| `--json` | | Print the receipt on the standard output |

`--patch FILE` writes outside the project, readable only by you:

- It replaces any file or link that is there. A link is replaced, not followed.
- The file is written beside its target and renamed over it, so a heal that fails leaves what was
  there.
- With nothing proved, the file is removed.

### Exit status

| Status | Meaning |
|--------|---------|
| 0 | Every statement was made, and every relation that reads the change is healed and proved |
| 1 | Some relation could not be healed. The patch holds the proved rest |
| 2 | A statement was refused, or the heal cannot run. The other statements are still healed, the patch holds what was proved, and what reads a refused statement is named |

A refused statement is never counted as proved. The output and `heal.json` give its reason.

## What each relation's status means

| Status | Meaning |
|--------|---------|
| `healed` | Rewritten, and identical on every twin |
| `refused` | The rewrite cannot be made. The reason is given |
| `unproved` | Rewritten, but not shown to be identical, so the rewrite is not written (see below) |
| `blocked` | Rewritten and identical, but it reads a relation that is not healed |
| `missed` | The lineage did not name it as a reader, and the proof found that it reads the column; or a SQL file of the project reads the column and no relation of the graph is built from it |
| `unchanged` | Built, and does not read the change |

A relation is `unproved` when:

- a column differed on a twin, or its name or order differed (for example, a number cast to text,
  which a division gives with other digits);
- it reads a changed table and cannot be built over the twin (it reads a file, for example), so
  nothing shows that it did not move;
- it is empty on every twin, so its rows show nothing (raise `--rows`);
- it reads only statements that touch no row of any twin (see [What is proved](#what-is-proved)).

The patch holds the rewrites of the healed relations only. A rewrite is kept only with the rewrites
of the relations it reads from, so a healed relation is never built from one that is not.

## What it rewrites

Every relation keeps its output columns, their names and what they hold, so nothing downstream has
to change. The graph's column lineage finds the relations that read the changed columns, and the
rewrite is made in the file that defines each one.

### A rename

- Where a select item is the column, the old name is kept as the output name: `o.amount` becomes
  `o.total AS amount`.
- A reference in a filter, a join, an aggregate or a window is renamed.

### A replacement

A replacement reads the new column: `o.amount` becomes `o.amount_cents / 100 AS amount`, in
parentheses where it is part of an expression.

A division is written through the type of the column it replaces, so the quotient has the type and
scale the old column had. For a `DECIMAL(12, 2)` it becomes
`CAST(CAST(o.amount_cents AS DECIMAL(38, 8)) / 100 AS DECIMAL(12, 2))`.

- The quotient is always cast back to the type of the old column, an integer included.
- The type is the one the warehouse or a dbt catalog reported for the old column, spelt as the dialect
  spells it. A type written in a dbt YAML file is not used.
- A decimal of scale 0 (Snowflake's bare `NUMBER`, `DECIMAL(10, 0)`) is a whole number.
- A bare `NUMERIC` in BigQuery is `NUMERIC(38, 9)`, and `BIGNUMERIC` is `(76, 38)`.
- ClickHouse casts are written as `Nullable(...)`.
- A new column that the old one is divided out of (`amount_cents / 100`) holds whole numbers, and
  the twin draws it as an integer.

Some dialects divide whole numbers to a whole number: those sqlglot marks as typed in their division
(PostgreSQL, Redshift, SQL Server, Trino, Presto, Athena, SQLite, Teradata, Dremio, Drill, Dune and
others), and Druid, which truncates. A dialect Konstruct does not know is taken to be one of them.

The statement is refused:

- where the dialect truncates and no type is known for the column, or the type is not a
  `DECIMAL(p, s)`, a floating-point type or an integer;
- for a `DECIMAL` of more than 15 digits in DuckDB, which divides a decimal as a double;
- where the digits of the column and of every divisor together exceed 32.

### A move

A move joins the table the column went to, on the key, with a left join placed after the table that
held it. The column is read as `heal_customers.email`.

### A recode

- In a comparison or an `IN` list, the value is changed: `status = 'done'`.
- Where the column is output or otherwise used, the value is mapped back:
  `CASE WHEN status = 'done' THEN 'completed' ELSE status END`.

### `SELECT *`

A `SELECT *` over the changed table, or beside it, is written out as the relation's listing.

- The listing is the columns the warehouse or a dbt catalog reported for it, in their order, or a
  seed's header split at the seed's `delimiter`. The build records it on the relation.
- Columns the graph holds beyond it (one a query inferred, one a YAML file documents, a struct's
  fields) are not in it.
- A column the warehouse or a catalog reported is written quoted, in the case it was reported in, so
  a column called `user` or `CustomerName` is that column.
- A column of a seed's header is written as dbt loaded it: quoted where dbt quotes the seed's columns
  (which Snowflake's adapter does not by default), and otherwise as it is, to be folded.
- A relation two warehouses list differently has no listing.
- Without a listing the statement is refused, with the advice to connect the warehouse or give a dbt
  catalog. A table definition in the project's files does not say what the table holds now, so it is
  not used.
- The twin draws a listed table with exactly its listing.

### Statements it leaves alone

The rewrite is made one statement at a time. A statement that cannot be followed is left as it is,
and reported with the reason:

- a bare column name that two tables could own;
- a table name or alias that an inner `SELECT` also binds to another table;
- `USING (column)`;
- a `*` with `EXCLUDE`, `REPLACE` or `RENAME`, and `COLUMNS(...)`;
- a Jinja expression that names the column;
- an alias of the same `SELECT` that a bare name may mean;
- brackets nested more than 512 deep;
- text it cannot read exactly.

A rewrite that would add or take away a statement of its file is not made.

## What is proved

For each of `--runs` independent twins, Konstruct:

1. draws a twin of the old shape (see [Synthetic twins](twin.md));
2. runs every relation of the old project over it;
3. turns the same data into the new shape: a renamed column, the new columns computed from the old,
   the column moved with one value for each key, or the value recoded;
4. runs every relation of the healed project over that;
5. compares each output column of each relation as a digest of its values, and each whole row too,
   so a column that moved, a row that appeared and a row that went are all found.

A relation is `healed` when it is identical on every twin.

Each statement is counted on the old twin: the rows that hold a value in the column (or, for a
recode, the old value). A statement that touches no row of any twin proves nothing, so what reads it
is `unproved`. `--rows` raises the chance of rows.

### How columns are compared

Columns compare by name, order, type and value.

- A column whose type differs between the shapes (a `DECIMAL` and a `DOUBLE`, or another scale) is a
  difference, because the text built from it and what it is added to follow the type.
- Integers of another width are noted, and not counted as a difference.
- A decimal is compared by its scale and not its precision, which the twin does not keep. Where the
  precision of a divisor decides the scale of a quotient (SQL Server, Trino), a model that divides by
  the column can give other digits than the proof saw.
- Values compare exactly where the type is the same. A floating-point column compares at 10
  significant digits.

## What is assumed

The proof holds under what each twin is made to satisfy. The receipt (`assumptions`) and the result
list each assumption with the statement it belongs to:

- **recode**: no row holds the new value before the change, so a row recoded to it comes only from
  the old value. If the project's SQL, its tests or its warehouse profile name the new value of the
  column, that statement alone is refused, and the others go on.
- **move**: the column the tables join on is unique in the table it moves to, so each key names one
  row, and the rows with the same key hold the same value of the moved column.
- **replace**: the new column holds the old one's values in other units (the receipt says how), and
  is a whole number where the old one is divided out of it.

These are made true in the twin, not read from a warehouse. A table that breaks one (a recoded value
already in the data, a key that repeats) can move a number the proof did not show moving.

## Where it stops

### What it does not rewrite

- What is not SQL is not rewritten or proved. A Looker view or measure, a dbt exposure or any other
  node of the graph that reads a changed column or its table is listed as `missed`, with the subject
  it reads. Change it by hand.
- A statement an Airflow task holds inline in Python, not in a file, is reported and not rewritten.
- A file that is not valid UTF-8 is not rewritten.
- The definition of the changed table itself is not rewritten: the change says what it became.

### What it refuses

- A relation that more than one statement of its file builds (a `CREATE TABLE ... AS` and an
  `INSERT INTO ... SELECT`), since only one statement of a relation is run over the twin.
- A `SELECT *` over a table whose columns the warehouse or a dbt catalog did not list.
- A replacement with more than one new column in its expression.
- A `SELECT` that lists more than 256 relations in its `FROM` and reads a changed column.
- A moved column that a join condition reads before the join that brings the new table.

### What it cannot prove

- An edit inside a Jinja block (`{% if %}`, `{% for %}`) is `unproved`, since the proof renders one
  branch of it.
- A relation that reads a file, or anything else the twin's DuckDB cannot reach, is `unproved`.
- The proof runs in DuckDB. A rewrite that depends on how another warehouse compares text or rounds
  is checked for DuckDB's reading of it, and the types of the outputs are compared as DuckDB holds
  them.

### How it reads the project

- A name written against a single colon (`payload:amount`, a semi-structured path in Snowflake or
  Databricks, or `:amount`, a bound parameter) is not read as a column.
- A table of which the project's SQL names no column is drawn with one placeholder column, so that a
  query that only counts its rows still runs.
- The search for readers the lineage missed reads `.sql` files only. SQL held in a Python file or a
  notebook is not searched.
- That search reads up to 5000 `.sql` files of up to 4 MiB, 64 MiB in all, in an eighth of the time
  the heal has. When it cannot read them all, the files it did not read are reported as one relation
  that is `unproved`.

## From an agent or Python

The MCP tool `heal_plan` takes the same change, `runs`, `rows` and `seed`, and returns the diff, the
healed relations and the ones that are not (with the reasons), and the assumptions the proof holds
under. It writes only its own directory in `konstruct-out/`.

```python
from konstruct import Project

result = Project('.').heal('rename raw.orders.amount to total')
print(result.diff)
for relation in result.unhealed:
    print(relation.relation, relation.status, relation.reason)
```

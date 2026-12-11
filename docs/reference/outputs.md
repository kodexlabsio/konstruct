# Outputs and the graph format

A build writes its results to `konstruct-out/`. This page lists each file, the nodes and edges of
`graph.json` and the attributes they carry, and which outputs stay stable between releases.

## Files

| File | Contents |
|------|----------|
| `graph.json` | The graph: nodes, edges, and what the build was given (below) |
| `REPORT.md` | The findings `konstruct build` ends with, coverage and warnings (below) |
| `BRIEF.md` | The project's business terms for coding agents, each with the SQL that computes it where the definition says how, its required filters, grain and unit, the columns that hold it and those that must not be used for it (see [The business definitions brief](../guide/agents.md#the-business-definitions-brief)) |
| `ontology.yml` | The entities, measures, relationships and rules derived from the graph, each with its confidence (see [The ontology](../guide/ontology.md)). `konstruct verify` refreshes its verified counts and checks its keys and relationships |
| `graph.html` | A single offline file, opened with `konstruct open` (see [The graph viewer](../guide/viewer.md)) |
| `explain.json` | What `graph.html` holds beside the graph (formulas, SQL, the ontology and conflicts), written with it, for the viewer when `konstruct serve` serves it |
| `laws.json` | The data laws `konstruct verify --laws` proposed and checked, and the measures with none, with why (see [Data laws](../guide/verify.md#data-laws)). `konstruct gate` reads it, as committed at the base where it is |
| `conflict_data.json` | Each conflicting pair as `konstruct verify --conflicts` last ran it on the data: the key its rows were matched by, the rows that differ and those only one side has, both totals and the rows that differ most (see [Conflicts on the data](../guide/verify.md#conflicts-on-the-data)). The findings `konstruct build` ends with read it |
| `vectors.bin` | The index of search by meaning and every node's blocks. The first search by meaning writes it, and the first after each build brings it up to date (see [Search by meaning](../guide/search.md#search-by-meaning)) |
| `receipts/` | The answer receipts that `konstruct receipts issue` and the MCP `receipt` tool record, as JSON lines, one file for each day of issue (see [Answer receipts](../guide/receipts.md)) |

### graph.json

`graph.json` holds nodes and edges, with descriptions, types, file paths and the inputs each came
from.

- Node kinds: `source`, `table`, `column`, `model`, `seed`, `snapshot`, `file`, `dag`, `task`,
  `test`, `exposure` and `term`.
- Edge kinds: see [Edges](#edges).

Its `meta` records what the build was given, which later commands read back:

| Key | What it holds |
|-----|---------------|
| `meta.dialect` | The SQL dialect the SQL was read in (null for sqlglot's default) |
| `meta.dialect_source` | Where the dialect came from: `option` for `--dialect`, `configuration` for `dialect` in `konstruct.toml`, `manifest`, `warehouse`, `profile`, `repository` for the adapter the repository's own files name, or `default` (see [How the dialect is chosen](../guide/inputs-dialect.md#how-the-dialect-is-chosen)) |
| `meta.dialect_evidence` | For `manifest` and `profile`, the name of the dbt project whose manifest or profile named the dialect. For `repository`, the files that name the adapter. For `default`, the adapters the repository's files name where they name several |
| `meta.dialect_inferred` | Where the build read the repository's files for an adapter, each adapter they name as `{"adapter", "file", "role"}`, else empty. `role` is `main` for a requirement the project is installed with, `dev` for one it is developed or tested with, and `profiles` for a profiles file. `review`, `diff`, `gate` and `timeline` render each project without a profile for that adapter, and read it in its dialect, at each commit |
| `meta.repository` | For a build of a repository on GitHub: `url` (its tree at the commit), `name`, `ref`, `commit` and `project` (the dbt project's directory) |
| `meta.dbt_vars` | For a build given `--vars`, the vars. `review`, `diff`, `gate` and `timeline` put them over the `[dbt] vars` they read each commit with (see [dbt vars](configuration.md#dbt-vars)) |
| `meta.categories` | The `notes` of category values that could not be read, and the relations `not_profiled` (see [Category values](#category-values)) |

A dbt model whose SQL was read in another dialect than `meta.dialect`, as its own project's is, has
that dialect as `attrs.dialect` (null for sqlglot's default).

### REPORT.md

`REPORT.md` holds, in order:

- the SQL dialect and why it was used;
- the findings `konstruct build` ends with;
- summary and coverage;
- the most used columns, and the most queried columns (with usage on);
- business terms, orphans, untested models and columns with no lineage;
- columns documented in dbt but missing from the warehouse (when a warehouse was read);
- warnings, those about how each dbt project was read first.

How warnings are shown:

- Up to 10 warnings are shown each in full.
- Past 10, the report gives a count of each kind with its first five. The kinds, at most 12, are:
  how the dbt projects were read, `SELECT *` over relations with unknown columns, SQL that could not
  be parsed, column lineage that could not be traced or was traced on a guess, the input or plugin
  each other warning is about, and Other for the rest.
- graph.json lists every warning.
- A warning about a model names its file, and the line where the SQL does not parse, never the SQL
  itself.

### graph.html

A single offline file with:

- tables, models and tasks in dependency order, as cards that expand to their columns;
- column lineage drawn between columns, isolated and fitted to the screen;
- each column's formula in terms of its sources, and the conditions that shape each model;
- verification results;
- search, deep links to any table or column, and dark and light themes.

With **Columns** on, graph.html is a column-level map of the whole project:

![graph.html with every table expanded to its columns and column lineage drawn between them](../images/graph-columns.png)

## Edges

| Edge | Direction | Meaning |
|------|-----------|---------|
| `contains` | relation to column | The column belongs to the relation |
| `feeds` | upstream to downstream | Relation to relation, task to the table it writes, table to the task that reads it. With `role: reference`, a column the target uses in a JOIN, WHERE, GROUP BY, HAVING, QUALIFY, DISTINCT or DISTINCT ON, a column a UNION, INTERSECT or EXCEPT that removes duplicates compares rows by, or a column in an ORDER BY that a LIMIT, an OFFSET or a DISTINCT ON picks rows by |
| `derived_from` | column to the column it comes from | Column-level lineage, with `transform: direct` or `transformed` |
| `runs` | DAG to task, task to dbt node | What a DAG or task executes |
| `precedes` | task to task | Airflow ordering, Dagster op and asset ordering, and sensors that start one job after another |
| `tests` | test to relation or column | What a dbt test checks |
| `defines` | term to column or relation | The column that holds a business term. With `role: input`, a column a metric's formula or filters read, which does not hold it |
| `relates_to` | term to term | Related business terms. With `role: broader`, the wider concept the term is a kind of |

## Node attributes

### Terms from dbt's semantic layer

A term read from dbt's semantic layer has `declared_in: dbt semantic layer` and these attributes:

| Attribute | What it holds |
|-----------|---------------|
| `formula` | The formula over the model's columns, by their short names |
| `metric_expression` | The same formula over the warehouse's relation names |
| `filters` | The filters, rendered |
| `joins` | The other semantic models its filters read through an entity |
| `unread_filters` | Filters that name nothing a semantic model gives, as dbt writes them |
| `lacking_columns` | The columns its measure's `expr` reads that its semantic model's relation does not have, when it has no formula for that reason |
| `metric_rows` | The relation whose rows the formula aggregates |
| `dbt_project` | The directory of the dbt project that declares it |
| `dbt_metric` | Its name and type, and the measure, semantic model, model, aggregation, expression or inputs it is made of |

The column of a semantic model's primary or unique entity has `semantic_key: true`.

### Conditions of a relation

A relation that SQL writes has `conditions` in its `attrs`: the joins, filters and grouping that
shape its rows.

- Each condition is written in terms of physical columns and labelled with where it applies
  (`WHERE: ...`, `LEFT JOIN ON: ...`).
- `conditions` covers every statement that writes the relation (a `CREATE` and an `INSERT`, say).
  An earlier Konstruct kept the last statement's alone.
- `nullable`, `read_before` and `star_reads` cover every statement too. They list the relations it
  reads on the side of an outer join that may find no row, before a window or `LIMIT`, and through a
  star.
- A relation that selects a set-returning function (`SELECT UNNEST(tags)`), which makes several rows
  of one with no condition to say so, has `makes_rows: true`.

### Which conditions hold on a column

Each column of such a relation can carry these attributes:

| Attribute | What it says |
|-----------|--------------|
| `row_conditions` | The positions in `conditions` of the conditions that hold on every source row the column's value is computed from |
| `row_reading` | For a column read row for row from one reading of one relation, that reading's name: `db.main.orders#2` where the statement reads orders more than once, else the relation's key. Two columns of the relation with the same `row_reading` come from the same rows |
| `aggregates_rows` | `true` when the value aggregates rows or computes a window over them, in any statement. A filter of a relation that reads the column does not hold on the rows it was made from |
| `shaped_by` | The positions of the conditions that shape the column, when some of its relation's conditions do not (such as a filter in a CTE beside the one its value is computed through) |

A condition is in `row_conditions` when all of these hold:

- it is on every input of the value, read through the alias each input is read through (the ON of
  an outer join holds only on the side that can find no row);
- its filters read no other reading of a table the value is read from (a filter on one alias of a
  table, or on a column copied from another alias of it, says nothing of the rows of the first);
- it applies before any window or aggregate the value comes from;
- it holds in every statement that writes the relation.

A column without `row_conditions`, in a graph an earlier Konstruct built, says nothing about which
conditions hold on it.

### Which conditions shape a column

`shaped_by` holds the conditions of the queries a column's value is computed through, and every
join and grouping. A column without `shaped_by` is shaped by every condition of its relation.

- **A value that reads no column**, such as `COUNT(*)`, `ROW_NUMBER() OVER ()` or a constant, is
  computed through the rows its query reads. It is shaped by each condition that can change how
  many they are, in that query and in each CTE, subquery and set operation branch it reads rows
  from. Below a condition that picks some rows over others, it is shaped by every condition.
- **An aggregate or window whose value follows how many times each row is read**, such as
  `SUM(amount)`, `COUNT(*) FILTER (...)`, `ROW_NUMBER() OVER (ORDER BY id)` or any window over a
  `ROWS` frame, is shaped the same way: a filter in a CTE or subquery joined to the one it reads
  shapes it.
- **An aggregate or window whose value follows only which rows are read**, such as `MAX`,
  `COUNT(DISTINCT ...)`, or `DENSE_RANK()` over every row or a `RANGE` or `GROUPS` frame, is shaped
  only by the conditions that decide whether a row is read at all, such as an inner join's `ON` and
  the filters of the query it joins.
  - DuckDB's `MAX(x, 3)` is not one of these: it lists a row once each time it is read.
  - The `ON` of a left join and the conditions of the side it joins do not shape it. They decide
    only how many times each row of the other side is read.
  - They do shape it when another clause reads that side (itself, or through the `ON` of a left
    join it reads), or when a `LIMIT`, `HAVING` or the like picks rows by how many there are.
- **A filter that reads a subquery** (`IN`, `EXISTS`, a comparison with a scalar subquery) brings
  the conditions of that subquery and of the CTEs and subqueries it reads rows from. For an
  `EXISTS`, it brings those that can change whether the subquery gives a row.

### Keyed joins

A relation one statement writes can left join a CTE or subquery grouped by columns it outputs as
they are, each set equal by the `ON` to something of the other side. Such a relation has
`keyed_joins`, one entry for each such join where no condition outside the joined query reads its
values and no query outside it selects a set-returning function:

| Field | What it holds |
|-------|---------------|
| `conditions` | The positions of the joined query's conditions and of the `ON` |
| `keys` | The positions of its grouping and of the `ON` |
| `columns` | The relation's columns that read the joined query |

The join keeps each row of the other side once. So the joined query's conditions decide only the
values of those columns, and shape no other column except through its keys.

### Partial lineage

A relation whose SQL Konstruct could not follow in full has `partial_lineage`, and
`lineage_warning` says why. `konstruct explain` gives the warning for a column of it with no
expression, and never calls such a formula complete.

| `partial_lineage` | When | `lineage_warning` |
|-------------------|------|-------------------|
| `failed` | The SQL could not be analysed: it does not parse, or its column lineage failed | The build's warning |
| `macro` | A select list of its SQL (its own, or a CTE's or subquery's) holds an unknown macro with no name, such as a package's macro when the packages are not installed, which may build columns the SQL does not name; and a column it builds is unnamed or reaches no column | The placeholder the macro is rendered as, with its arguments, and the macro of an unknown package that the model's file calls, such as `fivetran_utils.fill_staging_columns` |
| `columns_unknown` | The model's template, rendered by Konstruct, asks the warehouse for the columns of a relation (`adapter.get_columns_in_relation`), which Konstruct does not read for it. A column the template builds as a NULL, as Fivetran's `fill_staging_columns` builds each column it does not find, has no `expression` | The relations it asked for |
| `star` | It selects `*` from relations whose columns are unknown | The build's warning |

Two column attributes are related:

- A column whose `expression` is `?` reaches no column: the query it is read from has no such
  column, as where such a macro stands for that query's columns. `konstruct explain` and the
  findings take it as having no expression.
- A column dbt's YAML describes that the model does not build has `documented_only`. Either the
  catalog does not list it, or, without a catalog, the model's SQL lists all its columns and not
  this one.

### Foreign keys and foreign tables

- A relation on which a DuckDB or Postgres warehouse declares foreign keys has
  `attrs.foreign_keys`. Each has a `columns` list, the `table` it refers to (a relation key) and the
  `references` columns there. `relate` joins tables over them (see
  [The ontology](../guide/ontology.md)).
- A Postgres foreign table has `attrs.foreign_table`. Konstruct reads its columns and never queries
  it, since a query may run a program on the server or read from another server.

### Category values

A text column of a base table with few distinct values has `attrs.categories`: `values`, `rows`,
and `nulls` and `sampled` when they apply.

- They are read from a DuckDB or Postgres warehouse during a trusted build whose
  `[categories] columns` lists the column (see
  [Category values](../guide/inputs.md#category-values)).
- `meta.categories` lists the `notes` of what could not be read and the relations `not_profiled`.

### File nodes

A `file` node is the files a table function reads by a literal path, such as
`read_parquet('data/sales/*.parquet')`, or DuckDB's `read_csv` and `read_json`.

- It is a relation like a table: `contains` edges to its columns, a `feeds` edge to each relation
  that reads it, and the `derived_from` edges of the columns computed from it.
- Its `relation` key is `file.<format>.<paths>`, in lower case. Each `.`, `#`, `%`, `,`, quote and
  bracket of a path is written as `%` and two hexadecimal digits
  (`file.parquet.data/sales/*%2eparquet`). So two queries that read the same files read one node.
- Its `name` is the path as written. Its `attrs` hold the `format` (`parquet`, `csv` or `json`) and
  the `paths`.
- A local path is taken from the repository's root. A dbt model's path is taken from its project's
  folder, as dbt runs it. A URL or an absolute path is as written.
- Its columns are those of the first file the path matches that git tracks in the repository (a
  `.parquet`, `.csv` or `.tsv` file), when a read of it leaves the columns those of the file.
  `columns_from` names that file.
- Otherwise its columns are those the queries read from it, and it is `columns_guessed`.
- The columns a call lists (`read_csv(..., columns={...})`) are that call's own, not the node's.

### Column listings

A relation node's `attrs.listing`, when present, lists the columns that the warehouse or a dbt
catalog reported for it, or that a seed's CSV header gives, in the order they have there.

- Each entry is `{name, type, source}`. `source` is `warehouse`, `catalog` or `header`. `type` is the
  type that source reported (null for a header, which has none).
- A header entry also has `quoted`: whether dbt quotes the column's name when it loads the seed, or
  null for the adapter's default.
- The listing is not the relation's `contains` columns, which also hold the columns a query
  inferred and a YAML file documented. Nor does it hold a struct's fields.
- An empty `listing` means two sources listed the relation differently, and none is trusted.
- `konstruct heal` writes a `*` and draws its twin from it.

## Compatibility

Scripts, agents and CI that read Konstruct's outputs keep working from one release to the next.
These are the interfaces Konstruct keeps stable:

- `graph.json`, `conflicts.json`, `conflict_data.json`, `verify.json`, `laws.json` and the receipts in
  `konstruct-out/`, `ontology.yml`, and `konstruct.lock`, which `konstruct lock` writes at the
  project's root and whose `format` changes only with its layout;
- the `--json` output of every command, and `--format json` and `--json-file` of `diff` and `gate`;
- the MCP tools: their names, their inputs and the shape of their results;
- the command line: commands, options, choices and exit statuses;
- the Python API: the names `konstruct` exports and the methods of {class}`konstruct.Project`;
- the keys of `konstruct.toml` (and `[tool.konstruct]` in `pyproject.toml`) that Konstruct names. A
  Snowflake, Databricks or Trino warehouse's other keys go to its driver as they are, and follow the
  driver;
- the GitHub Action's inputs and outputs, and the columns of the CSV export, in their order.

### What a release may change

- A release can add commands, options, fields, tools and keys, make a required argument optional,
  and let an argument or parameter take more types.
- Removing or renaming one, or changing what it means, is a breaking change. The changelog lists it
  under **BREAKING CHANGE**, and while the version is 0.x it raises the minor version (0.12.x to
  0.13.0).
- Every other release is a patch, so `konstruct>=0.12.2,<0.13` takes every release without a
  breaking change.
- A patch release can still find more lineage, or correct lineage it had wrong. The shape of each
  answer stays the same, and its content follows the code.

### Format versions

Every JSON document Konstruct writes for programs carries `format_version`, an integer, as its first
field. That covers:

- `graph.json`;
- each command's `--json` output, and the MCP tool of the same name;
- `conflicts.json`, `conflict_data.json`, `verify.json` and `laws.json` (which also carries it as
  `format`, as Konstruct 0.13 wrote it);
- each receipt in `receipts/`.

A document's format version changes only with a breaking change to its shape. A reader that checks
it, and ignores fields it does not know, reads every later document of that format. `ontology.yml`,
and the ontology's JSON, also carry `version`, the ontology's format from before `format_version`,
which follows the same rule.

Konstruct reads every `graph.json` an earlier release wrote (one without `format_version` is format
1). It refuses one written by a newer Konstruct, with a message that says to upgrade.
`konstruct status` reports such a graph without failing.

| Document | `format_version` |
|----------|------------------|
| `graph.json` | 1 |
| `build --json` | 1 |
| `status --json` | 1 |
| `impact` and `trace` | 1 |
| `path` | 1 |
| `search` | 1 |
| `describe` | 1 |
| `brief` | 1 |
| `list` | 1 |
| `query` | 1 |
| `define` | 1 |
| `ontology` | 1 |
| `entity` | 1 |
| `metric` | 1 |
| `relate` | 1 |
| `joins` | 1 |
| `sensitivity` | 1 |
| `erasure` | 1 |
| `compile-metric` | 1 |
| `explain` | 1 |
| `history` | 1 |
| `release-notes` | 1 |
| `timeline` | 1 |
| `conflicts` and `conflicts.json` | 1 |
| `verify` and `verify.json` | 1 |
| `verify --conflicts` and `conflict_data.json` | 1 |
| `verify --laws` and `laws.json` | 1 |
| `lock` | 1 |
| `lock --check` | 1 |
| `diff` | 1 |
| `review` | 1 |
| `gate` | 1 |
| `conform` and `conform.json` | 1 |
| `check-sql` | 1 |
| `check-sql --history` | 1 |
| `receipts issue`, `receipts show` and `receipts check` | 1 |

The exports follow their own specifications: OpenLineage events carry their `schemaURL`, and an
Apache Ossie model its Ossie `version`. Mermaid and Graphviz DOT are drawn for people, and their text
can change in any release.

## The conform document

`conform.json` (`konstruct conform --json`) holds:

| Field | What it holds |
|-------|---------------|
| `documents` | Each layer read, by the `key` the findings refer to it by, with its `name`, `platform`, `path` and counts |
| `summary` | The number of metrics, and of each verdict |
| `findings` | One finding for each metric, and for each key, relationship and column that is not as the code says |
| `problems` | What could not be read, and why |
| `inputs` | The files the layers were read from, relative to the project when inside it |

Every finding has a `document`, a `kind` (`metric`, `pair`, `key`, `relationship`, `fact`,
`dimension` or `table`), a `name`, a `verdict`, a `severity` (`error`, `warning` or `info`) and a
`detail`.

A metric's finding adds:

- `expression`, as the layer wrote it;
- `code`, what Konstruct composes it from, when it differs;
- `against`, what it was compared with, each with its `name`, `source` and `grade`;
- `reasons` and `missing_filters`;
- `error_bound` when it conforms, and `witness` when it differs;
- `held`: true when it is `unbound` only because the filters an approved definition requires all
  hold, with no formula to compare.

A pair's finding (two layers that compute one concept differently) adds `layers`, `grade` and
`missing_filters`.

Each entry of `missing_filters` has:

- `filter`;
- `against`: `approved definition` or `sibling implementation`;
- `by`: what requires the filter. In a metric's finding it is the approved definition's name. In a
  pair's it is the metric of the other layer that applies the filter, as `name (document)`.

The metric the filter is missing from is the finding's own, or, in a pair's finding, the other of its
`layers`.

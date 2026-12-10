# Outputs and the Graph Format

| File | Contents |
|------|----------|
| `graph.json` | Nodes (`source`, `table`, `column`, `model`, `seed`, `snapshot`, `file`, `dag`, `task`, `test`, `exposure`, `term`) and edges (below), with descriptions, types, file paths and the inputs each came from; `meta.dialect` is the SQL dialect the SQL was read in (null for sqlglot's default), `meta.dialect_source` where it came from (`option` for `--dialect`, `configuration` for `dialect` in `konstruct.toml`, `manifest`, `warehouse`, `profile`, `repository` for the adapter the repository's own files name, or `default`; see [How Lineage Works](../guide/inputs.md#how-lineage-works)) and `meta.dialect_evidence`, for `manifest` and `profile`, the name of the dbt project whose manifest or profile named it, for `repository`, the files that name the adapter, and for `default`, the adapters the repository's files name where they name several; `meta.dialect_inferred`, where the build read the repository's files for an adapter (see [How Lineage Works](../guide/inputs.md#how-lineage-works)), each adapter they name as `{"adapter", "file", "role"}` (`role` is `main` for a requirement the project is installed with, `dev` for one it is developed or tested with, `profiles` for a profiles file), else empty, which `review`, `diff`, `gate` and `timeline` render and read each project without a profile for at each commit; a dbt model whose SQL was read in another dialect than `meta.dialect`, as its own project's is, has it as `attrs.dialect` (null for sqlglot's default); for a build of a repository on GitHub, `meta.repository` names it (`url`, its tree at the commit, `name`, `ref`, `commit` and `project`, the dbt project's directory); for a build given `--vars`, `meta.dbt_vars` holds them, which `review`, `diff`, `gate` and `timeline` put over the `[dbt] vars` they read each commit with (see [dbt Vars](configuration.md#dbt-vars)) |
| `REPORT.md` | The SQL dialect and why it was used, the findings `konstruct build` ends with, summary and coverage, the most used columns, the most queried columns (with usage on), business terms, orphans, untested models, columns with no lineage, columns documented in dbt but missing from the warehouse (when a warehouse was read), and warnings, those about how each dbt project was read first: each of up to 10, and past that a count of each kind (how the dbt projects were read, `SELECT *` over relations with unknown columns, SQL that could not be parsed, column lineage that could not be traced or was traced on a guess, the input or plugin each other warning is about, and Other for the rest, at most 12 kinds) with its first five; graph.json lists every warning. A warning about a model names its file, and the line where the SQL does not parse, never the SQL itself |
| `BRIEF.md` | The project's business terms for coding agents, each with the SQL that computes it where the definition says how, its required filters, grain and unit, the columns that hold it and those that must not be used for it (see [The Business Definitions Brief](../guide/agents.md#the-business-definitions-brief)) |
| `ontology.yml` | The entities, measures, relationships and rules derived from the graph, each with its confidence (see [The Ontology](../guide/ontology.md)); `konstruct verify` refreshes its verified counts and checks its keys and relationships |
| `laws.json` | The data laws `konstruct verify --laws` proposed and checked, and the measures with none, with why (see [Data Laws](../guide/verify.md#data-laws)); `konstruct gate` reads it, as committed at the base where it is |
| `conflict_data.json` | Each conflicting pair as `konstruct verify --conflicts` last ran it on the data: the key its rows were matched by, the rows that differ and those only one side has, both totals and the rows that differ most (see [Conflicts on the Data](../guide/verify.md#conflicts-on-the-data)); the findings `konstruct build` ends with read it |
| `vectors.bin` | The index of search by meaning and every node's blocks, written by the first search by meaning and brought up to date by the first after each build (see [Searching by Meaning](../guide/search.md)) |
| `receipts/` | The answer receipts `konstruct receipts issue` and the MCP `receipt` tool record, as JSON lines, one file for each day of issue (see [Answer Receipts](../guide/receipts.md)) |
| `graph.html` | A single offline file (open it with `konstruct open`): tables, models and tasks in dependency order; cards that expand to their columns; column lineage drawn between columns, isolated and fitted to the screen; each column's formula in terms of its sources; the conditions that shape each model; verification results; search, deep links to any table or column, dark and light themes |
| `explain.json` | What `graph.html` holds beside the graph (formulas, SQL, the ontology and conflicts), written with it, for the viewer when `konstruct serve` serves it |

| Edge | Direction | Meaning |
|------|-----------|---------|
| `contains` | relation to column | The column belongs to the relation |
| `feeds` | upstream to downstream | Relation to relation, task to the table it writes, table to the task that reads it. With `role: reference`, a column the target uses in a JOIN, WHERE, GROUP BY, HAVING, QUALIFY, DISTINCT or DISTINCT ON, a column a UNION, INTERSECT or EXCEPT that removes duplicates compares rows by, or a column in an ORDER BY that a LIMIT, an OFFSET or a DISTINCT ON picks rows by |
| `derived_from` | column to the column it comes from | Column-level lineage, with `transform: direct` or `transformed` |
| `runs` | DAG to task, task to dbt node | What a DAG or task executes |
| `precedes` | task to task | Airflow ordering, Dagster op and asset ordering, and sensors that start one job after another |
| `tests` | test to relation or column | What a dbt test checks |
| `defines` | term to column or relation | The column that holds a business term; with `role: input`, a column a metric's formula or filters read, which does not hold it |
| `relates_to` | term to term | Related business terms; with `role: broader`, the wider concept the term is a kind of |

A term read from dbt's semantic layer has `declared_in: dbt semantic layer`, `formula` (over the model's columns by their short names), `metric_expression` (the same over the warehouse's relation names), `filters` (rendered), `joins` (to the other semantic models its filters read through an entity), `unread_filters` (those that name nothing a semantic model gives, as dbt writes them), `lacking_columns` (the columns its measure's `expr` reads that its semantic model's relation does not have, when it has no formula for that reason), `metric_rows` (the relation whose rows the formula aggregates), `dbt_project` (the directory of the dbt project that declares it) and `dbt_metric` (its name and type, and the measure, semantic model, model, aggregation, expression or inputs it is made of). The column of a semantic model's primary or unique entity has `semantic_key: true`.

A relation that SQL writes has `conditions` in its `attrs`: the joins, filters and grouping that shape its rows, in terms of physical columns, each labelled with where it applies (`WHERE: ...`, `LEFT JOIN ON: ...`); `conditions` covers every statement that writes the relation (a `CREATE` and an `INSERT`, say), as do `nullable`, `read_before` and `star_reads`, the relations it reads on the side of an outer join that may find no row, before a window or `LIMIT`, and through a star; an earlier Konstruct kept the last statement's alone. Each of its columns has `row_conditions`, the positions in that list of the conditions that hold on every source row the column's value is computed from: those on every input of the value, read through the alias each input is read through (the ON of an outer join holds only on the side that can find no row), whose filters read no other reading of a table the value is read from (a filter on one alias of a table, or on a column copied from another alias of it, says nothing of the rows of the first), before any window or aggregate it comes from, in every statement that writes the relation. A column read row for row from one reading of one relation has `row_reading`, that reading's name (`db.main.orders#2` where the statement reads orders more than once, else the relation's key): two columns of the relation with the same `row_reading` come from the same rows. A column whose value aggregates rows or computes a window over them, in any of those statements, has `aggregates_rows: true`: a filter of a relation that reads it does not hold on the rows it was made from. A column without `row_conditions` (in a graph an earlier Konstruct built) says nothing about which conditions hold on it. A column some of its relation's conditions do not shape, such as a filter in a CTE beside the one its value is computed through, has `shaped_by`, the positions of those that do: the conditions of the queries its value is computed through, and every join and grouping. A value that reads no column, such as `COUNT(*)`, `ROW_NUMBER() OVER ()` or a constant, is computed through the rows its query reads: it is shaped by each condition that can change how many they are, in that query and in each CTE, subquery and set operation branch it reads rows from, and below a condition that picks some rows over others, by every condition. So is an aggregate or window whose value follows how many times each row is read, such as `SUM(amount)`, `COUNT(*) FILTER (...)`, `ROW_NUMBER() OVER (ORDER BY id)` or any window over a `ROWS` frame: a filter in a CTE or subquery joined to the one it reads shapes it. One whose value follows only which rows are read, such as `MAX` (but not DuckDB's `MAX(x, 3)`, which lists a row once each time it is read), `COUNT(DISTINCT ...)` or `DENSE_RANK()` over every row or a `RANGE` or `GROUPS` frame, is shaped by those of these conditions that decide whether a row is read at all, such as an inner join's `ON` and the filters of the query it joins: not by the `ON` of a left join and the conditions of the side it joins, which decide only how many times each row of the other side is read, unless another clause reads that side, itself or through the `ON` of a left join it reads, or a `LIMIT`, `HAVING` or the like picks rows by how many there are. A filter that reads a subquery (`IN`, `EXISTS`, a comparison with a scalar subquery) brings the conditions of that subquery and of the CTEs and subqueries it reads rows from, or for an `EXISTS`, those that can change whether it gives a row. A column without it is shaped by every condition of its relation. A relation one statement writes that left joins a CTE or subquery grouped by columns it outputs as they are, each set equal by the `ON` to something of the other side, has `keyed_joins`, one entry for each such join where no condition outside the joined query reads its values and no query outside it selects a set-returning function: `conditions`, the positions of the joined query's conditions and of the `ON`; `keys`, those of its grouping and the `ON`; and `columns`, the relation's columns that read the joined query. The join keeps each row of the other side once, so the joined query's conditions decide only the values of those columns, and shape no other column but by its keys. A relation that selects a set-returning function (`SELECT UNNEST(tags)`), which makes several rows of one with no condition to say so, has `makes_rows: true`.

A relation whose SQL Konstruct could not follow in full has `partial_lineage`: `failed` when the SQL could not be analysed (it does not parse, or its column lineage failed), `macro` when a select list of its SQL, its own or a CTE's or subquery's, holds a macro Konstruct does not know with no name (such as a package's macro when the packages are not installed), which may build columns the SQL does not name, and a column it builds is unnamed or reaches no column, `columns_unknown` when the model's template, rendered by Konstruct, asks the warehouse for the columns of a relation (`adapter.get_columns_in_relation`), which Konstruct does not read for it, so that a column the template builds as a NULL, as Fivetran's `fill_staging_columns` builds each column it does not find, has no `expression`, `star` when it selects `*` from relations whose columns are unknown; `lineage_warning` says why (the build's warning, or for `macro` the placeholder the macro is rendered as, with its arguments, and the macro of a package Konstruct does not know that the model's file calls, such as `fivetran_utils.fill_staging_columns`, or for `columns_unknown` the relations it asked for), which `konstruct explain` gives for a column of it with no expression, whose formula it never calls complete. A column whose `expression` is `?` reaches no column (the query it is read from has no such column, as where such a macro stands for that query's columns): `konstruct explain` and the findings take it as having no expression. A column dbt's YAML describes that the model does not build has `documented_only`: the catalog does not list it, or, without a catalog, the model's SQL lists all its columns and not this one.

A relation on which a DuckDB or Postgres warehouse declares foreign keys has `attrs.foreign_keys`, each a `columns` list, the `table` it refers to (a relation key) and the `references` columns there; `relate` joins tables over them (see [The Ontology](../guide/ontology.md)). A Postgres foreign table has `attrs.foreign_table`: Konstruct reads its columns, and never queries it, for it may run a program on the server or read from another one.

A text column of a base table with few distinct values has `attrs.categories` (`values`, `rows`, and `nulls` and `sampled` when they apply), read from a DuckDB or Postgres warehouse during a trusted build whose `[categories] columns` lists the column (see [Category Values](../guide/inputs.md#category-values)). `meta.categories` lists the `notes` of what could not be read and the relations `not_profiled`.

A `file` node is the files a table function reads by a literal path, such as `read_parquet('data/sales/*.parquet')`, or DuckDB's `read_csv` and `read_json`: a relation like a table, with `contains` edges to its columns, a `feeds` edge to each relation that reads it, and the `derived_from` edges of the columns computed from it. Its `relation` key is `file.<format>.<paths>`, in lower case, with each `.`, `#`, `%`, `,`, quote and bracket of a path written as `%` and two hexadecimal digits (`file.parquet.data/sales/*%2eparquet`), so two queries that read the same files read one node; its `name` is the path as written, and its `attrs` hold the `format` (`parquet`, `csv` or `json`) and the `paths`. A local path is taken from the repository's root (a dbt model's from its project's folder, as dbt runs it); a URL or an absolute path is as written. Its columns are those of the first file the path matches that git tracks in the repository, a `.parquet`, `.csv` or `.tsv` file, when a read of it leaves the columns those of the file (`columns_from` names that file); else those queries read from it, and it is `columns_guessed`. The columns a call lists (`read_csv(..., columns={...})`) are that call's own and are not the node's.

A relation node's `attrs.listing`, when present, is the list of the columns that the warehouse or a dbt catalog reported for it, or that a seed's CSV header gives, in the order they have there: each entry is `{name, type, source}`, where `source` is `warehouse`, `catalog` or `header` and `type` is the type that source reported (null for a header, which has none). It is not the relation's `contains` columns, which also hold the columns a query inferred and a YAML file documented, nor a struct's fields. An empty `listing` means two sources listed the relation differently, and none is trusted. `konstruct heal` writes a `*` and draws its twin from it. A header entry also has `quoted`: whether dbt quotes the column's name when it loads the seed, or null for the adapter's default.

With **Columns** on, graph.html is a column-level map of the whole project:

![graph.html with every table expanded to its columns and column lineage drawn between them](../images/graph-columns.png)

## Compatibility

Scripts, agents and CI that read Konstruct's outputs keep working from one release to the next.
These are the interfaces Konstruct keeps stable:

- `graph.json`, `conflicts.json`, `conflict_data.json`, `verify.json`, `laws.json` and the receipts in `konstruct-out/`, `ontology.yml`,
  and `konstruct.lock`, which `konstruct lock` writes at the project's root and whose `format`
  changes only with its layout;
- the `--json` output of every command, and `--format json` and `--json-file` of `diff` and `gate`;
- the MCP tools: their names, their inputs and the shape of their results;
- the command line: commands, options, choices and exit statuses;
- the Python API: the names `konstruct` exports and the methods of {class}`konstruct.Project`;
- the keys of `konstruct.toml` (and `[tool.konstruct]` in `pyproject.toml`) that Konstruct names;
  a Snowflake, Databricks or Trino warehouse's other keys go to its driver as they are, and follow
  the driver;
- the GitHub Action's inputs and outputs, and the columns of the CSV export, in their order.

A release can add commands, options, fields, tools and keys, make a required argument optional,
and let an argument or parameter take more types. Removing or renaming one, or changing
what it means, is a breaking change: the changelog lists it under **BREAKING CHANGE**, and while
the version is 0.x it raises the minor version (0.12.x to 0.13.0). Every other release is a patch,
so `konstruct>=0.12.2,<0.13` takes every release without a breaking change. A patch release can
still find more lineage, or correct lineage it had wrong: the shape of each answer stays the same,
its content follows the code.

### Format Versions

Every JSON document Konstruct writes for programs carries `format_version`, an integer, as its
first field: `graph.json`, each command's `--json` output and the MCP tool of the same name, and
`conflicts.json`, `conflict_data.json`, `verify.json` and `laws.json` (which also carries it as `format`, as Konstruct 0.13
wrote it), and each receipt in `receipts/`. A document's format version changes only with a breaking change
to its shape, so a reader that checks it, and ignores fields it does not know, reads every later
document of that format. `ontology.yml`, and the ontology's JSON, also carry `version`, the
ontology's format from before `format_version`, which follows the same rule.

Konstruct reads every `graph.json` an earlier release wrote (one without `format_version` is format
1). It refuses one written by a newer Konstruct, with a message that says to upgrade, rather than
misread it; `konstruct status` reports such a graph rather than failing.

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
Apache Ossie model its Ossie `version`. Mermaid and Graphviz DOT are drawn for people, and their
text can change in any release.

## The Conform Document

`conform.json` (`konstruct conform --json`) holds `documents` (each layer read, by the `key` the findings refer to it by, with its `name`, `platform`, `path` and counts), a `summary` of counts, the `findings`, `problems` and the `inputs` it was read from. A finding has a `document`, a `kind` (`metric`, `pair`, `key`, `relationship`, `fact`, `dimension` or `table`), a `name`, a `verdict`, a `severity` (`error`, `warning` or `info`) and a `detail`.

A metric's finding adds the `expression` as the layer wrote it, the `code` Konstruct composes it from when it differs, `against` (what it was compared with, each with its `name`, `source` and `grade`), `reasons`, `missing_filters`, the `error_bound` when it conforms, the `witness` when it differs, and `held`: true when it is `unbound` only because the filters an approved definition requires all hold, with no formula to compare. A pair's finding (two layers that compute one concept differently) adds `layers`, `grade` and `missing_filters`.

Each entry of `missing_filters` has the `filter`, `against` (`approved definition` or `sibling implementation`) and `by`: what requires the filter. In a metric's finding it is the approved definition's name; in a pair's it is the metric of the other layer that applies the filter, as `name (document)`. The metric the filter is missing from is the finding's own, or, in a pair's, the other of its `layers`.

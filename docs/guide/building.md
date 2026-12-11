# Building a project

`konstruct build` reads a data repository, and the warehouse it points at, and writes the graph and
its outputs to `konstruct-out/`. It needs no configuration. This page covers what a build reads,
how to build a public repository from GitHub, and the findings a build ends with.

## Build a repository

Run the build at the root of the repository:

```bash
konstruct build
```

```text
$ konstruct build
Built /src/jaffle_shop

  dbt          jaffle_shop (.)            6 models, 3 seeds, 26 tests, 1 exposure  (artefacts up to date)
  duckdb       duckdb jaffle_shop.duckdb  10 relations  (dbt profile jaffle_shop)
  airflow      dags/jaffle_shop_daily.py  1 DAG, 6 tasks
  definitions  definitions.yml            6 terms

  graph        1 dag, 1 exposure, 6 models, 3 seeds, 1 table, 6 tasks, 6 terms, 26 tests; 48 columns
  lineage      36 of 36 columns of models and built tables (100%)
  dialect      duckdb (the adapter of the dbt manifest)
  warnings     none
  wrote        graph.json, REPORT.md, graph.html, ontology.yml, explain.json to konstruct-out in 0.7s

Findings
  conflict  orders.amount is 'Order amount' in definitions.yml, and finance_orders.order_value, named like it, computes it another way: finance_orders.order_value counts only the rows where stg_orders.status NOT IN ('returned', 'return_pending'); compare them on the data: `konstruct verify --conflicts`
  claim     the lineage claims 40 column edges, none yet checked against the data; check each one by rerunning the models: `konstruct verify`
  reach     a change to raw_payments.amount reaches 1 exposure (customer_dashboard), 9 columns and 5 relations; see everything downstream: `konstruct impact raw_payments.amount`
  read      stg_payments.amount is read directly by 7 columns, more than any other column; see what reads it: `konstruct impact stg_payments.amount --depth 1`
  next      graph.html draws the graph and its column lineage; open it: `konstruct open`
```

The summary says what the build found and what it did with each input. `konstruct status` shows the
same discovery without building.

### What a build finds

The build looks for:

- dbt projects;
- Airflow DAG files and Dagster definitions;
- PySpark jobs;
- LookML and Power BI semantic models;
- SQL files and DuckDB files;
- the warehouse each dbt profile points at (DuckDB, Postgres, Snowflake, BigQuery, Databricks or
  Trino).

[Inputs and how lineage works](inputs.md) lists every input and how each is read.

If a dbt project's `target/manifest.json` is missing or older than the project's files, and `dbt` is
on `PATH`, the build runs `dbt docs generate` first. It does this only once the project is trusted.

### Trust a project's connections

A repository's own `konstruct.toml` and `profiles.yml` can name warehouse connections and paths
outside it. Konstruct uses them, and runs dbt, only after you review the project and run:

```bash
konstruct trust
```

Until then:

- the build skips those connections with a warning;
- it builds from the files and the dbt artefacts already in `target/`;
- a DuckDB file inside the repository is still read;
- `~/.dbt/profiles.yml` is always used.

[Trusting a project's connections](../reference/configuration.md#trusting-a-projects-connections)
gives the details.

### Pin what discovery found

`konstruct init` writes a commented `konstruct.toml` that records what discovery found. Use it when
you want to pin or change a setting (see [Configuration](../reference/configuration.md)).

### Build the example with its warehouse

From a clone of the Konstruct repository, `uv sync` installs Konstruct with dbt and its DuckDB
adapter, so the example can run dbt:

```bash
uv sync
uv run konstruct trust examples/jaffle_shop                   # lets Konstruct run dbt in the example
uv run konstruct build examples/jaffle_shop                   # about six seconds the first time, most of it dbt
uv run konstruct verify --conflicts -C examples/jaffle_shop   # reads the seeds' CSV files: no warehouse needed
uv run konstruct impact stg_payments.amount -C examples/jaffle_shop
```

`uv run .kodex/scripts/prepare_example.py` builds the example's DuckDB warehouse with dbt. Run it
before `konstruct verify` and the other checks that rerun the models on their built inputs.

## Build a public repository from GitHub

Give `konstruct build` the URL of a public repository on GitHub, or `OWNER/REPO`, to build its dbt
project without a clone of your own:

```bash
uvx --from git+https://github.com/kodexlabsio/konstruct konstruct build https://github.com/dbt-labs/jaffle-shop
```

```text
$ konstruct build dbt-labs/jaffle-shop
Built dbt-labs/jaffle-shop at 5beb145

  dbt                 jaffle_shop (.)  13 models, 6 seeds, 27 tests, 6 sources  (no manifest; dbt does not run on a repository fetched from GitHub; models read from their files; dbt packages fetched: audit_helper, dbt_utils)
  dbt semantic layer  jaffle_shop      23 terms

  graph               13 models, 6 seeds, 6 sources, 23 terms, 27 tests; 138 columns
  lineage             85 of 86 columns of models and built tables (99%)
  dialect             sqlglot default (none found; pass --dialect)
  warnings            2
                      - dbt: jaffle_shop: target/manifest.json is missing and dbt does not run on a repository fetched from GitHub; the models are read from their files, rendered by Konstruct's own sandbox
                      - dbt: jaffle_shop: built from files, without a catalog or a warehouse, so the column types of 25 dbt node(s) are unknown
  wrote               graph.json, REPORT.md, graph.html, ontology.yml, BRIEF.md, explain.json to konstruct-out/dbt-labs-jaffle-shop in 1.0s

Findings
  reach  a change to ecom.raw_products.type reaches 12 columns and 4 relations; see everything downstream: `konstruct impact ecom.raw_products.type --graph konstruct-out/dbt-labs-jaffle-shop/graph.json`
  read   stg_orders.order_id is read directly by 1 column and by 2 relations that join or filter on it, as much as any other column; see what reads it: `konstruct impact stg_orders.order_id --depth 1 --graph konstruct-out/dbt-labs-jaffle-shop/graph.json`
  next   graph.html draws the graph and its column lineage; open it: `konstruct open --graph konstruct-out/dbt-labs-jaffle-shop/graph.json`
```

The outputs are in `konstruct-out/OWNER-REPO/` in the current directory. Open `graph.html` in a
browser, and read `BRIEF.md`, the project's business definitions as a coding agent gets them.

### Query the graph

Pass `--graph` to each query, as the commands in the findings do. Without `--graph`, a query
command:

- in a directory with nothing to build, such as an empty one, reads the graph there and warns which
  it read;
- with the graphs of several repositories there, asks for `--graph`;
- in a project of your own, builds that project.

`konstruct status` says which graph they read. A command that runs the project, such as
`konstruct verify`, needs a clone of the repository.

### Options

| Option | Effect |
|--------|--------|
| `OWNER/REPO@REF` | Build a branch, a tag or a commit given by its full hash, as in `dbt-labs/jaffle-shop@main`. Without it, the default branch |
| `--project-dir DIR` | Build the dbt project in this directory of the repository |
| `--dialect NAME` | The SQL dialect to read the models in, and the adapter to render them for |
| `--out DIR` | Write the outputs to this directory |
| `--max-size MB` | The most disk space the temporary clone may take (default 500) |
| `--timeout SECONDS` | The most time fetching and building may take together (default 600) |
| `--no-packages` | Fetch none of the dbt packages the project names |

Reaching `--max-size` or `--timeout` stops the build with a message naming the option to raise.

### How a repository is fetched

- Konstruct clones the repository into a temporary directory: one commit, without its files'
  contents (a shallow, blobless partial clone).
- It checks out only the dbt project's directory, the files directly in each folder above it, and
  the repository's CI workflows, where it reads which dbt adapter the repository installs.
- It builds the project and removes the clone.
- Nothing from the repository runs: no dbt, no `dbt deps`, and none of the warehouse connections,
  paths or plugins its `konstruct.toml` names.
- Git LFS files stay as the pointers the commit holds.
- Without dbt's artefacts or a warehouse, Konstruct renders the models itself, so column types are
  unknown. The build's warnings say so.
- The dbt packages the project names are fetched for that render: their macros alone, without dbt
  (see [dbt packages](inputs-dbt.md#dbt-packages)).

### Which project, dialect and directory

- **The dbt project** is the one with the most SQL files, or the one nearest the top on a tie. The
  build also reads the projects inside its directory. Konstruct names the other projects, which
  `--project-dir` picks.
- **The dialect** line says which SQL dialect the models were read in and why. Konstruct takes, in
  order:
  1. the type the project's own `profiles.yml` names;
  2. the dbt adapter the repository's requirements install, preferring the requirements it is
     installed with over those it is developed and tested with, as in
     `clickhouse (from requirements.txt)`;
  3. the adapter its example profiles name, where no requirement names one.

  Where they name none, as jaffle-shop's do, or several, pass `--dialect`. It also sets the adapter
  the models are rendered for (`target.type` and `adapter.dispatch`).
- **A directory comes first.** When the current directory has a directory named like `OWNER/REPO`,
  that directory is built.
- graph.json records the repository, the commit and the project under `meta.repository`. Queries do
  not call the graph out of date, as its inputs are gone.
- The build records at most 100,000 of the repository's files for its check that the graph is up to
  date, with a warning when it reaches that.

### Errors

A private or missing repository, a ref it does not have, and a repository with no `dbt_project.yml`
each end with a message and exit status 1. For a private repository, clone it and run
`konstruct build` in the clone.

### Review a public pull request

`konstruct review` reads a public dbt pull request the same way, and prints which business numbers
the change gives a new meaning (see [Review a public pull request](reviewing-changes.md#review-a-public-pull-request)):

```bash
konstruct review https://github.com/derekschultz/nhl-data-pipeline/pull/3
```

## Read the findings

A build ends with up to six findings. Each is one line that says what was found and gives the
command that shows more. REPORT.md opens with the same lines.

| Finding | What it points at |
|---------|-------------------|
| `conflict` | Up to three pairs of columns that the project's own terms say hold one number, but that compute it in two ways |
| `definition` | A definition the code no longer matches |
| `claim` | Something `konstruct verify` found the lineage or ontology claims wrongly, or lineage not yet checked |
| `reach` | The project's own column whose change reaches the most |
| `read` | The column read most directly |
| `gap` | Models and tables whose lineage Konstruct could not follow |
| `next` | One command to run next: `konstruct open` for graph.html, unless the graph is empty or the build wrote no graph.html |

Each kind but `conflict` gives at most one finding.

### conflict

- Each pair comes with a sentence that explains the difference, the most consequential pair first
  (see [Finding conflicting definitions](conflicts.md)).
- A pair counts when both columns are bound to the term in `definitions.yml` or a vocabulary.
- It also counts when one column is bound to the term and the other, bound to no term of its own, is
  named like the term or a synonym and is a likely measure conflict with it (`confident` in
  `konstruct conflicts --json`).
- A roll-up, a running total, a subset or a count named for a synonym is not a conflict.
- A pair that only a name links is never a finding. In public projects such pairs are rarely two
  definitions of one number, and most differ on purpose, by grain or segment. `konstruct conflicts`
  lists them.
- A metric of the project's dbt semantic layer, against a model's column named like it that likely
  computes it another way, comes first. Its sentence says what the SQL of each shows: the metric,
  its file, the column, and what each does that the other does not, an aggregation that differs (a
  `SUM` against a `MAX`) before a filter (see [dbt's semantic layer](definitions.md#dbts-semantic-layer)).
- The command is `konstruct verify --conflicts` when the pair can be run on the data, and
  `konstruct conflicts` otherwise.
- Once `konstruct verify --conflicts` has run the pair, the line says how the two differ on the data,
  by the key both share, and gives the `verify --why` command for the row that differs most (see
  [Conflicts on the data](verify.md#conflicts-on-the-data)).

### definition

One of:

- an approved term in `definitions.yml` that names a column no model or table builds any more;
- a metric or measure of the project's dbt semantic layer whose `expr` reads a column its model does
  not have;
- a column `konstruct.lock` pins that changed since it was locked.

There is none when a dbt project was found but not read (it is not trusted, or `--no-dbt` was given
and it has no manifest), as the graph then lacks its models.

### claim

- What the last `konstruct verify` found the lineage or the ontology claims wrongly: an influence
  the lineage does not record, a key that repeats, or a relationship with values its key lacks.
- Where a warehouse the build read holds the models and verify has not run, that the lineage is
  unchecked.
- Seeds alone are not enough for `konstruct verify`, which reruns each model on its own inputs. Run
  `dbt build` first.

### reach

- The project's own column whose change reaches the most exposures and dashboards, and then the most
  of the project's own columns.
- Models of installed dbt packages, such as elementary or dbt_project_evaluator, are left out of the
  choice.
- What it reaches is counted as `konstruct impact` counts it: every column and exposure downstream,
  and every relation, including those that only join or filter on it.

### read

- The column read most directly, by the columns derived from it and the relations that join or
  filter on it, as REPORT.md's Most used columns counts them. Its command is
  `konstruct impact --depth 1`.
- There is none when it is the column the reach names.
- A column with no name is never it, nor is one that only what reads it names on a model or table
  that SQL builds (such as a quoted string or part of a path read as a column). The reach does not
  start from one either.

### gap

The models and built tables whose lineage Konstruct could not follow, grouped by why, with how many
of their columns that leaves with no upstream column. The reasons are that their SQL:

- could not be analysed;
- renders a macro Konstruct does not know in its select list or a CTE's, which may build any
  columns;
- asks the warehouse for the columns of a relation (`adapter.get_columns_in_relation`, as
  Fivetran's staging models do);
- selects `*` from relations whose columns are unknown.

Its command, `konstruct explain` of the first column, says why, with the build's warning for the
model. For a macro Konstruct does not know, the warning gives the macro's placeholder and name.

Missing dbt packages:

- When the models were read from their files and the dbt packages the project names are not
  installed, the models that call a package's macro are the ones most often not analysed, or
  rendering a macro Konstruct does not know.
- When one of them is among the models, or upstream of them, the finding names the projects whose
  packages are not installed and says to run `dbt deps` or set `[dbt] fetch_packages = true` in
  `konstruct.toml`.

Columns a model asks the warehouse for:

- Konstruct reads no warehouse for a model it renders from its file, so the columns such a model
  asks for are unknown.
- A column it would build as a NULL, for each column the relation seems to lack, has no expression.
- The finding says to run `dbt compile` or `dbt docs generate` with a profile that reaches the
  warehouse, so that the models are read as dbt compiles them.

Not gaps:

- a literal, a constant or `COUNT(*)`, whose expression says what it is;
- a column the model's YAML documents that its SQL, which lists all its columns, does not build, as
  `konstruct explain` says of it;
- a column only inferred from what reads it, which the relation may not have.

There is none when every column was followed.

### What the findings read

- The findings read only the graph and what earlier `verify` runs wrote beside it, never the
  warehouse. A project with no `definitions.yml` and no warehouse still gets the reach, the column
  read most and the gaps.
- The explanation of a conflict comes from the SQL alone. How the two differ on the data is added
  once `verify --conflicts` can run them, on the warehouse or on the seeds.
- A finding that cannot be made, such as one from a `verify.json` or `conflict_data.json` this
  version of Konstruct cannot read, is left out with a note under the findings. It never fails the
  build.
- When the graph is not the current directory's `konstruct-out`, each command that takes `--graph`
  names the graph, as the path from where the build ran, in the terminal and in REPORT.md. That is
  the case for a build of another directory (such as `konstruct build shop` from the directory above
  it), a build with `--out`, and a build of a repository on GitHub.

### Findings in JSON and Python

- `konstruct build --json` lists them under `findings` and the command to run next under `next`.
- `Project.findings()` returns them, conflicts included.
- `Project.build()` leaves the conflicts out of the findings REPORT.md opens with, and says so there,
  as finding them compares pairs of columns. `konstruct build` includes them.

### Check a conflict on the data

```text
$ konstruct verify --conflicts
Conflicting definitions on the data

1 conflicting pair run on jaffle_shop.duckdb, with the seeds raw_orders, raw_payments read from their CSV files: 1 disagrees on the data, 0 agree, 0 not run.

Order amount
  finance_orders.order_value  vs  orders.amount
    finance_orders.order_value and orders.amount differ: 6 rows of order_id only in orders.amount; totals 1,585 and 1,672, 87 apart (5.5% of the first)
    - filter only in finance_orders.order_value: WHERE NOT stg_orders.status IN ('returned', 'return_pending')
    ...
    next  konstruct verify --why finance_orders.order_value --where order_id=23
```

[Conflicts on the data](verify.md#conflicts-on-the-data) describes the run.

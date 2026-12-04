# Getting Started

Konstruct is not on PyPI yet, so install it from GitHub with [uv](https://docs.astral.sh/uv/):

```bash
uv tool install git+https://github.com/kodexlabsio/konstruct
```

Installing from GitHub compiles Konstruct, so it needs a [Rust toolchain](https://rustup.rs/) (1.95
or newer) on the machine: `curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh` installs
one, and GitHub's hosted runners have one already; each release also has wheels that do not
(below). Konstruct runs on x86_64,
aarch64 (arm64), riscv64, ppc64le, s390x (IBM z13 or later) and loongarch64 processors, on Python
3.11 or newer.

Or run it without installing anything, each time:

```bash
uvx --from git+https://github.com/kodexlabsio/konstruct konstruct build
```

For a warehouse extra, name it in the requirement, for example
`uv tool install "konstruct[snowflake] @ git+https://github.com/kodexlabsio/konstruct"` (or `[bigquery]`, `[databricks]`, `[trino]`, `[rdf]` for SKOS and OWL vocabularies, `[all]`).
To pin a release, add its tag: `git+https://github.com/kodexlabsio/konstruct@v0.8.0`. Each [release](https://github.com/kodexlabsio/konstruct/releases) also has wheels attached, which install without compiling: for Linux on x86_64, aarch64, ppc64le, s390x, riscv64 and loongarch64 (glibc 2.28 or newer, 2.31 for riscv64 and 2.36 for loongarch64), for macOS on Apple silicon and Intel, and for Windows on x64 and arm64. Install one with `uv tool install <wheel URL or file>`. Each file attached, the sdist and the CycloneDX SBOM of the locked dependencies too, has a signed build provenance attestation; `gh attestation verify <file> -R kodexlabsio/konstruct` checks a downloaded file.

## Try It on a Public Project

To see what Konstruct finds before pointing it at a repository of your own, build a public dbt project on GitHub, given by its URL or as `OWNER/REPO`:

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

The outputs are in `konstruct-out/OWNER-REPO/` in the current directory: open `graph.html` in a browser and read `BRIEF.md`, the project's business definitions as a coding agent would get them. Query the graph with `--graph`, as the commands of the findings do. In a directory with nothing to build, such as an empty one, a query command run without `--graph` reads that graph itself and warns which it read; with the graphs of several repositories there, it asks for `--graph`, and in a project of your own it builds the project; `konstruct status` says which graph they read. A command that runs the project, such as `konstruct verify`, needs a clone of the repository.

Konstruct clones the repository into a temporary directory with one commit and without its files' contents (a shallow, blobless partial clone), checks out only the dbt project's directory, with the files directly in each folder above it and their CI workflows, where it reads the dbt adapter the repository installs, builds it and removes the clone. Nothing from the repository runs: no dbt, no `dbt deps`, and none of the warehouse connections, paths or plugins its `konstruct.toml` names, as for a project you have not trusted; Git LFS files stay as the pointers the commit holds. Without dbt's artefacts or a warehouse, Konstruct renders the models itself and column types are unknown, and the build's warnings say so. The dbt packages the project names are fetched for that render, their macros alone and without dbt (see [How Lineage Works](guide/inputs.md#how-lineage-works)); `--no-packages` leaves them out.

- **The commit.** `@REF` builds a branch, a tag or a commit given by its full hash, as in `dbt-labs/jaffle-shop@main`; without it, the default branch.
- **The dbt project** is the one with the most SQL files, the one nearest the top on a tie, and the build also reads the projects inside its directory. `--project-dir DIR` picks another, by its directory in the repository, and Konstruct names the others.
- **The dialect** line says which SQL dialect the models were read in and why: the type the project's own `profiles.yml` names, else the dbt adapter the repository's requirements install (those it is installed with over those it is developed and tested with, and its example profiles only where no requirement names one), as in `clickhouse (from requirements.txt)`. Where they name none, as jaffle-shop's do, or several, pass `--dialect`, which also sets the adapter the models are rendered for (`target.type` and `adapter.dispatch`).
- **Outputs.** `--out DIR` writes them elsewhere. graph.json records the repository, the commit and the project under `meta.repository`, and queries do not call it out of date, as its inputs are gone.
- **Limits.** `--max-size MB` (default 500) bounds the temporary clone on disk and `--timeout SECONDS` (default 600) the time fetching and building take together; reaching either stops the build with a message naming the option to raise. The build records at most 100,000 of the repository's files for its check that the graph is up to date, with a warning when it reaches that.
- **A directory comes first.** When the current directory has a directory named like `OWNER/REPO`, that directory is built.

A private or missing repository, a ref it does not have and a repository with no `dbt_project.yml` each end with a message and exit status 1. For a private repository, clone it and run `konstruct build` in the clone.

Konstruct reviews a public dbt pull request in the same way, and prints which business numbers the change gives a new meaning (see [A Pull Request on GitHub](guide/github-action.md#a-pull-request-on-github)):

```bash
uvx --from git+https://github.com/kodexlabsio/konstruct konstruct review https://github.com/derekschultz/nhl-data-pipeline/pull/3
```

## On Your Own Repository

In a repository with dbt models, SQL, DAGs or a warehouse:

```bash
cd your-data-repo
konstruct status                 # what konstruct finds here, before building anything
konstruct trust                  # once you have reviewed its konstruct.toml, profiles.yml and dbt project
konstruct build                  # writes konstruct-out/ and ends with the findings worth a look
konstruct verify --conflicts     # do two definitions of one number disagree on your data, and where?
konstruct impact orders.amount   # everything downstream of a column
konstruct open                   # the interactive graph in a browser
konstruct install                # adds the Konstruct skills to Claude Code and Cursor
```

![konstruct impact analysis on the jaffle_shop example](images/demo-cli.gif)

To try it on the bundled example (jaffle_shop on DuckDB, with an Airflow DAG), from a clone of this repository:

```bash
uv sync
uv run konstruct trust examples/jaffle_shop                   # lets Konstruct run dbt in the example
uv run konstruct build examples/jaffle_shop                   # about six seconds the first time, most of it dbt
uv run konstruct verify --conflicts -C examples/jaffle_shop   # reads the seeds' CSV files: no warehouse needed
uv run konstruct impact stg_payments.amount -C examples/jaffle_shop
```

`uv run .kodex/scripts/prepare_example.py` builds the example's DuckDB warehouse with dbt, for `konstruct verify` and the other checks that rerun the models on their built inputs.

`konstruct build` needs no configuration: it finds dbt projects, Airflow DAG files, Dagster definitions, PySpark jobs, LookML, Power BI semantic models, SQL files, DuckDB files and the warehouse each dbt profile points at (DuckDB, Postgres, Snowflake, BigQuery, Databricks or Trino), and prints what it found and what it did with each. If a dbt project's `target/manifest.json` is missing or older than the project files and `dbt` is on `PATH`, it runs `dbt docs generate` first, once the project is trusted. A warehouse named in the repository's own `konstruct.toml` or `profiles.yml`, other than a DuckDB file inside it, is read, and dbt is run, only once you run `konstruct trust` after reviewing the project; until then the build skips them with a warning, and builds from the files and the dbt artefacts already in `target/` (see [Trusting a Project's Connections](reference/configuration.md#trusting-a-projects-connections)). `~/.dbt/profiles.yml` is always used. `konstruct init` writes a commented `konstruct.toml` recording what discovery found, for when you want to pin or change it.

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

## First Findings

A build ends with up to six findings, each one line that says what was found and the command that shows more, and REPORT.md opens with the same lines:

- **conflict:** up to three pairs of columns that the project's own terms say hold one number and that compute it in two ways, the most consequential first, each with a sentence that explains the difference (see [Finding Conflicting Definitions](guide/conflicts.md)). A metric of the project's dbt semantic layer against a model's column named like it that likely computes it another way comes first, in one sentence of what the SQL of each shows (the metric, its file, the column and what each does that the other does not), with `konstruct verify --conflicts` to check whether the numbers differ on the data, an aggregation that differs (a `SUM` against a `MAX`) before a filter (see [dbt's Semantic Layer](guide/definitions.md#dbts-semantic-layer)). Both columns are bound to the term in `definitions.yml` (or a vocabulary), or one is bound to it and the other, bound to no term of its own, is named like the term or one of its synonyms and is a likely measure conflict with it (`confident` in `konstruct conflicts --json`): a roll-up, a running total, a subset or a count named for a synonym is not one. A pair that only a name links is never one: in public projects such pairs are rarely two definitions of one number, and most differ on purpose, by grain or segment; `konstruct conflicts` lists them. Once `konstruct verify --conflicts` has run the pair on the data, the line says how the two differ there, by the key both share, and gives the `verify --why` command for the row that differs most (see [Conflicts on the Data](guide/verify.md#conflicts-on-the-data)).
- **definition:** an approved term in `definitions.yml` that names a column no model or table builds any more, a metric or measure of the project's dbt semantic layer whose `expr` reads a column its model does not have, or a column `konstruct.lock` pins that changed since it was locked. There is none when a dbt project was found but not read (it is not trusted, or `--no-dbt` was given and it has no manifest), as the graph then lacks its models.
- **claim:** what the last `konstruct verify` found the lineage or the ontology claims wrongly (an influence the lineage does not record, a key that repeats, a relationship with values its key lacks), or, where a warehouse the build read holds the models and verify has not run, that the lineage is unchecked. Seeds alone are not enough for `konstruct verify`, which reruns each model on its own inputs; run `dbt build` first.
- **reach:** the project's own column whose change reaches the most exposures and dashboards, and then the most of the project's own columns. Models of installed dbt packages, such as elementary or dbt_project_evaluator, are left out of the choice. What it reaches is counted as `konstruct impact` counts it: every column and exposure downstream, and every relation, those that only join or filter on it included.
- **read:** the column read most directly, by the columns derived from it and the relations that join or filter on it, as REPORT.md's Most used columns counts them, with `konstruct impact --depth 1` to list them. There is none when it is the column the reach names. A column with no name, or one only what reads it names on a model or table that SQL builds (such as a quoted string or part of a path read as a column), is never it, and the reach does not start from one.
- **gap:** the models and built tables whose lineage Konstruct could not follow, by why: their SQL could not be analysed, renders a macro Konstruct does not know in its select list or a CTE's (which may build any columns), asks the warehouse for the columns of a relation (`adapter.get_columns_in_relation`, as Fivetran's staging models do), or selects `*` from relations whose columns are unknown, and how many of their columns that leaves with no upstream column. Its command, `konstruct explain` of the first column, says why, with the build's warning for the model (the macro's placeholder and name, for a macro Konstruct does not know). When the models were read from their files and the dbt packages the project names are not installed, the models that call a package's macro are the ones most often not analysed or rendering a macro Konstruct does not know, so when one of them is among the models or upstream of them, the finding names the projects of those models whose packages are not installed and says to run `dbt deps` or set `[dbt] fetch_packages = true` in `konstruct.toml`. Konstruct reads no warehouse for a model it renders from its file, so the columns such a model asks for are unknown: the column it would build as a NULL for each column the relation seems to lack has no expression rather than a NULL one, and the finding says to run `dbt compile` or `dbt docs generate` with a profile that reaches the warehouse, so that the models are read as dbt compiles them. A literal, a constant or `COUNT(*)` has no upstream column but is no gap, as its expression says what it is; nor is a column the model's YAML documents that its SQL, which lists all its columns, does not build, as `konstruct explain` says of it, nor a column only inferred from what reads it, which the relation may not have. There is none when every column was followed.

Each kind but `conflict` gives at most one finding. After them, `next` gives one command to run next, `konstruct open` for graph.html, unless the graph is empty or the build wrote no graph.html. When the graph is not the current directory's `konstruct-out` (a build of another directory, such as `konstruct build shop` from the directory above it, a build with `--out`, or of a repository on GitHub), each command that takes `--graph` names the graph, in the terminal and in REPORT.md alike, as the path from where the build ran. A finding that cannot be made, such as one from a `verify.json` or `conflict_data.json` this Konstruct cannot read, is left out with a note under the findings; it never fails the build.

The findings read only the graph and what earlier `verify` runs wrote beside it, never the warehouse, so a project with no `definitions.yml` and no warehouse still gets the reach, the column read most and the columns whose lineage could not be followed. The explanation of a conflict comes from the SQL alone; how the two differ on the data is added once `verify --conflicts` can run them, on the warehouse or on the seeds. `--json` lists them under `findings` and the command to run next under `next`, and `Project.findings()` returns them. `Project.build()` leaves the conflicts out of the findings REPORT.md opens with, and says so there, as finding them compares pairs of columns; `konstruct build` and `Project.findings()` include them.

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

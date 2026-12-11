# Getting started

This page takes you from installing Konstruct to your first answers about a data project in a few
minutes. You build the bundled example, open its graph in a browser, ask where a column goes, where
it comes from and how it is calculated, and connect a coding agent.

## Install

Install Konstruct from GitHub with [uv](https://docs.astral.sh/uv/):

```bash
uv tool install git+https://github.com/kodexlabsio/konstruct
```

Installing from GitHub compiles Konstruct, so it needs Python 3.11 or newer and a
[Rust toolchain](https://rustup.rs/), version 1.95 or newer. To skip the compile, install a wheel
from a release (see [Other ways to install](#other-ways-to-install)).

## Build the example project

The repository includes an example: dbt Labs' jaffle_shop on DuckDB, with an Airflow DAG and a file
of business definitions. Clone the repository and build the example:

```bash
git clone https://github.com/kodexlabsio/konstruct
cd konstruct/examples/jaffle_shop
konstruct build
```

```text
Built /src/konstruct/examples/jaffle_shop

  dbt          jaffle_shop (.)            6 models, 3 seeds, 26 tests, 1 exposure  (no manifest; dbt is not run until the project is trusted; models read from their files)
  airflow      dags/jaffle_shop_daily.py  1 DAG, 6 tasks
  definitions  definitions.yml            6 terms

  graph        1 dag, 1 exposure, 6 models, 3 seeds, 1 table, 6 tasks, 6 terms, 26 tests; 48 columns
  lineage      36 of 36 columns of models and built tables (100%)
  ...
  wrote        graph.json, REPORT.md, graph.html, ontology.yml, BRIEF.md, explain.json to konstruct-out in 0.2s

Findings
  conflict  orders.amount is 'Order amount' in definitions.yml, and finance_orders.order_value, named like it, computes it another way: ...
  reach     a change to raw_payments.amount reaches 1 exposure (customer_dashboard), 9 columns and 5 relations; ...
  read      stg_payments.amount is read directly by 7 columns, more than any other column; ...
  next      graph.html draws the graph and its column lineage; open it: `konstruct open`
```

The build needs no configuration. It found the dbt project, the Airflow DAG and the definitions, and
wrote its outputs to `konstruct-out/`. It ends with findings: lines that point at something worth a
look, each with the command that shows more (see [Read the findings](guide/building.md#read-the-findings)).

Konstruct never runs a project's own tools until you trust it, so here it read the dbt models from
their files. If dbt and its DuckDB adapter are installed, run `konstruct trust` and build again:
Konstruct then runs `dbt docs generate` first, which adds column types.

## Open the graph

```bash
konstruct open
```

This opens `konstruct-out/graph.html` in your browser. It is one offline file, with a page for every
model, table, column, task and business term, a lineage graph that goes down to columns, and search
(`Ctrl K`). Open the page of `customer_ltv.lifetime_value` to see its formula and its path from a
seed, through two dbt models, to a table the Airflow DAG builds.

![The lineage of customer_ltv.lifetime_value in graph.html](images/graph-html.png)

[The graph viewer](guide/viewer.md) describes every page.

## Ask questions from the command line

Each question takes a table, or a column as `table.column`.

### What does a change reach

`konstruct impact` lists everything downstream of a column: the columns derived from it, the
relations that read it, and the tests, dashboards, DAG tasks and business terms they lead to.

```text
$ konstruct impact stg_payments.amount
Downstream of stg_payments.amount (model)
8 columns, 4 relations, 5 tests, 1 exposure, 2 tasks and 2 business terms downstream.
1 of the relations reads the column in a join or filter.

Lineage
  stg_payments.amount                                model  models/staging/stg_payments.sql
  |- customers.customer_lifetime_value  transformed  model  models/customers.sql
  |  |- customer_ltv                    reference    table  via jaffle_shop_daily.build_customer_ltv
  |  `- customer_ltv.lifetime_value     direct       table  via jaffle_shop_daily.build_customer_ltv
  |- finance_orders.order_value         transformed  model  models/finance_orders.sql
  |- orders.amount                      transformed  model  models/orders.sql
  ...
```

### Where does a value come from

`konstruct trace` lists everything upstream of a column, each step marked `direct` (copied or
renamed) or `transformed`.

```text
$ konstruct trace customer_ltv.lifetime_value
Upstream of customer_ltv.lifetime_value (table)
3 columns, 3 relations, 5 tasks and 1 business term upstream.

Lineage
  customer_ltv.lifetime_value                        table
  `- customers.customer_lifetime_value  direct       model  models/customers.sql  via jaffle_shop_daily.build_customer_ltv
     `- stg_payments.amount             transformed  model  models/staging/stg_payments.sql
        `- raw_payments.amount          transformed  seed   seeds/raw_payments.csv
...
```

### How is it calculated

`konstruct explain` composes a column's SQL through every model upstream, so the formula reads in
terms of the source columns. The joins, filters and grouping of each step are listed beneath it.

```text
$ konstruct explain customer_ltv.lifetime_value
Formula of customer_ltv.lifetime_value

Business terms (1)
  Customer lifetime value  holds it  definitions  definitions.yml

  = customers.customer_lifetime_value

In terms of sources
  = SUM(raw_payments.amount / 100)

Sources (1)
  raw_payments.amount

Step by step (3)
  customer_ltv.lifetime_value = customers.customer_lifetime_value
      filtered by  customers.customer_lifetime_value > 0
  ...
```

Add `--english` to have the formula worded in plain English (see [Explaining a column](guide/explain.md)).

### More questions

| Command | Answers |
|---------|---------|
| `konstruct path A B` | The shortest connection between two tables or columns |
| `konstruct search WORDS` | Tables, columns, tasks and terms by name; `--meaning` also by meaning (see [Searching the graph](guide/search.md)) |
| `konstruct describe NAME` | The columns, types, tests and neighbours of one node |
| `konstruct define TERM` | What a business term means, who owns it and which columns hold it |

Every command takes `--json` for a machine-readable result. The [command line reference](reference/cli.md)
lists them all.

## Connect a coding agent

Konstruct gives coding agents the graph through skills and an MCP server. In the repository you
work on, run:

```bash
konstruct install --target . --mcp
```

This writes the Konstruct skills for Claude Code and Cursor into the repository and registers
`konstruct mcp` as an MCP server in `.mcp.json` and `.cursor/mcp.json`. The agent can then call
tools such as `impact`, `trace`, `explain` and `define`, which return the same results as the
commands with `--json`. `--agent all` adds Codex, GitHub Copilot, Gemini CLI and Windsurf.

In Claude Code you can install the plugin instead. It bundles the skills, slash commands, the MCP
server and a hook that checks each edit to SQL or dbt YAML:

```text
/plugin marketplace add kodexlabsio/konstruct
/plugin install konstruct@konstruct
```

[Coding agents](guide/agents.md) covers each agent and every tool.

## Try it on a public project

Konstruct builds a public dbt project on GitHub from its URL, or from `OWNER/REPO`, without a clone
of your own:

```bash
konstruct build dbt-labs/jaffle-shop
```

It fetches only the dbt project's files into a temporary directory, runs nothing from the
repository, and writes the outputs to `konstruct-out/dbt-labs-jaffle-shop/`. Query that graph with
`--graph`, as the commands in the findings do.
[Build a public repository from GitHub](guide/building.md#build-a-public-repository-from-github)
lists the options and limits.

## Build your own repository

In a repository with dbt models, SQL, DAGs or a warehouse:

```bash
cd your-data-repo
konstruct status    # what Konstruct finds here, before building anything
konstruct trust     # once you have reviewed konstruct.toml, profiles.yml and the dbt project
konstruct build
```

`konstruct trust` lets Konstruct use the warehouse connections the repository names and run its dbt.
Without it, the build reads the files and the dbt artefacts already in `target/`.
[Building a project](guide/building.md) describes what a build reads.

![konstruct impact on the jaffle_shop example](images/demo-cli.gif)

## Where next

- [Building a project](guide/building.md): what a build reads, what it writes, and the findings it
  ends with.
- [The graph viewer](guide/viewer.md): every page of `graph.html`.
- [Explaining a column](guide/explain.md): formulas composed to source columns, and in plain English.
- [How much to trust the lineage](guide/verify.md): check the lineage against the data with
  `konstruct verify`.
- [Business definitions](guide/definitions.md): record what each number means in `definitions.yml`.
- [Reviewing changes](guide/reviewing-changes.md): what a change does to each column, in a pull
  request.
- [Coding agents](guide/agents.md): skills, the MCP server and the Claude Code plugin.
- [Inputs and how lineage works](guide/inputs.md): every tool and file format Konstruct reads.

## Other ways to install

| To | Do this |
|----|---------|
| Run without installing | `uvx --from git+https://github.com/kodexlabsio/konstruct konstruct build` |
| Add a warehouse driver | Name the extra: `uv tool install "konstruct[snowflake] @ git+https://github.com/kodexlabsio/konstruct"`. The extras are `snowflake`, `bigquery`, `databricks`, `trino`, `rdf` (for SKOS and OWL vocabularies) and `all` |
| Pin a release | Add its tag: `git+https://github.com/kodexlabsio/konstruct@v0.8.0` |
| Install without compiling | Download a wheel from a [release](https://github.com/kodexlabsio/konstruct/releases) and run `uv tool install <wheel URL or file>` |
| Check a downloaded file | `gh attestation verify <file> -R kodexlabsio/konstruct`. Each wheel, the sdist and the CycloneDX SBOM of the locked dependencies has a signed build provenance attestation |
| Install Rust | `curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs \| sh`. GitHub's hosted runners have it already |

Konstruct runs on x86_64, aarch64 (arm64), riscv64, ppc64le, s390x (IBM z13 or later) and
loongarch64 processors. Release wheels cover:

- Linux on x86_64, aarch64, ppc64le, s390x, riscv64 and loongarch64, with glibc 2.28 or newer (2.31
  for riscv64, 2.36 for loongarch64);
- macOS on Apple silicon and Intel;
- Windows on x64 and arm64.

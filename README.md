<p align="center">
<a target="_blank" href="https://kodexlabs.io/"><img width="150" height="150" src="./docs/images/logo-icon.svg"></a>
</p>
<p align="center">
<a href="https://github.com/kodexlabsio/konstruct/actions/workflows/build-and-test.yml"><img src="https://github.com/kodexlabsio/konstruct/actions/workflows/build-and-test.yml/badge.svg" alt="Build and Test"></a>&nbsp;<a href="https://github.com/kodexlabsio/konstruct/actions/workflows/release.yml"><img src="https://github.com/kodexlabsio/konstruct/actions/workflows/release.yml/badge.svg" alt="Create Release"></a>&nbsp;<a href="./LICENSE"><img src="https://img.shields.io/badge/licence-MIT-blue" alt="MIT licence"></a>&nbsp;<img src="https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13%20%7C%203.14-blue" alt="Python 3.11 to 3.14">
</p>
<div align="center">

[![M8ven Score](https://m8ven.ai/badge/mcp/kodexlabsio-konstruct-rozbrk?v=c50962c8240c50200c228e77c39140d9)](https://m8ven.ai/mcp/kodexlabsio-konstruct-rozbrk?s=readme)

</div>

<h1 align="center">Konstruct</h1>

<h3 align="center">Know what every change does to your business numbers.</h3>

<p align="center">
Konstruct reads your data stack, works out what every number means and how it is calculated, and proves it against your data.<br />
Then it puts that knowledge in front of the people reviewing changes and the AI agents writing them.<br />
<strong>Open source. Runs on your machine. One command.</strong>
</p>

<p align="center">
<a href="https://kodexlabsio.github.io/konstruct/getting-started.html"><strong>Get started</strong></a>
&nbsp;&middot;&nbsp;
<a href="https://kodexlabsio.github.io/konstruct/demo/">Live demo</a>
&nbsp;&middot;&nbsp;
<a href="https://kodexlabsio.github.io/konstruct/">Documentation</a>
&nbsp;&middot;&nbsp;
<a href="https://kodexlabsio.github.io/konstruct/guide/github-action.html">GitHub Action</a>
&nbsp;&middot;&nbsp;
<a href="https://kodexlabsio.github.io/konstruct/paper/konstruct.pdf">Paper</a>
&nbsp;&middot;&nbsp;
<a href="MANIFESTO.md">Manifesto</a>
</p>

## Why Konstruct

**Your business numbers live in many places, and they change quietly.** Revenue can be a metric in dbt's semantic layer, a column in a finance mart and a filter in a staging model, all at once. A pull request that moves one of them is reviewed as SQL: the reviewer sees a constant go from 5.0 to 8.0, and nobody spots that a fee and a net sale price change with it.

**AI agents make it harder.** Coding agents answer from the schema, which names the columns and hides the definitions behind them. In a VB Pulse survey of 101 enterprises in June 2026, 57% had traced a confident but wrong answer from an AI agent to missing or inconsistent business context in the previous six months ([VentureBeat, 2026](https://venturebeat.com/data/57-of-enterprises-have-watched-ai-agents-be-confidently-wrong-the-fix-is-an-agentic-context-layer-but-who-has-one)).

**Konstruct closes the gap.** It builds one map of your business from the code you already have: every table, column, formula and business term, traced down to its source. It tests that map against your data. And it puts the answers where decisions are made: on each pull request, inside each coding agent, and in a page anyone can browse.

## How It Works

<p align="center">
<picture>
<source media="(prefers-color-scheme: dark)" srcset="docs/images/architecture-dark.svg" />
<img src="docs/images/architecture.svg" alt="How Konstruct works. 1: it reads the stack a team already has: Airbyte, dbt, Spark, Airflow, Dagster, Snowflake, Databricks, Trino, DuckDB, Iceberg, Power BI, business definitions and every pull request. 2: it reads the code without running it, maps every table, column, formula and business term into one graph, and proves each link by rerunning models against the data, read only, on your own machine. 3: it reports to every pull request, gives coding agents the approved definitions and checks their SQL, gives people an offline page to browse, and exports to OpenLineage, Apache Ossie, ODCS, Snowflake and Databricks." width="100%" />
</picture>
</p>

<p align="center"><sub>Drawn in <a href="https://excalidraw.com">Excalidraw</a> with icons from the <a href="https://libraries.excalidraw.com">Excalidraw libraries</a>. Edit it by opening <a href="docs/images/architecture.excalidraw"><code>docs/images/architecture.excalidraw</code></a> in Excalidraw.</sub></p>

## What You Get

<table>
<tr>
<td colspan="2" valign="top">

### An audit anyone can check for themselves

Audit your financial statement lines from your own code and warehouse, and hand a regulator, an investor or a board one signed directory they check without your data. Each line (revenue, receivables, deferred revenue, cash receipts and cost of sales) is proved over its rows. Revenue is sampled by monetary unit, with the size, the draw from the commitment and the projected upper limit all computed. The journal is tested for late, weekend, rare-user, round, just-under-threshold, unsupported and duplicate entries, each flag opened from the commitment. Cash and receivables are reconciled to what the bank and customers confirm through the private handshake. The first line is the opinion, unmodified or qualified with the reason, computed by a stated rule. It is not a statutory audit opinion by a licensed firm.

<sub><code>konstruct assure</code> &middot; <a href="https://kodexlabsio.github.io/konstruct/guide/assure.html">audit financial statements</a></sub>

</td>
</tr>
<tr>
<td colspan="2" valign="top">

### KPIs a counterparty checks without your data

Turn your own code and warehouse into a pack of KPIs (recurring revenue, net and gross retention, churn, gross margin, revenue and its concentration, or any list a counterparty asks for), each mapped to your governed definition or reported missing, computed for each month or quarter, proven over the rows behind it and signed. The counterparty checks every proof and signature without the data, samples rows you must open, and sees where each definition departs from the standard one, such as recurring revenue that counts one-off fees, under a single line that says what is proved.

<sub><code>konstruct diligence</code> &middot; <a href="https://kodexlabsio.github.io/konstruct/guide/diligence.html">diligence packs</a></sub>

</td>
</tr>
<tr>
<td colspan="2" valign="top">

### Collateral pledged twice, found without sharing a schedule

Two lenders to the same borrower learn how many of their pledged vehicles, invoices or machines are the same, and each how much it advanced against them, while neither shows the other its collateral schedule. VINs are checked against their check digit, invoices matched by a fingerprint of debtor, number, amount and date, and an asset known by several keys counted once. Which of your own assets are shared is revealed only when both lenders consent, and both sign the receipt, which commits to each schedule. Both lenders run it, each on its own data.

<sub><code>konstruct pledge</code> &middot; <a href="https://kodexlabsio.github.io/konstruct/guide/pledge.html">collateral pledge check</a></sub>

</td>
</tr>
<tr>
<td width="50%" valign="top">

### Answers in which every number is computed

Ask Claude a question about your data and every number in the answer comes from a query Konstruct checked against your approved definitions and ran read-only. The model writes references, not numbers; Konstruct writes the values in, refuses any number it did not compute, and ends the answer with a receipt: the SQL, the definition, the check and the source columns behind each figure.

<sub><code>konstruct ask</code> &middot; <a href="https://kodexlabsio.github.io/konstruct/guide/ask.html">asking questions</a></sub>

</td>
<td width="50%" valign="top">

### Changes made by Claude, kept only when verified

Claude makes the change in a copy of the project. Konstruct builds it, runs the gate, checks every changed query and proves every metric the task did not mention unchanged, by formula or on the data, before you see a patch, its receipt and a pull request description.

<sub><code>konstruct agent</code> &middot; <a href="https://kodexlabsio.github.io/konstruct/guide/agent.html">changes by Claude</a></sub>

</td>
</tr>
<tr>
<td width="50%" valign="top">

### A data team that cannot state a number it did not compute

`konstruct crew` puts a Lead, an Analyst, an Engineer, a Steward and an Auditor on your data stack. They investigate, follow lineage to the cause and propose changes that must pass the gate; the Auditor checks every claim against the guard, the lineage and the definitions, and strikes what it cannot verify. The briefing links every number to its receipt. Point `konstruct crew watch` at the repository and it wakes on a commit, a changed definition or a metric out of range.

<sub><code>konstruct crew</code> &middot; <a href="https://kodexlabsio.github.io/konstruct/guide/crew.html">the crew</a></sub>

</td>
<td width="50%" valign="top">

### Memory that knows when it is wrong

What the crew finds is pinned to the composed formulas, the rows each metric is computed over, the definitions and the data files it rests on. When a build changes any of them, upstream or two models away, the finding is marked stale with the exact change, and the crew never states it as fact again until it has verified it.

<sub><code>konstruct crew memory</code> &middot; <a href="https://kodexlabsio.github.io/konstruct/guide/crew.html#memory">memory</a></sub>

</td>
</tr>
<tr>
<td colspan="2" valign="top">

### A signed ledger of what the agents stated

A period's runs of `ask`, `crew` and `agent` gathered into one ledger: the numbers each run stated, how many Konstruct traced to a query it computed, how many the answer guard refused, the claims the Auditor passed and struck, and the runs resting on a definition changed since. Each measure is counted from the run's receipt, the runs are leaves of a Merkle sum tree, and the ledger is signed with your ed25519 key. Anyone checks it, and draws a sample of runs by money at stake or uniformly, from a seed of their own, each run's numbers and the cells they read opened against the signed root.

<sub><code>konstruct attest</code> &middot; <a href="https://kodexlabsio.github.io/konstruct/guide/attest.html">the attest ledger</a></sub>

</td>
</tr>
<tr>
<td width="50%" valign="top">

### Pull requests explained in business terms

Every dbt pull request gets a comment that opens with the business numbers it changes and how, the dashboards that read them, and what the change does to today's figures. Formatting and renamed CTEs are ignored, and the check fails when a change would break something people rely on.

<sub><code>konstruct review</code> &middot; <a href="https://kodexlabsio.github.io/konstruct/guide/github-action.html">the GitHub Action</a></sub>

</td>
<td width="50%" valign="top">

### AI agents that use your definitions

Konstruct writes a brief of your approved business terms, with the SQL, required filters and columns to avoid, and installs it for Claude Code, Cursor, Codex, GitHub Copilot, Gemini CLI and Windsurf. With the brief, two Claude models answered 80 of 80 conversations on 40 business questions correctly; with the schema alone, 17 of 80 were confidently wrong.

<sub><code>konstruct install</code> &middot; <a href="https://kodexlabsio.github.io/konstruct/guide/agents.html">coding agents</a></sub>

</td>
</tr>
<tr>
<td width="50%" valign="top">

### Agent SQL checked before it runs

A query that drops a required filter, counts rows twice through a join, reads a retired column or leaves a value in cents is caught with its fix. A Claude Code hook runs the same gate after every edit an agent makes.

<sub><code>konstruct check-sql</code> &middot; <a href="https://kodexlabsio.github.io/konstruct/guide/check-sql.html">checking SQL</a></sub>

</td>
<td width="50%" valign="top">

### Every number traced to its source

See how any column is calculated, all the way down: `customer_ltv.lifetime_value` reads as `SUM(raw_payments.amount / 100)`, with each join and filter on the way, in SQL or plain English. Ask for the source rows behind a single value and see what was left out, and why.

<sub><code>konstruct explain</code> &middot; <code>konstruct verify --why</code> &middot; <a href="https://kodexlabsio.github.io/konstruct/guide/explain.html">explaining a column</a></sub>

</td>
</tr>
<tr>
<td width="50%" valign="top">

### Conflicting definitions found and measured

When two teams compute the same number two ways, Konstruct shows exactly what differs and in which file, then runs both on the same rows to show how far apart they are.

<sub><code>konstruct conflicts</code> &middot; <code>konstruct verify --conflicts</code> &middot; <a href="https://kodexlabsio.github.io/konstruct/guide/conflicts.html">conflicts</a></sub>

</td>
<td width="50%" valign="top">

### Lineage you can trust

Konstruct reruns each model with one input column changed at a time and records what moves. On dbt Labs' jaffle-shop, all 87 claimed column edges are confirmed, and nothing changed that the graph did not predict.

<sub><code>konstruct verify</code> &middot; <a href="https://kodexlabsio.github.io/konstruct/guide/verify.html">verification</a></sub>

</td>
</tr>
<tr>
<td width="50%" valign="top">

### Personal data followed everywhere

Mark a column as sensitive and Konstruct follows it through the lineage, hashes included. The gate blocks a change that moves it somewhere unapproved, and the erasure map lists every relation holding one person's rows.

<sub><code>konstruct sensitivity</code> &middot; <code>konstruct erasure</code> &middot; <a href="https://kodexlabsio.github.io/konstruct/guide/sensitivity.html">sensitive data</a></sub>

</td>
<td width="50%" valign="top">

### A history of what your numbers mean

See when a formula changed, in which commit, and whether its definition was approved afterwards. Release notes describe each change in SQL and plain English, and teams that read another team's data can lock the meanings they depend on.

<sub><code>konstruct history</code> &middot; <code>konstruct timeline</code> &middot; <code>konstruct lock</code> &middot; <a href="https://kodexlabsio.github.io/konstruct/guide/release-notes.html#follow-the-business-model-commit-by-commit">timeline</a></sub>

</td>
</tr>
</table>

## Try It in One Command

Review any public dbt pull request on GitHub by its URL, with no clone, no configuration and no warehouse:

```text
$ konstruct review https://github.com/KacperChojnacki1337/cs2-market-data-platform/pull/85
Konstruct: Fee amount pln and net sell price pln: its formula has 8.0 where it had 5.0
```

[That pull request](https://github.com/KacperChojnacki1337/cs2-market-data-platform/pull/85) raises the Skinport sale fee from 5% to 8% in `fct_realized_pnl`. The review fetches only the dbt project's files, and the macros of the dbt packages it names, and runs nothing from the repository. [Reviews of Public Pull Requests](https://kodexlabsio.github.io/konstruct/guide/review-gallery.html) shows more, and [Konstruct on public dbt projects](https://kodexlabsio.github.io/konstruct/guide/public-projects.html) shows what it finds in six public dbt projects, from dbt Labs' jaffle-shop to the California Integrated Travel Project's data warehouse.

## Quick Start

Konstruct is not on PyPI yet; install it from GitHub with [uv](https://docs.astral.sh/uv/):

```bash
uv tool install git+https://github.com/kodexlabsio/konstruct
```

Installing from GitHub compiles Konstruct, so it needs a [Rust toolchain](https://rustup.rs/) (1.95 or newer); each [release](https://github.com/kodexlabsio/konstruct/releases) also has wheels for Linux, macOS and Windows that do not. Konstruct runs on x86_64, aarch64, riscv64, ppc64le, s390x (IBM z13 or later) and loongarch64.

Then, in a repository with dbt models, SQL, DAGs or a warehouse:

```bash
konstruct trust                            # once you have reviewed the project: lets Konstruct run dbt in it
konstruct build                            # writes konstruct-out/ and ends with the findings worth a look
konstruct install --target . --agent all   # gives every coding agent the project's business definitions
konstruct open                             # the interactive graph in a browser
```

No configuration is needed: Konstruct finds dbt projects, Airflow and Dagster files, SQL, definitions and the warehouse each dbt profile points at. From an empty directory to the first findings takes about six seconds on the bundled example, most of it dbt compiling the project ([performance](https://kodexlabsio.github.io/konstruct/performance.html#the-first-run)). On that example the first build ends like this:

```text
Findings
  conflict  orders.amount is 'Order amount' in definitions.yml, and finance_orders.order_value, named like it, computes it another way: finance_orders.order_value counts only the rows where stg_orders.status NOT IN ('returned', 'return_pending'); compare them on the data: `konstruct verify --conflicts`
  reach     a change to raw_payments.amount reaches 1 exposure (customer_dashboard), 9 columns and 5 relations; see everything downstream: `konstruct impact raw_payments.amount`
  read      stg_payments.amount is read directly by 7 columns, more than any other column; see what reads it: `konstruct impact stg_payments.amount --depth 1`
  next      graph.html draws the graph and its column lineage; open it: `konstruct open`

$ konstruct verify --conflicts
Order amount
  finance_orders.order_value  vs  orders.amount
    finance_orders.order_value and orders.amount differ: 6 rows of order_id only in orders.amount; totals 1,585 and 1,672, 87 apart (5.5% of the first)
    - filter only in finance_orders.order_value: WHERE NOT stg_orders.status IN ('returned', 'return_pending')
```

<p align="center">
<img src="docs/images/demo-cli.gif" alt="konstruct build and konstruct impact on the jaffle_shop example" width="100%" />
</p>

Each agent then reads the project's definitions in every conversation ([the brief](https://kodexlabsio.github.io/konstruct/guide/agents.html#the-business-definitions-brief)). One entry of the bundled example's `BRIEF.md`:

```markdown
### Order amount
- approved; Priya Shah (Head of Finance); 2026-10-30
- also: order value, order total
- means: Total of all payments recorded against an order, in Australian dollars.
- sql: none; the definition does not say how the values of the column it is held in combine across rows (a sum, an average or a ratio): compute it as the definition says
- grain: one row per order; unit: currency AUD
- held in: `orders.amount`
- not: `finance_orders.order_value` (finance_orders.order_value counts only the rows where stg_orders.status NOT IN ('returned', 'return_pending'))
```

Each build also writes `graph.html`, an offline site with a page for every model, column and business term, its formula and its lineage ([live demo](https://kodexlabsio.github.io/konstruct/demo/)):

<p align="center">
<img src="docs/images/graph-html.png" alt="The page for customer_ltv.lifetime_value in the Konstruct viewer: its formula, with the column's lineage drawn across a seed, two dbt models and an Airflow SQL table beneath it" width="100%" />
</p>

## The Evidence

Lineage tools usually assert their lineage. Konstruct measures it, and every number here is a test that runs on every commit.

| Lineage checked against the data (seed 1729) | Claimed column edges | Confirmed | Unexplained |
|----------------------------------------------|---------------------:|----------:|------------:|
| The bundled `jaffle_shop` example | 40 | 40 | 0 |
| dbt Labs' jaffle-shop, at a pinned commit | 87 | 87 | 0 |
| The example on Postgres | 35 | 35 | 0 |
| Generated queries on generated data (25 on every commit, 300 in a full run) | | | 0 |

| Generated dbt project | Column edges | Cold build | Update, one model edited | Query |
|----------------------:|-------------:|-----------:|-------------------------:|------:|
| 500 models | 12,940 | 5.4 s | 1.1 s | 0.4 ms |
| 2,000 models | 51,940 | 20.7 s | 5.9 s | 1.3 ms |

Composed formulas are evaluated on the data and must match the final model row for row; the static Airflow and Dagster parsers are compared with Airflow's and Dagster's own graphs; and OpenLineage exports are validated against the specification. [Performance](https://kodexlabsio.github.io/konstruct/performance.html) and [verification](https://kodexlabsio.github.io/konstruct/guide/verify.html) give the details.

## Works With Your Stack

| | |
|---|---|
| **Transformation** | dbt (manifest, catalog, or rendered without dbt), standalone SQL files, the SQL in PySpark jobs, warehouse views, the Parquet, CSV and JSON files queries read by path, and the workflows of Alteryx and the mappings of Informatica PowerCenter, read as XML with column-level lineage through their tools and transformations |
| **Orchestration** | Airflow (DAGs, TaskGroups, TaskFlow, assets, Cosmos) and Dagster (assets, op jobs, schedules, sensors), parsed without running them |
| **Microsoft** | Azure Data Factory, Synapse pipelines and Fabric Data Factory (Copy mappings, Mapping Data Flows, T-SQL activities) and SSIS packages (data flows followed by lineage id), with column lineage and formulas, read statically and never run |
| **Warehouses** | DuckDB, Postgres, Snowflake, BigQuery, Databricks, Trino, and Iceberg through any PyIceberg catalogue |
| **Dashboards** | dbt exposures, Looker views field by field from LookML, and Power BI semantic models from TMDL |
| **Ingestion** | The tables two dozen loaders land (Fivetran, Airbyte, dlt, Singer, Meltano, Stitch, Debezium, Datastream, Openflow, Estuary, Segment, Snowplow and more), and lineage from the source systems they read |
| **Meaning** | Business terms in `definitions.yml`, dbt's semantic layer (MetricFlow), Apache Ossie models, business glossaries (JSON Lines, YAML or CSV), SKOS and OWL vocabularies, 274 ontology packs for the systems teams land (Stripe, Shopify, Salesforce, HubSpot, Zendesk, Jira, Google Ads and hundreds more), and column usage from Snowflake, BigQuery and Databricks query history |
| **Out** | OpenLineage, Apache Ossie, OWL, Snowflake semantic views, Databricks metric views, ODCS 3.2 data contracts, Mermaid, Graphviz DOT and CSV |

[Inputs and how lineage works](https://kodexlabsio.github.io/konstruct/guide/inputs.html) covers each one.

## Open, Local and Yours

- **MIT licensed.** Use it, study it, change it and share it.
- **Runs on your machine.** No server, no account, no telemetry. It makes no requests beyond the warehouses you configure, the repositories and dbt packages you ask it to fetch, and the Claude API when you run `konstruct ask`, `konstruct agent` or `konstruct crew`.
- **Never runs your orchestration code.** DAG files are read as syntax trees and dbt Jinja is rendered in a sandbox. `konstruct verify`, the only command that runs a model's SQL, never commits anything to the warehouse.
- **Your knowledge stays in plain files.** The graph, report, ontology and brief are JSON, YAML and Markdown in `konstruct-out/`, readable without Konstruct.

[The manifesto](MANIFESTO.md) sets out these commitments and how to check each one, and [SECURITY.md](SECURITY.md) lists what Konstruct executes, reads and writes.

## On the Shoulders of Giants

Konstruct builds on the best open-source work in data: [sqlglot](https://github.com/tobymao/sqlglot) parses and transpiles every major SQL dialect, [dbt](https://www.getdbt.com/) defines how modern transformation is written, [DuckDB](https://duckdb.org/) runs verification on your laptop, [OpenLineage](https://openlineage.io/) is the open standard it writes, and [Apache Ossie](https://ossie.apache.org/) (incubating) the one it reads and writes. What Konstruct adds is one ontology across all of them, from the table Fivetran landed to the Power BI measure on the dashboard, with the lineage beneath it verified on the data.

## Features

The full list, with a link to the guide for each. Try the [live demo](https://kodexlabsio.github.io/konstruct/demo/): the viewer for the jaffle_shop example, rebuilt from main with the documentation.

### Ontology

- `konstruct ontology`: the entities and their keys, the measures with their composed formulas, and the relationships between entities, with cardinality where a key is tested, checked against rules that `--strict` turns into a failing build ([the ontology](https://kodexlabsio.github.io/konstruct/guide/ontology.html)).
- `konstruct entity`, `konstruct metric` and `konstruct relate`: one entity with its properties, relationships and metrics; every metric with its formula, grain, filters, owner and status, from `definitions.yml`, dbt's semantic layer, Looker and Power BI, and those Konstruct proposes from aggregate and measure columns where nothing defines one, marked inferred and never approved; and how two entities join, with the SQL. Every entity, metric and relationship says whether it is verified against the warehouse, declared or only inferred ([entities, metrics and relationships](https://kodexlabsio.github.io/konstruct/guide/ontology.html#entities-metrics-and-relationships)).
- `konstruct brief`: what one question needs, in one call (`konstruct brief "<question>"`): the business terms it names (by name, synonym or acronym) or means, each with what it is built from and its formula, the tables and columns that hold them with what each means, the values of label columns and the joins between them; `--hide TERM` leaves a term out, and keeps back the formula of every term built from it ([the question brief](https://kodexlabsio.github.io/konstruct/guide/agents.html#a-brief-for-one-question)).
- `konstruct define`: the approved business definition of a term from `definitions.yml`, with its owner, status, grain, required filters and bound columns ([business definitions](https://kodexlabsio.github.io/konstruct/guide/definitions.html)).
- 274 ontology packs for the source systems teams land, from Stripe, Shopify, Salesforce, HubSpot and GA4 to Zendesk, Jira and Google Ads, bound automatically when their tables are in the warehouse ([ontology packs](https://kodexlabsio.github.io/konstruct/guide/ontology.html#ontology-packs)).
- SKOS and OWL vocabularies read as terms, with a concept hierarchy.
- Apache Ossie semantic models read as an input and written as an export, with each metric's lineage and trust added ([Ossie](https://kodexlabsio.github.io/konstruct/guide/ossie.html)).
- `konstruct search --meaning`: find a column by what it is, not only what it is called: "revenue" finds `net_sales_amt` through abbreviations, synonyms, its formula and its lineage, computed locally from the graph.
- Column usage from Snowflake, BigQuery and Databricks query history, so the columns people read stand out ([usage](https://kodexlabsio.github.io/konstruct/guide/usage.html)).

### Proof

- `konstruct assure`: an audit of a company's statement lines (revenue, receivables, deferred revenue, cash receipts and cost of sales, or those `--request` names), each mapped to its governed definition (by a crew of Claude agents, or by name with `--no-model`) and proved for the period; revenue sampled by monetary unit on its proof's sum tree, each item vouched to the committed customer master and the misstatements projected to an upper limit; the journal entry tests; cash receipts and receivables reconciled through the private data handshake, with `assure confirm`; and an opinion against `--materiality` whose first line names the lines it covers, in a signed `assure.json` with Markdown and an offline page. `konstruct assure verify` checks every proof, signature, draw, projection, reconciliation and journal flag without the data, and exits 0 only when every check holds and the auditor's `--public-key` pins the signer, unless `--allow-unpinned` is given. It is not a statutory audit opinion by a licensed firm ([audit financial statements](https://kodexlabsio.github.io/konstruct/guide/assure.html)).
- `konstruct diligence`: a pack of a company's KPIs from its own code and warehouse, each mapped to its governed definition (by Claude, or by name with `--no-model`) or reported missing, computed for each period, proven and signed, with `pack.json`, an offline page and Markdown in which every figure links to its proof, definition, deviation and lineage; the counterparty verifies every proof and signature without the data, samples rows the company opens, computes again where each definition departs from the standard one, and gets a verdict per KPI, and checks the customers behind concentration against its own records by the private data handshake ([diligence packs](https://kodexlabsio.github.io/konstruct/guide/diligence.html)).
- `konstruct verify`: lineage checked against the data by perturbation, on DuckDB, Postgres and samples of Snowflake, BigQuery, Databricks and Trino, and on DuckDB and Postgres the ontology's keys and relationships checked over whole tables, read only ([verify](https://kodexlabsio.github.io/konstruct/guide/verify.html)).
- `konstruct verify --mutate`: mutation testing for dbt tests: small changes to each model's SQL are run against its data and unit tests, read only, with a score per model and column and a suggested test for each change the tests miss ([mutation testing](https://kodexlabsio.github.io/konstruct/guide/verify.html#mutation-testing)).
- `konstruct verify --effect --base REF --synthesise`: for each column of each model a pull request changes, a proof that it cannot change or the smallest source rows on which the base and the head give different values, on data Konstruct makes, with no warehouse or seeds ([the smallest data that shows a change](https://kodexlabsio.github.io/konstruct/guide/verify.html#the-smallest-data-that-shows-a-change)).
- `konstruct prove` and `konstruct audit`: a metric's number with a proof that its stated formula, as the proof's own text gives it, computed it over a committed set of source rows (a Merkle sum tree, optionally signed with your ed25519 key); an auditor checks the proof without the warehouse, checks a random sample of the rows the holder opens, which bounds with a stated probability how many of the committed rows can be wrong and how much of the amount can be inflated (an error towards zero is found only by drawing leaves), and compares the formula with the current code. It does not show that the committed rows are all the rows that should have counted ([verifiable metrics](https://kodexlabsio.github.io/konstruct/guide/proofs.html)).
- `konstruct verify --why`: the source rows behind one value, such as one customer's lifetime value, each with its share, and the related rows a filter or join left out, with the reason ([the rows behind a value](https://kodexlabsio.github.io/konstruct/guide/verify.html#the-rows-behind-a-value)).
- `konstruct verify --conflicts`: each measure conflict `konstruct conflicts` finds, run on the same rows, read only: by a key both share, the rows whose values differ and those only one side has, both totals and the rows that differ most, or that the two agree on the data; a dbt seed the warehouse lacks is read from its CSV file ([conflicts on the data](https://kodexlabsio.github.io/konstruct/guide/verify.html#conflicts-on-the-data)).
- `konstruct verify --effect`: what each formula change does on today's data: the changed model's SQL before and after each commit, run read-only on the same rows, so a moved number is split into a definition change and a data change ([the effect on today's data](https://kodexlabsio.github.io/konstruct/guide/release-notes.html#the-effect-on-todays-data)).
- `konstruct conflicts`: the same measure computed in different ways, and exactly what differs, in one sentence. By default it lists the pairs likely to be two definitions of one number (the same name, values made of the same columns, and a filter or a condition only one side has in front of an aggregate, or a value column one side adds); check each, as most pairs that look alike differ on purpose. The other pairs are counted by kind, and `--all` lists them. The findings a build ends with name a conflict only when the project's `definitions.yml` binds the two columns to one term, or binds one of them and the other, bound to no term of its own, is named like the term or one of its synonyms and is a likely measure conflict with it. Formulas are compared by what they compute, not how they are written, and two that differ come with values at which they give different results ([conflicts](https://kodexlabsio.github.io/konstruct/guide/conflicts.html)).
- `konstruct twin`: a synthetic copy of the raw data the project reads, with keys, foreign keys and ranges that hold, no row copied, and the numbers the project's own SQL makes of it solved to values you give (`--target orders.amount=125000`), into DuckDB or Parquet ([a synthetic twin](https://kodexlabsio.github.io/konstruct/guide/twin.html)).
- `konstruct simulate`: a business decision run through the project's own models before it is made: state a price rise, churn, a mix shift, a delay or growth as a change to raw columns (`"raw.orders.amount *= 1.05 where status = 'completed'"`), and Konstruct applies it exactly to a synthetic twin, runs your SQL, Airflow or dbt models before and after on several independent twins, and reports every metric with its change and interval, the path through the models and filters that carried it, the second-order effects that came through filters and denominators, what did not move and why, and where the run disagrees with the lineage ([simulating a decision](https://kodexlabsio.github.io/konstruct/guide/twin.html#simulate-a-decision)).
- `konstruct heal`: SQL that follows a source table when it changes shape: state a rename, a number stored in other units, a column moved to another table or a recoded status (`"rename raw.orders.amount to total"`), and Konstruct rewrites every model, SQL file and Airflow SQL task that reads it, runs the old project on synthetic twins of the old shape and the healed project on the same twins in the new shape, and writes a patch only for what it proved identical on every output column, row for row, on twins and under the assumptions its receipt states; what it could not heal is reported with the reason ([healing a project](https://kodexlabsio.github.io/konstruct/guide/heal.html)).
- `konstruct sensitivity` and `konstruct erasure`: personal or other sensitive data, marked in `definitions.yml`, an ontology pack or warehouse tags and masking policies, followed through the column lineage, hashes included, until a sanitiser you name or an aggregate over groups the SQL proves hold enough distinct keys stops it; the gate fails a change that moves it into a model or exposure not marked to hold it, and the erasure map lists every relation holding one person's rows, hashed keys included ([sensitive data](https://kodexlabsio.github.io/konstruct/guide/sensitivity.html)).
- `konstruct verify --laws`: the totals the lineage says the data must keep (a mart's revenue equals its source's under the same filters and unit conversion, a model that maps rows one to one keeps the row count, and which measures may be summed), proposed from each model's SQL only where its joins are proven safe and checked per day, read only; the gate fails a change that breaks one ([data laws](https://kodexlabsio.github.io/konstruct/guide/verify.html#data-laws)).

### Governance

- `konstruct diff`: what a branch does to each column, ignoring formatting and renamed CTEs, and the `dbt build --select` that rebuilds exactly what it changes ([reviewing changes](https://kodexlabsio.github.io/konstruct/guide/reviewing-changes.html)).
- `konstruct review`: the pull request comment the [GitHub Action](https://kodexlabsio.github.io/konstruct/guide/reviewing-changes.html#review-what-a-change-means) posts, led by meaning: each business number the project declares (a business term, a semantic-layer metric, a number a dashboard reads) whose composed formula, rows or definition the change alters, ranked by consequence, then the numbers Konstruct proposes from the SQL that may change, the likeliest first, five listed and the rest by model, in plain English and SQL, with its approved definition and whether the change departs from it, the dashboards that read it, and, with `konstruct verify --effect --base REF`, what it does on the data (the project's own seeds or a DuckDB sample, when the Action's `effect` asks for it): the rows and keys that change, the total before and after, and an example row. One line, or no comment, when nothing changes meaning; past about 10 KB, the rest is in the job summary.
- `konstruct gate`: the check a coding agent passes before it proposes a change, and CI before it merges. It fails on a removed column something still reads, an approved definition whose meaning changed, a new column that computes a business idea differently from an existing one, a data law the change breaks, a column a consuming repository pins in its lockfile, and sensitive data moved into a model or exposure not marked to hold it.
- `konstruct export odcs` and `konstruct contract` (`check`): ODCS 3.2 data contracts from the ontology, with a verified statement only where Konstruct holds a dbt test or a `konstruct verify` result and names it, and every other fact carrying its grade; `contract check` tests the columns, types, keys, relationships and measures a hand-written contract claims against the graph, and exits 1 when one is contradicted ([data contracts](https://kodexlabsio.github.io/konstruct/guide/exporting.html#data-contracts)).
- `konstruct lock`: a lockfile for meaning. A project that reads another team's data pins each upstream column's formula composed to source, row conditions, sources, type and business terms in `konstruct.lock`, and `konstruct lock --check` fails when one comes to mean something else, with what changed, who changed it and the command to accept it; reformatting and renamed CTEs are not changes ([pinning what you read](https://kodexlabsio.github.io/konstruct/guide/reviewing-changes.html#pinning-what-you-read)).
- A [GitHub Action](https://kodexlabsio.github.io/konstruct/guide/github-action.html) that comments on each pull request, annotates breaking changes and fails the check when a removed column is still read.
- `konstruct history`: when a column's formula changed, in which commit, and whether its definition was approved after the change.
- `konstruct release-notes`: a change log of formulas, filters and business terms since a tag or date, each change in SQL and plain English with its commit, what it affects downstream and whether its terms were approved after it, as text, Markdown or JSON ([release notes](https://kodexlabsio.github.io/konstruct/guide/release-notes.html)).
- `konstruct timeline`: how the business's meaning changed, commit by commit: the entities, relationships, properties and metrics each commit added, removed, renamed or changed, a metric's formula and required filters, how far each is trusted and who approved it, in plain English, with a release note for each metric change; `konstruct verify --effect --timeline` adds what each formula change does on today's data ([timeline](https://kodexlabsio.github.io/konstruct/guide/release-notes.html#follow-the-business-model-commit-by-commit)).
- `konstruct whymoved`: why a metric moved between two periods, through the formula, the lineage and the code: `konstruct whymoved order_revenue.revenue --from 2026-01-05..2026-01-11 --to 2026-01-12..2026-01-18` splits the change exactly over the source rows that moved it (the sums of a formula by each combination of the source columns that its filters, joins and group-bys read; Shapley values over the sums where the formula multiplies or divides, rate and mix for a ratio), finds the fewest segments that explain most of it, and gives each the path through its loader, models, files and tasks and the facts of the data (rows that stopped arriving, nulls that appeared, a join that fans out), as a waterfall, `--json` or the `why_moved` tool; `--base REF` splits the change between a definition at a commit and today's on the same data. It works on any relation that SQL builds and `konstruct verify` can rerun, whether plain SQL files, Airflow tasks or dbt models ([why a metric moved](https://kodexlabsio.github.io/konstruct/guide/whymoved.html)).
- `konstruct trust`: a repository's own warehouse connections and paths outside it are used, and its dbt project run, only after you review and trust it, and again after each change to those settings, so building an unreviewed checkout runs none of its code and sends no environment variable to a host it chose ([trust](https://kodexlabsio.github.io/konstruct/reference/configuration.html#trusting-a-projects-connections)).

### Agents

- Coding agents: `konstruct install` writes Konstruct's skills for the agents `--agent` names (Claude Code, Cursor, Codex, GitHub Copilot, Gemini CLI and Windsurf), with instructions or rules in each agent's own format (a managed section of `AGENTS.md`, `GEMINI.md` or `copilot-instructions.md`, or a Cursor or Windsurf rule), and with `--mcp` registers the MCP server in each agent's configuration ([coding agents](https://kodexlabsio.github.io/konstruct/guide/agents.html)). In a repository it also gives every agent a brief of the project's business terms, each with the SQL that computes it where the definition says how, its required filters, grain and the columns not to use, from the last `konstruct build`, refreshed by installing again ([the brief](https://kodexlabsio.github.io/konstruct/guide/agents.html#the-business-definitions-brief)). With the brief, two Claude models answered 80 of 80 conversations on 40 business questions correctly, against 17 of 80 confidently wrong with the warehouse schema alone ([method](https://kodexlabsio.github.io/konstruct/development.html#what-the-brief-does-to-agents-answers)). `konstruct mcp` runs the [MCP server](https://kodexlabsio.github.io/konstruct/reference/mcp.html), whose tools are `impact`, `trace`, `path`, `search`, `describe`, `query`, `explain`, `history`, `define`, `brief`, `conflicts`, `ontology`, `entity`, `metric`, `relate`, `joins`, `benchmark_metric`, `compile_metric`, `redefine_plan`, `sensitivity`, `erasure`, `simulate`, `heal_plan`, `diff`, `gate`, `check_sql`, `verify_answer`, `crew_ask`, `crew_memory`, `conform`, `check_history`, `release_notes`, `timeline`, `mutation_test`, `why`, `why_moved`, `definition_effect`, `receipt`, `laws`, `lock_check`, `contract_check`, `prove_metric`, `audit_proof`, `assure_run`, `assure_verify`, `diligence_pack`, `diligence_verify`, `pledge_check`, `pledge_verify`, `attest_build` and `attest_verify`, with seven prompts for the workflows and eight resources: the report, the ontology, the business definitions brief, a summary of the graph, and the views in which hosts that support the MCP Apps extension draw the results of `impact`, `explain`, `gate` and `conform` in the conversation, offline and as text only, beside the same text result ([views](https://kodexlabsio.github.io/konstruct/reference/mcp.html#views). Every tool declares the four MCP tool annotations, and every result marks the repository's text as data to report, not instructions to follow.
- `konstruct ask`: a question about the data answered by Claude, with every number in the answer computed by Konstruct. The model investigates with Konstruct's tools and computes numbers only with queries that `check-sql` checks against the governed definitions and Konstruct runs read-only; it writes each number as a reference to a result, which Konstruct renders, and the answer guard refuses every number it did not compute, however it is written, and every value a query states rather than reads from the data (dates, years and numbers quoted from the question aside), sending the answer back for a bounded number of rounds. A query loads only the data files the project's own SQL reads and its seeds, and `read_file` never reads code or a file that may hold a credential. The answer ends with a receipt (the SQL run, the definition, the check and the source columns of each number), also written as `ask.json`. The MCP tool `verify_answer` does the same check for an answer another agent wrote: it reruns the agent's queries and says which numbers they back ([asking questions](https://kodexlabsio.github.io/konstruct/guide/ask.html)).
- `konstruct agent`: a change made by Claude in a copy of the project, never in your files, and emitted only when Konstruct has verified it: the copy is built and gated, every changed query passes `check-sql`, and every governed metric you did not name with `--intend` is proved unchanged by the formula identity test or on the data, with the values before and after of those it moves; the first line says how many approved metrics the change moves. It edits only SQL, YAML files of models and definitions, and LookML. It writes a patch, `agent.json` and a pull request description, and `--apply` writes a passing change to the working tree, uncommitted ([changes by Claude](https://kodexlabsio.github.io/konstruct/guide/agent.html)).
- `konstruct crew`: a team of Claude agents over the data (a Lead that plans and briefs, an Analyst that follows lineage to the cause, an Engineer whose change must pass the gate and move only the metrics you name with `--intend`, a Steward that flags definition drift, and an Auditor), whose every number Konstruct computed and every claim the Auditor checked: a claim it cannot verify is struck, never softened. Its memory pins each finding to the composed formulas, metric rows, definitions and data files it rests on, and marks it stale, with the exact change, when a build changes one. `konstruct crew watch` wakes it on a commit, a changed formula or definition, or a metric out of its usual range; `konstruct crew ask` runs it on demand. It writes a briefing as Markdown and as one offline HTML page, each number linked to its receipt, and `crew.json`; the MCP tools are `crew_ask` and `crew_memory` ([the crew](https://kodexlabsio.github.io/konstruct/guide/crew.html)).
- `konstruct attest`: a period's runs of `ask`, `crew` and `agent`, each read from the run record it wrote to `konstruct-out/runs/`, gathered into one ledger signed with ed25519: per run, the numbers stated, traced to a query Konstruct computed and refused by the answer guard, the claims the Auditor passed and struck, the definitions cited with their digests then, and the money at stake; the period's totals and rates; every file found, and each left out with its code; and the runs resting on a definition changed since. `konstruct attest verify` checks the ledger's form, totals, Merkle root, time of making and signature without the records, and with them every run again and every file found; `konstruct attest sample` draws runs by money at stake or uniformly from the root and a seed the relying party chooses, each with its measured part (the numbers it stated and the cells they read) and its path to the root, and `verify --seed --ledger` checks the sample was drawn from that seed and ledger. The MCP tools are `attest_build` and `attest_verify` ([the attest ledger](https://kodexlabsio.github.io/konstruct/guide/attest.html)).
- `konstruct joins`: the joins the data supports, found by reading column values read-only from the DuckDB or Postgres warehouse and the CSV seeds, with each proposal's containment and its 95% interval, distinct counts, cardinality and confidence, and whether the graph already has it, lacks it or declares the reverse ([joins found in the data](https://kodexlabsio.github.io/konstruct/guide/joins.html)).
- `konstruct benchmark`: each metric set against how 769 public dbt projects under permissive licences define the same one, from an atlas of their definitions read as structure (no SQL): the variants and the share of projects using each, which variant yours is, exactly how it differs from the most common one (a filter added or missing, another denominator, distinct or non-distinct counting, NULL handling, grain, joins) and the nearest public projects with links; `--json` and the MCP tool `benchmark_metric` give the same ([benchmarking a metric](https://kodexlabsio.github.io/konstruct/guide/benchmark.html)).
- `konstruct redefine`: change what a business term means once (`redefine "active customers" --where "order_date >= current_date - 30"`, or `--formula`) and every tool that computes it follows: it finds each implementation by the formula identity test, under any name, among the columns of SQL, dbt models and Airflow DAGs and the measures of LookML and Power BI, rewrites each SQL, dbt, Airflow and LookML implementation at the span of its condition or expression in its own syntax (byte for byte elsewhere) where it can be sure, and reports the rest, Power BI measures included, with its file and line, proves that each rewrite now computes the new definition and that no column that does not depend on one changed, and lists the dashboards whose number will move. The certificate names every input it searched and what it did not read. It writes a patch (when the certificate is proved) or, on a clean git tree, the files ([redefining a term](https://kodexlabsio.github.io/konstruct/guide/redefine.html))
- `konstruct compile-metric`: a metric asked for by entities and properties (`lifetime value --by customer.first_name --by month`), compiled to SQL without running it, joined only along relationships the project shows many-to-one, onto keys a test, a primary key or `konstruct verify` shows unique, with the required filters of its definition and every fact it rests on with its confidence; a query whose joins would repeat rows is refused, naming the link ([compiling metric queries](https://kodexlabsio.github.io/konstruct/guide/metric-queries.html)).
- `konstruct check-sql`: the SQL an agent writes, checked against the project before it runs, without running it: a measure that leaves out a filter its approved definition requires or computes it differently, a measure named for a term that reads only other terms' columns, a result still in cents of a column the project reads in whole units, a retired column, a join that repeats the rows a sum or count adds up, and names the project does not have, each with its fix and the corrected SQL. `--history` finds the same mistakes in the queries people already run in Snowflake, BigQuery and Databricks ([checking SQL](https://kodexlabsio.github.io/konstruct/guide/check-sql.html)).
- `konstruct conform`: the semantic layers deployed on data platforms, checked against what the code computes. It reads Snowflake semantic views (`CREATE SEMANTIC VIEW` files, and the YAML Snowflake returns), Databricks metric views and Apache Ossie models, composes each metric through the graph from its table's relation and compares it with the approved definitions and the other implementations of the same concept, with a witness when they differ, and checks keys, relationships and columns against the code's tests and joins. No reference SQL is written and no warehouse query runs. [Checking Semantic Layers](https://kodexlabsio.github.io/konstruct/guide/conform.html)
- `konstruct receipts`: a receipt for an answer, recording the formulas, row conditions, sources, business terms and verification state of the columns it rests on and the build it came from, and `konstruct receipts check`, which lists the answers whose basis has changed since, with the commit that changed it ([answer receipts](https://kodexlabsio.github.io/konstruct/guide/receipts.html)).
- `konstruct handshake`: how many customers two organisations share, what the shared ones are worth to one of them and whether their definitions agree, learned without either side showing the other a customer list. Three files travel over any channel (`start`, `answer`, `finish`); the identifiers are hashed to a ristretto255 point, blinded by a secret and shuffled, so a file holds nothing to test a guess against, and the optional sum is encrypted so only its owner can read the total. Lists are padded and each step prints what it reveals. A party that chooses what it sends (a probe identifier, values chosen to separate a total) can learn which customers are shared, and the minimum overlap controls only what a tool shows and what a receipt tells the other side ([private data handshake](https://kodexlabsio.github.io/konstruct/guide/handshake.html)).
- `konstruct pledge`: whether two lenders to one borrower hold the same collateral, and how much each advanced against it, learned without either showing its collateral schedule. Each asset is known by one or more keys (a VIN with its check digit tested, an invoice fingerprint of debtor, number, amount and date, a manufacturer and serial, or any identifier) and counted once; `konstruct pledge check` reports each key refused, with the reason, before anything is sent. `offer`, `answer` and `finish` exchange three files as the handshake does, padded, with each lender's amounts summed for that lender alone; `--reveal-matches`, given by both lenders, shows the lender that offered which of its own assets are shared. Both lenders sign the receipt with ed25519, the lender that offered with the key its offer names, it commits to each schedule and how it was read, and `konstruct pledge verify` checks it, each signature pinned to its role. `--counterparty` runs the check with several lenders, one pair at a time ([collateral pledge check](https://kodexlabsio.github.io/konstruct/guide/pledge.html)).
- Eight skills: `konstruct` for questions, and workflows for a safe change, reviewing a data change, reconciling two numbers, writing a correct query, defining terms, onboarding to a repository and exporting to a semantic layer.
- A Claude Code plugin (`/plugin marketplace add kodexlabsio/konstruct`, then `/plugin install konstruct@konstruct`) with the skills, the `/konstruct:impact`, `/konstruct:review`, `/konstruct:gate`, `/konstruct:explain` and `/konstruct:define` commands, a data-reviewer subagent and the MCP server.
- `konstruct hook`: a PostToolUse hook that runs the gate after an agent edits SQL or dbt YAML and gives it the findings, building from files alone without dbt or a warehouse.

### Lineage, the engine underneath

- `konstruct impact` and `konstruct trace`: everything downstream or upstream of a table or column, through dbt models, SQL files, warehouse views, Airflow and Dagster tasks, PySpark jobs, loaders and dashboards, with the transform at each step.
- `konstruct path`: how two tables or columns are connected.
- `konstruct explain`: a column's formula composed through every model upstream, down to source columns, with the joins and filters on the way; `--english` words it, its conditions, grain and terms in plain English by a fixed grammar, so the sentence says only what the SQL says ([in plain English](https://kodexlabsio.github.io/konstruct/guide/explain.html#in-plain-english)).
- `konstruct build --update`: an incremental rebuild that reanalyses only what changed.
- `konstruct search`, `konstruct describe`, `konstruct list` and `konstruct query`: find anything in the graph by name, inspect one node (a text column that `[categories] columns` lists, with few distinct values, shows them, with their counts, from the warehouse), list a kind, or ask in plain words.
- One graph across repositories that share a warehouse, and across warehouses.

### Where else to use it

- The command line: `konstruct init`, `konstruct build`, `konstruct status`, `konstruct open` and every command above, the commands that answer a question with `--json` output for scripts ([every command](https://kodexlabsio.github.io/konstruct/reference/cli.html)), versioned so that scripts keep working from one release to the next ([compatibility](https://kodexlabsio.github.io/konstruct/reference/outputs.html#compatibility)).
- Python: `konstruct.Project`, with [typed results](https://kodexlabsio.github.io/konstruct/reference/python-api.html) for every question.
- A browser: `graph.html`, [one offline documentation site](https://kodexlabsio.github.io/konstruct/guide/viewer.html) with a page for every model, column, task and business term (its SQL, tests and formulas), a lineage graph that takes dbt selectors down to columns, a map of the whole project at once, search, and an overview of coverage and conflicts, in 14 languages and checked against WCAG 2.2 AA with axe-core; `REPORT.md` and `ontology.yml` sit beside it for reading in a repository.
- A local server: `konstruct serve` serves the viewer with live reload and a read-only, versioned JSON API with an OpenAPI document ([the HTTP API](https://kodexlabsio.github.io/konstruct/reference/http-api.html)).
- Other tools: `konstruct export` writes OpenLineage events, Mermaid, Graphviz DOT, CSV and Apache Ossie, and the ontology as OWL in Turtle, a Snowflake semantic view, Databricks metric views and ODCS 3.2 data contracts, each saying what it leaves out ([exporting](https://kodexlabsio.github.io/konstruct/guide/exporting.html)).
- Plugins: installed Python packages add inputs, export formats, gate checks, ontology packs and MCP tools through entry points, each run only when a project enables it in `konstruct.toml`; `konstruct plugins` lists them ([writing a plugin](https://kodexlabsio.github.io/konstruct/guide/plugins.html)).

## Documentation

The full documentation is at **[kodexlabsio.github.io/konstruct](https://kodexlabsio.github.io/konstruct/)**:

- **Guide:** [inputs and how lineage works](https://kodexlabsio.github.io/konstruct/guide/inputs.html), [the viewer](https://kodexlabsio.github.io/konstruct/guide/viewer.html), [explain](https://kodexlabsio.github.io/konstruct/guide/explain.html), [verify](https://kodexlabsio.github.io/konstruct/guide/verify.html), [diligence packs](https://kodexlabsio.github.io/konstruct/guide/diligence.html), [reviewing changes](https://kodexlabsio.github.io/konstruct/guide/reviewing-changes.html), [business definitions](https://kodexlabsio.github.io/konstruct/guide/definitions.html), [the ontology](https://kodexlabsio.github.io/konstruct/guide/ontology.html), [joins found in the data](https://kodexlabsio.github.io/konstruct/guide/joins.html), [Apache Ossie models](https://kodexlabsio.github.io/konstruct/guide/ossie.html), [conflicts](https://kodexlabsio.github.io/konstruct/guide/conflicts.html), [usage](https://kodexlabsio.github.io/konstruct/guide/usage.html), [coding agents](https://kodexlabsio.github.io/konstruct/guide/agents.html), [asking questions](https://kodexlabsio.github.io/konstruct/guide/ask.html), [changes by Claude](https://kodexlabsio.github.io/konstruct/guide/agent.html)
- **Reference:** [commands](https://kodexlabsio.github.io/konstruct/reference/cli.html), [Python API](https://kodexlabsio.github.io/konstruct/reference/python-api.html), [MCP server](https://kodexlabsio.github.io/konstruct/reference/mcp.html), [configuration](https://kodexlabsio.github.io/konstruct/reference/configuration.html), [outputs](https://kodexlabsio.github.io/konstruct/reference/outputs.html), [limitations](https://kodexlabsio.github.io/konstruct/reference/limitations.html)
- **Project:** [development](https://kodexlabsio.github.io/konstruct/development.html), [contributing](CONTRIBUTING.md), [security](SECURITY.md), [changelog](CHANGELOG.md)
- **Paper:** [Konstruct: Column-Level Lineage Checked Against the Data](https://kodexlabsio.github.io/konstruct/paper/konstruct.pdf), the design, the verification method and its soundness, and the evaluation, with every measurement of Konstruct regenerated from the code
- **Manifesto:** [truth in data](MANIFESTO.md), what Konstruct believes and the commitments it makes to its users

## Star History

<p align="center">
<a href="https://www.star-history.com/#kodexlabsio/konstruct&Date">
<picture>
<source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/svg?repos=kodexlabsio/konstruct&type=Date&theme=dark" />
<source media="(prefers-color-scheme: light)" srcset="https://api.star-history.com/svg?repos=kodexlabsio/konstruct&type=Date" />
<img alt="Star history of kodexlabsio/konstruct" src="https://api.star-history.com/svg?repos=kodexlabsio/konstruct&type=Date" width="100%" />
</picture>
</a>
</p>

## Contributing and Security

Bug reports with a small failing case are the most useful contribution; [CONTRIBUTING.md](CONTRIBUTING.md) explains how to report one or propose a change. [SECURITY.md](SECURITY.md) covers reporting a vulnerability and what Konstruct executes, reads and writes: it never imports DAG code, renders dbt Jinja in a sandbox, makes no requests beyond the warehouses you configure and the repositories and dbt packages you ask it to fetch, and collects no telemetry.

## Licence

MIT. See [LICENSE](LICENSE). The generated ontology packs are made from connector schemas under the Apache-2.0 and MIT licences, which [SOURCES.json](konstruct/semantics/ontologies/SOURCES.json) lists repository by repository, and the viewer embeds the Manrope and JetBrains Mono fonts under the SIL Open Font License, and the definition atlas is read from public dbt projects under the MIT, Apache-2.0 and BSD-3-Clause licences, each listed with its copyright line in [atlas-sources.txt](licenses/atlas-sources.txt), so the package's licence expression is MIT AND Apache-2.0 AND BSD-3-Clause AND OFL-1.1. The jaffle_shop example keeps its own Apache-2.0 licence. The licence texts are in [licenses/](licenses/), each named for what it covers: `konstruct.txt` (Konstruct, the root LICENSE), `ontology-packs-apache-2.0.txt` and `ontology-packs.txt` (the generated packs' sources under Apache-2.0, and each other source's licence with its copyright notice), `manrope.txt` and `jetbrains-mono.txt` (the fonts), `odcs-schema-apache-2.0.txt` (the licence of the ODCS JSON Schema the tests validate against), and `atlas-sources.txt`, `atlas-sources-licences.txt`, `atlas-sources-apache-2.0.txt` and `atlas-sources-notices.txt` (the projects the definition atlas is read from, their licences and the NOTICE files of those under Apache-2.0). The architecture diagram uses icons from the [Excalidraw libraries](https://github.com/excalidraw/excalidraw-libraries), published under the MIT licence.

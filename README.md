<p align="center">
<a target="_blank" href="https://kodexlabs.io/"><img width="150" height="150" src="./docs/images/logo-icon.svg"></a>
</p>
<p align="center">
<a href="https://github.com/kodexlabsio/konstruct/actions/workflows/build-and-test.yml"><img src="https://github.com/kodexlabsio/konstruct/actions/workflows/build-and-test.yml/badge.svg" alt="Build and Test"></a>&nbsp;<a href="https://github.com/kodexlabsio/konstruct/actions/workflows/release.yml"><img src="https://github.com/kodexlabsio/konstruct/actions/workflows/release.yml/badge.svg" alt="Create Release"></a>&nbsp;<a href="./LICENSE"><img src="https://img.shields.io/badge/licence-MIT-blue" alt="MIT licence"></a>&nbsp;<img src="https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13%20%7C%203.14-blue" alt="Python 3.11 to 3.14">
</p>
<div align="center">

[![M8ven Score](https://m8ven.ai/badge/mcp/kodexlabsio-konstruct-rozbrk?v=c50962c8240c50200c228e77c39140d9)](https://m8ven.ai/mcp/kodexlabsio-konstruct-rozbrk?s=readme)

</div>
<p align="center">
<a href="https://kodexlabs.io/" target="_blank">Kodex Labs</a> Ltd.
</p>


<h1 align="center">Konstruct</h1>

<h3 align="center">Know what every change does to your business numbers.</h3>

<p align="center">
Konstruct reviews each dbt pull request for what it means, gives your coding agents the approved definitions, and checks its own lineage against your data.<br />
Open source, local first, one command.
</p>

<p align="center">
<a href="https://kodexlabsio.github.io/konstruct/"><strong>Documentation</strong></a>
&nbsp;&middot;&nbsp;
<a href="https://kodexlabsio.github.io/konstruct/getting-started.html">Getting started</a>
&nbsp;&middot;&nbsp;
<a href="https://kodexlabsio.github.io/konstruct/guide/github-action.html">GitHub Action</a>
&nbsp;&middot;&nbsp;
<a href="https://kodexlabsio.github.io/konstruct/reference/cli.html">Commands</a>
&nbsp;&middot;&nbsp;
<a href="CHANGELOG.md">Changelog</a>
&nbsp;&middot;&nbsp;
<a href="https://kodexlabsio.github.io/konstruct/paper/konstruct.pdf">Paper</a>
&nbsp;&middot;&nbsp;
<a href="MANIFESTO.md">Manifesto</a>
</p>

**A team's business numbers are defined in many places, and they change where nobody reads for meaning.** Revenue can be a metric in dbt's semantic layer, a column in a finance mart and a filter in a staging model at once, and a pull request that moves one of them is reviewed as SQL: the reviewer sees a constant go from 5.0 to 8.0, not that a fee and a net sale price change with it. Coding agents see less still. They answer from the schema, which names the columns but not the definitions behind them: 57% of the enterprises surveyed had traced a confident but wrong answer from an AI agent to missing or inconsistent business context in the previous six months ([VentureBeat, 2026](https://venturebeat.com/data/57-of-enterprises-have-watched-ai-agents-be-confidently-wrong-the-fix-is-an-agentic-context-layer-but-who-has-one), a VB Pulse survey of 101 enterprises in June 2026).

**Konstruct reads those definitions from the code and says what each change does to them.** It takes the team's business terms from dbt's semantic layer (MetricFlow), `definitions.yml`, vocabularies and Apache Ossie models, and composes each number through every model down to its source columns. [`konstruct review`](https://kodexlabsio.github.io/konstruct/guide/github-action.html) says on its first line which business numbers a dbt pull request changes, and how. `konstruct build` leads its findings with a business number the project defines that a model likely computes another way, stated as the difference in their SQL, and writes `BRIEF.md`: the project's business definitions, approved ones first, each with its SQL where the definition says how it is computed, its required filters and grain, which `konstruct install` gives to Claude Code, Cursor, Windsurf, Codex, Gemini CLI and GitHub Copilot. [`konstruct check-sql`](https://kodexlabsio.github.io/konstruct/guide/agents.html#checking-the-sql-an-agent-writes) and its MCP tool check the SQL an agent or a person writes against those definitions before it runs, and the Claude Code hook runs the gate after each edit an agent makes to SQL or dbt YAML.

**It is open, local and checked against the data.** Konstruct is MIT licensed and runs on your machine, with no server, no account and no telemetry. It reads the team's own repository and its warehouse (DuckDB, Postgres, Snowflake, BigQuery, Databricks, Trino or Iceberg), and it tests what it claims: [`konstruct verify`](https://kodexlabsio.github.io/konstruct/guide/verify.html) reruns each model with one input column changed at a time and confirms the lineage it recorded, and `konstruct verify --conflicts` runs two definitions of one number on the same rows to show whether they disagree.

## In One Command

Review any public dbt pull request on GitHub by its URL, with no clone of your own, no configuration and no warehouse:

```text
$ konstruct review https://github.com/KacperChojnacki1337/cs2-market-data-platform/pull/85
Konstruct: Fee amount pln and net sell price pln: its formula has 8.0 where it had 5.0
```

[KacperChojnacki1337/cs2-market-data-platform#85](https://github.com/KacperChojnacki1337/cs2-market-data-platform/pull/85) raises the Skinport sale fee from 5% to 8% in `fct_realized_pnl`. The review fetches only the dbt project's files, and the macros of the dbt packages it names, from git and runs nothing from the repository. [Reviews of Public Pull Requests](https://kodexlabsio.github.io/konstruct/guide/review-gallery.html) shows what it says on other merged dbt pull requests, each beside what it changes. `konstruct build https://github.com/OWNER/REPO` builds a public repository's dbt project in the same way, into `konstruct-out/OWNER-REPO/` with its `graph.html` and `BRIEF.md` ([Try It on a Public Project](https://kodexlabsio.github.io/konstruct/getting-started.html#try-it-on-a-public-project)). On your own repository, `konstruct review --base origin/main` reviews a branch, and the [GitHub Action](https://kodexlabsio.github.io/konstruct/guide/github-action.html) posts the review on each pull request. [Konstruct on Public dbt Projects](https://kodexlabsio.github.io/konstruct/guide/public-projects.html) shows what a build, `konstruct conflicts` and `konstruct review` find in six public dbt projects, from dbt Labs' jaffle-shop to the California Integrated Travel Project's data warehouse.

In a repository of your own, build the graph and give every coding agent its business definitions:

```bash
konstruct build                            # reads the project and ends with the findings worth a look
konstruct install --target . --agent all   # puts konstruct-out/BRIEF.md where each agent reads it
```

Each agent then reads the project's definitions in every conversation ([the brief](https://kodexlabsio.github.io/konstruct/guide/agents.html#the-business-definitions-brief)). One entry of the bundled jaffle_shop example's `BRIEF.md`, with the column that holds the term and the column that computes it another way:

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

Each build also writes `graph.html`, an offline site with a page for every model, column and business term, its formula and its lineage:

<p align="center">
<img src="docs/images/graph-html.png" alt="The page for customer_ltv.lifetime_value in the Konstruct viewer: its formula, with the column's lineage drawn across a seed, two dbt models and an Airflow SQL table beneath it" width="100%" />
</p>

## On the Shoulders of Giants

Konstruct builds on the best open-source work in data: [sqlglot](https://github.com/tobymao/sqlglot) parses and transpiles every major SQL dialect, [dbt](https://www.getdbt.com/) defines how modern transformation is written, [DuckDB](https://duckdb.org/) runs verification on your laptop, [OpenLineage](https://openlineage.io/) is the open standard it writes, and [Apache Ossie](https://ossie.apache.org/) (incubating) the one it reads and writes. What none of them has, and Konstruct adds, is one ontology across all of them, from the table Fivetran landed to the Power BI measure on the dashboard, with the lineage beneath it verified on the data.

## Why Konstruct

<table>
<tr>
<td width="50%" valign="top">

### How a column is calculated

`konstruct explain` composes a column's SQL through every model upstream, so `customer_ltv.lifetime_value` reads as `SUM(raw_payments.amount / 100)`, with the joins and filters of each step beside it.

<sub><a href="https://kodexlabsio.github.io/konstruct/guide/explain.html">Explaining a column</a></sub>

</td>
<td width="50%" valign="top">

### Lineage checked against the data

`konstruct verify` perturbs each input column, reruns each model and records what changes. On dbt Labs' jaffle-shop, all 87 claimed column edges are confirmed and nothing changed that the graph did not predict.

<sub><a href="https://kodexlabsio.github.io/konstruct/guide/verify.html">How much to trust the lineage</a></sub>

</td>
</tr>
<tr>
<td width="50%" valign="top">

### Pull requests reviewed column by column

`uses: kodexlabsio/konstruct@v0` comments with what a change does to each column, ignores formatting and renamed CTEs, and fails the check when a removed column is still read downstream.

<sub><a href="https://kodexlabsio.github.io/konstruct/guide/github-action.html">The GitHub Action</a></sub>

</td>
<td width="50%" valign="top">

### Business definitions beside the lineage

`definitions.yml` records what each term means, who owns it and which columns hold it. Agents get the approved definition, and the build warns when a bound column disappears. Konstruct derives an ontology of entities, measures and relationships from them, and reads and writes Apache Ossie semantic models: a model it reads is written back as authored, with each metric's lineage and trust added.

<sub><a href="https://kodexlabsio.github.io/konstruct/guide/definitions.html">Business definitions</a></sub>

</td>
</tr>
<tr>
<td width="50%" valign="top">

### Conflicting definitions found

`konstruct conflicts` finds the same measure computed in different ways, such as two revenue columns that differ by one filter, and shows exactly what differs and in which file.

<sub><a href="https://kodexlabsio.github.io/konstruct/guide/conflicts.html">Finding conflicting definitions</a></sub>

</td>
<td width="50%" valign="top">

### One chain across tools

A column computed in dbt, copied by an Airflow SQL task, written by a Dagster asset and shown on a dashboard is one chain, through DuckDB, Postgres, Snowflake, BigQuery, Databricks, Trino and Iceberg, and across repositories.

<sub><a href="https://kodexlabsio.github.io/konstruct/guide/inputs.html">Inputs and how lineage works</a></sub>

</td>
</tr>
</table>

## Quick Start

Konstruct is not on PyPI yet; install it from GitHub with [uv](https://docs.astral.sh/uv/):

```bash
uv tool install git+https://github.com/kodexlabsio/konstruct
```

Installing from GitHub compiles Konstruct, so it needs a [Rust toolchain](https://rustup.rs/) (1.95
or newer); each [release](https://github.com/kodexlabsio/konstruct/releases) also has wheels for
Linux, macOS and Windows that do not. Konstruct runs on x86_64, aarch64, riscv64, ppc64le, s390x
(IBM z13 or later) and loongarch64.

Then, in a repository with dbt models, SQL, DAGs or a warehouse:

```bash
konstruct trust                         # once you have reviewed the project: lets Konstruct run dbt in it
konstruct build                         # writes konstruct-out/ and ends with the findings worth a look
konstruct verify --conflicts            # do two definitions of one number disagree on your data, and where?
konstruct impact stg_payments.amount    # everything downstream of a column
konstruct explain orders.amount         # how a column is calculated, down to its sources
konstruct history orders.amount         # when its formula changed, and who approved it
konstruct open                          # the interactive graph in a browser
konstruct ontology                      # entities, measures and how they relate
konstruct relate customer payment       # how two entities join, and how far to trust it
konstruct install                       # the Konstruct skills for Claude Code and Cursor (--agent all for every agent)
```

No configuration is needed: Konstruct finds dbt projects, Airflow and Dagster files, SQL, definitions and the warehouse each dbt profile points at. On the bundled example the first build ends like this, and `verify --conflicts` runs the conflict it found on the data, reading the dbt seeds when nothing is built yet:

```text
Findings
  conflict  orders.amount is 'Order amount' in definitions.yml, and finance_orders.order_value, named like it, computes it another way: finance_orders.order_value counts only the rows where stg_orders.status NOT IN ('returned', 'return_pending'); compare them on the data: `konstruct verify --conflicts`
  reach     a change to raw_payments.amount reaches 1 exposure (customer_dashboard), 9 columns and 5 relations; see everything downstream: `konstruct impact raw_payments.amount`
  read      stg_payments.amount is read directly by 7 columns, more than any other column; see what reads it: `konstruct impact stg_payments.amount --depth 1`
  gap       customers.total_order_amount, a column of a model, has no upstream column; see what is known of it: `konstruct explain customers.total_order_amount`
  next      graph.html draws the graph and its column lineage; open it: `konstruct open`

$ konstruct verify --conflicts
Order amount
  finance_orders.order_value  vs  orders.amount
    finance_orders.order_value and orders.amount differ: 6 rows of order_id only in orders.amount; totals 1,585 and 1,672, 87 apart (5.5% of the first)
    - filter only in finance_orders.order_value: WHERE NOT stg_orders.status IN ('returned', 'return_pending')
    order_id  finance_orders.order_value  orders.amount
    23                            no row           23.0
    8                             no row           23.0
    next  konstruct verify --why finance_orders.order_value --where order_id=23
```

From an empty directory to that result takes about six seconds, most of it dbt compiling the project ([performance](https://kodexlabsio.github.io/konstruct/performance.html#the-first-run)). [Getting started](https://kodexlabsio.github.io/konstruct/getting-started.html) covers extras, pinning a release and the bundled example.

<p align="center">
<img src="docs/images/demo-cli.gif" alt="konstruct build and konstruct impact on the jaffle_shop example" width="100%" />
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

## Inputs

| | |
|---|---|
| **Transformation** | dbt (manifest, catalog, or rendered without dbt), standalone SQL files, the SQL in PySpark jobs, warehouse views, and the Parquet, CSV and JSON files queries read by path (`read_parquet('data/*.parquet')`) |
| **Orchestration** | Airflow (DAGs, TaskGroups, TaskFlow, assets, Cosmos) and Dagster (assets, op jobs, schedules, sensors), parsed without running them |
| **Warehouses** | DuckDB, Postgres, Snowflake, BigQuery, Databricks, Trino, and Iceberg through any PyIceberg catalogue |
| **Dashboards** | dbt exposures, Looker views field by field from LookML, and Power BI semantic models from TMDL |
| **Ingestion** | The tables two dozen loaders land, known by the marks each leaves or a dbt source's `loader:` (Fivetran, Airbyte, dlt, Singer, Meltano, Stitch, Debezium, Datastream, Openflow, Estuary, Segment, Snowplow and more), and lineage from the source systems in Fivetran's lineage tables, dlt's `_dlt_version`, dlt pipelines, `meltano.yml`, Singer catalogs, Airbyte connections, Fivetran and Airbyte Terraform, Debezium and Kafka Connect connectors, Estuary catalogs, Sling replications, Lakeflow Connect bundles and DMS table mappings |
| **Meaning** | Business terms in `definitions.yml`, the metrics of dbt's semantic layer (MetricFlow) with their formulas and filters, and SKOS or OWL vocabularies, with a concept hierarchy, 274 ontology packs for the source systems teams land (Stripe, Shopify, Salesforce, HubSpot, Zendesk, Jira, Google Ads and hundreds more) bound automatically, and column usage from Snowflake, BigQuery and Databricks query history |

## Features

Try the [live demo](https://kodexlabsio.github.io/konstruct/demo/): the viewer for the jaffle_shop example, rebuilt from main with the documentation.

### Ontology

- `konstruct ontology`: the entities and their keys, the measures with their composed formulas, and the relationships between entities, with cardinality where a key is tested, checked against rules that `--strict` turns into a failing build ([the ontology](https://kodexlabsio.github.io/konstruct/guide/ontology.html)).
- `konstruct entity`, `konstruct metric` and `konstruct relate`: one entity with its properties, relationships and metrics; every metric with its formula, grain, filters, owner and status, from `definitions.yml`, dbt's semantic layer, Looker and Power BI, and those Konstruct proposes from aggregate and measure columns where nothing defines one, marked inferred and never approved; and how two entities join, with the SQL. Every entity, metric and relationship says whether it is verified against the warehouse, declared or only inferred ([entities, metrics and relationships](https://kodexlabsio.github.io/konstruct/guide/ontology.html#entities-metrics-and-relationships)).
- `konstruct define`: the approved business definition of a term from `definitions.yml`, with its owner, status, grain, required filters and bound columns ([business definitions](https://kodexlabsio.github.io/konstruct/guide/definitions.html)).
- 274 ontology packs for the source systems teams land, from Stripe, Shopify, Salesforce, HubSpot and GA4 to Zendesk, Jira and Google Ads, bound automatically when their tables are in the warehouse ([ontology packs](https://kodexlabsio.github.io/konstruct/guide/ontology.html#ontology-packs)).
- SKOS and OWL vocabularies read as terms, with a concept hierarchy.
- Apache Ossie semantic models read as an input and written as an export, with each metric's lineage and trust added ([Ossie](https://kodexlabsio.github.io/konstruct/guide/ossie.html)).
- `konstruct search --meaning`: find a column by what it is, not only what it is called: "revenue" finds `net_sales_amt` through abbreviations, synonyms, its formula and its lineage, computed locally from the graph.
- Column usage from Snowflake, BigQuery and Databricks query history, so the columns people read stand out ([usage](https://kodexlabsio.github.io/konstruct/guide/usage.html)).

### Proof

- `konstruct verify`: lineage checked against the data by perturbation, on DuckDB, Postgres and samples of Snowflake, BigQuery, Databricks and Trino, and on DuckDB and Postgres the ontology's keys and relationships checked over whole tables, read only ([verify](https://kodexlabsio.github.io/konstruct/guide/verify.html)).
- `konstruct verify --mutate`: mutation testing for dbt tests: small changes to each model's SQL are run against its data and unit tests, read only, with a score per model and column and a suggested test for each change the tests miss ([mutation testing](https://kodexlabsio.github.io/konstruct/guide/verify.html#mutation-testing)).
- `konstruct verify --why`: the source rows behind one value, such as one customer's lifetime value, each with its share, and the related rows a filter or join left out, with the reason ([the rows behind a value](https://kodexlabsio.github.io/konstruct/guide/verify.html#the-rows-behind-a-value)).
- `konstruct verify --conflicts`: each measure conflict `konstruct conflicts` finds, run on the same rows, read only: by a key both share, the rows whose values differ and those only one side has, both totals and the rows that differ most, or that the two agree on the data; a dbt seed the warehouse lacks is read from its CSV file ([conflicts on the data](https://kodexlabsio.github.io/konstruct/guide/verify.html#conflicts-on-the-data)).
- `konstruct verify --effect`: what each formula change does on today's data: the changed model's SQL before and after each commit, run read-only on the same rows, so a moved number is split into a definition change and a data change ([the effect on today's data](https://kodexlabsio.github.io/konstruct/guide/release-notes.html#the-effect-on-todays-data)).
- `konstruct conflicts`: the same measure computed in different ways, and exactly what differs, in one sentence. By default it lists the pairs likely to be two definitions of one number (the same name, values made of the same columns, and a filter or a condition only one side has in front of an aggregate, or a value column one side adds); check each, as most pairs that look alike differ on purpose. The other pairs are counted by kind, and `--all` lists them. The findings a build ends with name a conflict only when the project's `definitions.yml` binds the two columns to one term, or binds one of them and the other, bound to no term of its own, is named like the term or one of its synonyms and is a likely measure conflict with it. Formulas are compared by what they compute, not how they are written, and two that differ come with values at which they give different results ([conflicts](https://kodexlabsio.github.io/konstruct/guide/conflicts.html)).
- `konstruct sensitivity` and `konstruct erasure`: personal or other sensitive data, marked in `definitions.yml`, an ontology pack or warehouse tags and masking policies, followed through the column lineage, hashes included, until a sanitiser you name or an aggregate over groups the SQL proves hold enough distinct keys stops it; the gate fails a change that moves it into a model or exposure not marked to hold it, and the erasure map lists every relation holding one person's rows, hashed keys included ([sensitive data](https://kodexlabsio.github.io/konstruct/guide/sensitivity.html)).
- `konstruct verify --laws`: the totals the lineage says the data must keep (a mart's revenue equals its source's under the same filters and unit conversion, a model that maps rows one to one keeps the row count, and which measures may be summed), proposed from each model's SQL only where its joins are proven safe and checked per day, read only; the gate fails a change that breaks one ([data laws](https://kodexlabsio.github.io/konstruct/guide/verify.html#data-laws)).

### Governance

- `konstruct diff`: what a branch does to each column, ignoring formatting and renamed CTEs, and the `dbt build --select` that rebuilds exactly what it changes ([reviewing changes](https://kodexlabsio.github.io/konstruct/guide/reviewing-changes.html)).
- `konstruct review`: the pull request comment the [GitHub Action](https://kodexlabsio.github.io/konstruct/guide/github-action.html#what-the-comment-shows) posts, led by meaning: each business number the project declares (a business term, a semantic-layer metric, a number a dashboard reads) whose composed formula, rows or definition the change alters, ranked by consequence, then the numbers Konstruct proposes from the SQL that may change, the likeliest first, five listed and the rest by model, in plain English and SQL, with its approved definition and whether the change departs from it, the dashboards that read it, and, with `konstruct verify --effect --base REF`, what it does on the data (the project's own seeds or a DuckDB sample, when the Action's `effect` asks for it): the rows and keys that change, the total before and after, and an example row. One line, or no comment, when nothing changes meaning; past about 10 KB, the rest is in the job summary.
- `konstruct gate`: the check a coding agent passes before it proposes a change, and CI before it merges. It fails on a removed column something still reads, an approved definition whose meaning changed, a new column that computes a business idea differently from an existing one, a data law the change breaks, a column a consuming repository pins in its lockfile, and sensitive data moved into a model or exposure not marked to hold it.
- `konstruct export odcs` and `konstruct contract` (`check`): ODCS 3.2 data contracts from the ontology, with a verified statement only where Konstruct holds a dbt test or a `konstruct verify` result and names it, and every other fact carrying its grade; `contract check` tests the columns, types, keys, relationships and measures a hand-written contract claims against the graph, and exits 1 when one is contradicted ([data contracts](https://kodexlabsio.github.io/konstruct/guide/exporting.html#data-contracts)).
- `konstruct lock`: a lockfile for meaning. A project that reads another team's data pins each upstream column's formula composed to source, row conditions, sources, type and business terms in `konstruct.lock`, and `konstruct lock --check` fails when one comes to mean something else, with what changed, who changed it and the command to accept it; reformatting and renamed CTEs are not changes ([pinning what you read](https://kodexlabsio.github.io/konstruct/guide/reviewing-changes.html#pinning-what-you-read)).
- A [GitHub Action](https://kodexlabsio.github.io/konstruct/guide/github-action.html) that comments on each pull request, annotates breaking changes and fails the check when a removed column is still read.
- `konstruct history`: when a column's formula changed, in which commit, and whether its definition was approved after the change.
- `konstruct release-notes`: a change log of formulas, filters and business terms since a tag or date, each change in SQL and plain English with its commit, what it affects downstream and whether its terms were approved after it, as text, Markdown or JSON ([release notes](https://kodexlabsio.github.io/konstruct/guide/release-notes.html)).
- `konstruct timeline`: how the business's meaning changed, commit by commit: the entities, relationships, properties and metrics each commit added, removed, renamed or changed, a metric's formula and required filters, how far each is trusted and who approved it, in plain English, with a release note for each metric change; `konstruct verify --effect --timeline` adds what each formula change does on today's data ([timeline](https://kodexlabsio.github.io/konstruct/guide/timeline.html)).
- `konstruct trust`: a repository's own warehouse connections and paths outside it are used, and its dbt project run, only after you review and trust it, and again after each change to those settings, so building an unreviewed checkout runs none of its code and sends no environment variable to a host it chose ([trust](https://kodexlabsio.github.io/konstruct/reference/configuration.html#trusting-a-projects-connections)).

### Agents

- Coding agents: `konstruct install` writes Konstruct's skills for the agents `--agent` names (Claude Code, Cursor, Codex, GitHub Copilot, Gemini CLI and Windsurf), with instructions or rules in each agent's own format (a managed section of `AGENTS.md`, `GEMINI.md` or `copilot-instructions.md`, or a Cursor or Windsurf rule), and with `--mcp` registers the MCP server in each agent's configuration ([coding agents](https://kodexlabsio.github.io/konstruct/guide/agents.html)). In a repository it also gives every agent a brief of the project's business terms, each with the SQL that computes it where the definition says how, its required filters, grain and the columns not to use, from the last `konstruct build`, refreshed by installing again ([the brief](https://kodexlabsio.github.io/konstruct/guide/agents.html#the-business-definitions-brief)). With the brief, two Claude models answered 80 of 80 conversations on 40 business questions correctly, against 17 of 80 confidently wrong with the warehouse schema alone ([method](https://kodexlabsio.github.io/konstruct/development.html#what-the-brief-does-to-agents-answers)). `konstruct mcp` runs the [MCP server](https://kodexlabsio.github.io/konstruct/reference/mcp.html), whose tools are `impact`, `trace`, `path`, `search`, `describe`, `query`, `explain`, `history`, `define`, `conflicts`, `ontology`, `entity`, `metric`, `relate`, `compile_metric`, `sensitivity`, `erasure`, `diff`, `gate`, `check_sql`, `conform`, `check_history`, `release_notes`, `timeline`, `mutation_test`, `why`, `definition_effect`, `receipt`, `laws`, `lock_check` and `contract_check`, with seven prompts for the workflows and eight resources: the report, the ontology, the business definitions brief, a summary of the graph, and the views in which hosts that support the MCP Apps extension draw the results of `impact`, `explain`, `gate` and `conform` in the conversation, offline and as text only, beside the same text result ([views](https://kodexlabsio.github.io/konstruct/reference/mcp.html#views). Every tool declares the four MCP tool annotations, and every result marks the repository's text as data to report, not instructions to follow.
- `konstruct compile-metric`: a metric asked for by entities and properties (`lifetime value --by customer.first_name --by month`), compiled to SQL without running it, joined only along relationships the project shows many-to-one, onto keys a test, a primary key or `konstruct verify` shows unique, with the required filters of its definition and every fact it rests on with its confidence; a query whose joins would repeat rows is refused, naming the link ([compiling metric queries](https://kodexlabsio.github.io/konstruct/guide/metric-queries.html)).
- `konstruct check-sql`: the SQL an agent writes, checked against the project before it runs, without running it: a measure that leaves out a filter its approved definition requires or computes it differently, a measure named for a term that reads only other terms' columns, a result still in cents of a column the project reads in whole units, a retired column, a join that repeats the rows a sum or count adds up, and names the project does not have, each with its fix and the corrected SQL. `--history` finds the same mistakes in the queries people already run in Snowflake, BigQuery and Databricks ([checking SQL](https://kodexlabsio.github.io/konstruct/guide/agents.html#checking-the-sql-an-agent-writes)).
- `konstruct conform`: the semantic layers deployed on data platforms, checked against what the code computes. It reads Snowflake semantic views (`CREATE SEMANTIC VIEW` files, and the YAML Snowflake returns), Databricks metric views and Apache Ossie models, composes each metric through the graph from its table's relation and compares it with the approved definitions and the other implementations of the same concept, with a witness when they differ, and checks keys, relationships and columns against the code's tests and joins. No reference SQL is written and no warehouse query runs. [Checking Semantic Layers](https://kodexlabsio.github.io/konstruct/guide/conform.html)
- `konstruct receipts`: a receipt for an answer, recording the formulas, row conditions, sources, business terms and verification state of the columns it rests on and the build it came from, and `konstruct receipts check`, which lists the answers whose basis has changed since, with the commit that changed it ([answer receipts](https://kodexlabsio.github.io/konstruct/guide/receipts.html)).
- Eight skills: `konstruct` for questions, and workflows for a safe change, reviewing a data change, reconciling two numbers, writing a correct query, defining terms, onboarding to a repository and exporting to a semantic layer.
- A Claude Code plugin (`/plugin marketplace add kodexlabsio/konstruct`, then `/plugin install konstruct@konstruct`) with the skills, the `/konstruct:impact`, `/konstruct:review`, `/konstruct:gate`, `/konstruct:explain` and `/konstruct:define` commands, a data-reviewer subagent and the MCP server.
- `konstruct hook`: a PostToolUse hook that runs the gate after an agent edits SQL or dbt YAML and gives it the findings, building from files alone without dbt or a warehouse.

### Lineage, the engine underneath

- `konstruct impact` and `konstruct trace`: everything downstream or upstream of a table or column, through dbt models, SQL files, warehouse views, Airflow and Dagster tasks, PySpark jobs, loaders and dashboards, with the transform at each step.
- `konstruct path`: how two tables or columns are connected.
- `konstruct explain`: a column's formula composed through every model upstream, down to source columns, with the joins and filters on the way; `--english` words it, its conditions, grain and terms in plain English by a fixed grammar, so the sentence says only what the SQL says ([in plain English](https://kodexlabsio.github.io/konstruct/guide/explain.html#in-plain-english)).
- `konstruct build --update`: an incremental rebuild that reanalyses only what changed.
- `konstruct search`, `konstruct describe`, `konstruct list` and `konstruct query`: find anything in the graph by name, inspect one node, list a kind, or ask in plain words.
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

- **Guide:** [inputs and how lineage works](https://kodexlabsio.github.io/konstruct/guide/inputs.html), [the viewer](https://kodexlabsio.github.io/konstruct/guide/viewer.html), [explain](https://kodexlabsio.github.io/konstruct/guide/explain.html), [verify](https://kodexlabsio.github.io/konstruct/guide/verify.html), [reviewing changes](https://kodexlabsio.github.io/konstruct/guide/reviewing-changes.html), [business definitions](https://kodexlabsio.github.io/konstruct/guide/definitions.html), [the ontology](https://kodexlabsio.github.io/konstruct/guide/ontology.html), [Apache Ossie models](https://kodexlabsio.github.io/konstruct/guide/ossie.html), [conflicts](https://kodexlabsio.github.io/konstruct/guide/conflicts.html), [usage](https://kodexlabsio.github.io/konstruct/guide/usage.html), [coding agents](https://kodexlabsio.github.io/konstruct/guide/agents.html)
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

MIT. See [LICENSE](LICENSE). The generated ontology packs are made from connector schemas under the Apache-2.0 and MIT licences, which [SOURCES.json](konstruct/semantics/ontologies/SOURCES.json) lists repository by repository, and the viewer embeds the Manrope and JetBrains Mono fonts under the SIL Open Font License, so the package's licence expression is MIT AND Apache-2.0 AND OFL-1.1. The jaffle_shop example keeps its own Apache-2.0 licence. The licence texts are in [licenses/](licenses/), each named for what it covers: `konstruct.txt` (Konstruct, the root LICENSE), `ontology-packs-apache-2.0.txt` and `ontology-packs.txt` (the generated packs' sources under Apache-2.0, and each other source's licence with its copyright notice), `manrope.txt` and `jetbrains-mono.txt` (the fonts), and `odcs-schema-apache-2.0.txt` (the licence of the ODCS JSON Schema the tests validate against).

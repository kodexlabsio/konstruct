# Konstruct

**An ontology of a business derived from its data stack, with the column-level lineage beneath it checked against the warehouse, for people and AI agents.**

Konstruct reads a data repository and its warehouse. From them it builds a graph of every table, column, model, task, test and dashboard, with the lineage of each column parsed from the code. On top of that graph it derives the business they describe: the entities and their keys, the measures and their formulas, and the definitions bound to columns.

It checks the lineage against the data, checks each change before it merges, and can prove a number to someone who cannot see the data. It runs locally in one command, with no server and no account. You can ask it questions from the command line, Python, an MCP server for coding agents, a GitHub Action or a single offline HTML page.

![graph.html showing the lineage of customer_ltv.lifetime_value: four columns across an Airflow SQL table, two dbt models and a seed, each verified, with the formula SUM(raw_payments.amount / 100)](images/graph-html.png)

## Where to start

| I want to | Read |
|---|---|
| Install it and build my first graph | [Getting started](getting-started.md) |
| Know which tools and files it reads | [Reading your data stack](guide/connect.md) |
| Find a column, see how it is calculated, or open the graph | [Exploring the lineage](guide/explore.md) |
| Define business terms and see the ontology | [Business meaning](guide/meaning.md) |
| Review a pull request or see how a metric changed over time | [Changes and history](guide/changes.md) |
| Check the lineage against the data, prove a figure to someone else, or audit financial statements | [Proof and trust](guide/trust.md) |
| Use it from Claude Code or another coding agent, or ask Claude questions about the data | [AI agents](guide/ai.md) |
| Look up a command, setting, MCP tool or output file | [Reference](reference/index.md) |

## What it does

**Reads the whole stack.** dbt, SQL, Airflow, Dagster, Spark and Databricks notebooks, Azure Data Factory, Synapse and Fabric pipelines, SSIS packages, Alteryx workflows, Informatica PowerCenter exports, Looker and Power BI. A column computed in dbt, copied by an Airflow task and shown on a dashboard is one lineage chain.

**Explains every column.** `konstruct explain` composes a column's SQL through every model upstream, so `customer_ltv.lifetime_value` reads as `SUM(raw_payments.amount / 100)`. Search finds columns by meaning: a search for "revenue" finds `net_sales_amt`.

**Checks itself against the data.** `konstruct verify` changes each input column, reruns each model and records which outputs move. On dbt Labs' jaffle-shop all 87 claimed column edges are confirmed.

**Derives the business ontology.** Entities, keys, relationships and measures are read from the code and tests and written to `ontology.yml` on every build. `definitions.yml`, glossaries and 274 ontology packs add what code cannot say.

**Reviews changes column by column.** The GitHub Action comments on each pull request with what the change does to each column, and fails when a removed column is still read downstream.

**Proves figures without sharing the data.** `konstruct assure` audits a company's financial statement lines from its own code and warehouse, and writes a signed audit that a regulator, an investor or a board checks with `konstruct assure verify`, without the data. It is not a statutory audit by a licensed firm. `konstruct prove` writes a signed proof of a metric that `konstruct audit` checks without the warehouse. `konstruct diligence` builds a pack of KPIs that a lender, acquirer or board checks the same way.

**Finds collateral pledged twice.** `konstruct pledge` tells two lenders to one borrower how many of their pledged vehicles, invoices or equipment are the same, and each its own amount advanced against them, while neither shows the other its collateral schedule. Both lenders run it on their own schedule, and both sign the receipt.

**Works with Claude.** `konstruct ask` answers questions and refuses any number Konstruct did not compute. `konstruct agent` makes changes that must build and pass the gate before you see them. `konstruct crew` runs a team of agents whose claims an Auditor checks.

**Attests the agents' runs.** `konstruct attest` gathers a period's runs of `ask`, `crew` and `agent` into one signed ledger: the numbers each stated, how many Konstruct traced to a query it computed, how many the answer guard refused, and the claims the Auditor passed and struck. Anyone checks it with `konstruct attest verify`, and draws a sample of runs whose numbers and the cells they read are opened against the signed ledger.

**Scales.** 2,000 models and 52,000 column edges build in 37 seconds on a four-core cloud machine and update in 7. Queries answer in milliseconds. See [Performance](performance.md).

## Further reading

- [The paper](https://kodexlabsio.github.io/konstruct/paper/konstruct.pdf): the design, verification by perturbation and its soundness, and the evaluation, rebuilt from the code.
- [The manifesto](https://github.com/kodexlabsio/konstruct/blob/main/MANIFESTO.md): what Konstruct believes about truth in data, and the commitments it makes to its users.

```{toctree}
:hidden:
:caption: Get started

getting-started
```

```{toctree}
:hidden:
:caption: Guide

guide/connect
guide/explore
guide/meaning
guide/changes
guide/trust
guide/ai
```

```{toctree}
:hidden:
:caption: Reference

reference/index
```

```{toctree}
:hidden:
:caption: Project

development
contributing
security
changelog
```

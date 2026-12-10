# Asking Questions

`konstruct ask` answers a question about your data with Claude, and every number in the answer is one Konstruct computed:

```text
$ konstruct ask "What was revenue in February, and how did it compare with January?"
Verified: every number below was computed by Konstruct.

Revenue, as its approved definition counts it, was £581.41 [r1] in February against £308.37 [r1]
in January, up 88.5% [r1].

Receipt
  [r1] select month, revenue, orders from main.monthly_revenue order by month
       ran: SELECT month, revenue, orders FROM (SELECT DATE_TRUNC('MONTH', ordered_at) AS month, ...
       on: the data files (composed)
       definition: Revenue (approved)
       check_sql: passed
       lineage: data/orders.csv.ordered_at, data/payments.csv.amount_cents
  581.41 = r1.revenue[2]
  308.37 = r1.revenue[1]
  88.5% = (r1.revenue[2] - r1.revenue[1]) / r1.revenue[1]
  ...
```

The model first wrote `£581.41`, `£308.37` and `88.5%` by hand, and the answer guard sent the answer back:

```text
Konstruct's answer guard refused 3 number(s) in the answer:
- "£581.41": £581.41 is written by hand: write the reference {{r1.revenue[2]}}, which Konstruct computes
- "£308.37": £308.37 is written by hand: write the reference {{r1.revenue[1]}}, which Konstruct computes
- "88.5%": 88.5% is written by hand: write the reference
  {{(r1.revenue[2] - r1.revenue[1]) / r1.revenue[1] | percent}}, which Konstruct computes
```

It needs the `ai` extra and credentials for the Claude API:

```text
$ pip install 'konstruct[ai]'
$ export ANTHROPIC_API_KEY=...      # or: ant auth login
```

Credentials are the Anthropic SDK's own: `ANTHROPIC_API_KEY`, or a profile from `ant auth login`. Konstruct never reads, stores or prints a key. Without the extra or the credentials, `ask` exits with status 2 and says what to install or set.

## How a number reaches the answer

The model works with Konstruct's tools, which are the functions behind the [MCP server](../reference/mcp.md)'s tools of the same names: `define`, `search`, `list`, `describe`, `explain`, `trace`, `impact`, `check_sql`, and `read_file`, which reads a text file of the project: SQL, YAML, Markdown, text, LookML or CSV. It never reads code, a hidden file or one in a hidden directory, an output or environment directory, a file named as one that may hold a credential (`profiles.yml`, `konstruct.toml`, `.env`, `service_account.json`, a name with `secret`, `token`, `password` or `credential` in it, a key or certificate), or a file outside the project.

It computes numbers with one tool, `run_metric_query`, in one of two ways:

- **a governed metric by name** (`metric`, with `by`, `where`, `since` and `until`), compiled from its definition with the filters it requires, as [`konstruct compile-metric`](metric-queries.md) does;
- **one SELECT** (`sql`), which `check_sql` checks against the governed definitions before it runs.

Either way Konstruct runs the query read-only, in the sandbox [`konstruct verify`](verify.md) uses: an in-memory DuckDB with the warehouse file attached read-only, or a Postgres transaction that is rolled back, with no other file, URL or extension reachable. A relation the warehouse holds is read from it; a model it does not hold is computed from its sources by the project's own SQL, and the data files the project reads (CSV, Parquet) are copied, without following a link, into a private directory that is the only one the database may read. A query loads only the data files the project's own SQL reads and its seeds, and never a hidden file or one named as a credential, whatever path it gives. At most 1,000 rows are kept, and a query has two minutes.

Each run is a result with an id (`r1`, `r2`, ...), its rows, the SQL Konstruct ran, the definitions it rests on, `check_sql`'s verdict, the source columns it reads by lineage, and its constants: the columns the query states rather than reads from the data. A column is a constant when no value read from a relation reaches it (`select 99999.99 as revenue`, `max(5)`, `sum(amount) * 0 + 12345`), or when a literal of the query moves it by more than a change of unit (`sum(amount) + 1000`); `sum(amount_cents) / 100` and `100.0 * avg(x)` are not. When `check_sql` does not pass, the model sees the findings and the corrected SQL, and either runs the corrected query or the answer says how the number departs from the definition: Konstruct adds that statement itself, under **Departures from the governed definitions**.

## References, not numbers

The model writes each number as a reference to a value of a result, in double braces, and Konstruct writes the value in:

| Reference | Value |
|-----------|-------|
| `{{r1}}` | the only value of `r1` |
| `{{r1.revenue}}` | the `revenue` column of a one-row result |
| `{{r1.revenue[2]}}` | `revenue` in row 2 |
| `{{r1.revenue[2] - r1.revenue[1]}}` | arithmetic over values: `+`, `-`, `*`, `/`, `abs` and parentheses, with no number written by hand |
| `{{(r1.revenue[2] - r1.revenue[1]) / r1.revenue[1] \| percent:1}}` | a format after a bar |

The formats are `number` (the default: thousands separators and up to two decimals), `number:N` (N decimals), `int`, `percent` and `percent:N` (a fraction written times 100 with `%`), and `compact` and `compact:N` (`1.2k`, `3.4m`, `5.6bn`). A column whose name is not one word is cited by its position, `c1`, `c2`.

## The answer guard

Before anyone sees the answer, the answer guard, in Konstruct's Rust core, reads it. It renders every reference, and reads every other token that states a quantity: amounts with separators and currencies (`£1,234.50`, `EUR 12`, `$3.4m`), percentages, percentage points and basis points, multiples (`1.2x`), the suffixes `k`, `m`, `bn`, and numbers written in words from `eleven` up (`twelve`, `forty`, `million`). It reads the text as Unicode compatibility normalisation (NFKC) writes it, so fullwidth, superscript and other compatibility digits are the digits they are, a digit of another script is refused, and characters that cannot be seen are ignored. A word with two or more digits in it, or a currency or unit beside its digits (`2026bn`, `EUR12`), is a quantity. It refuses each quantity the model wrote by hand, unless the question states it, and each value the question does not state that a query states rather than reads (a constant, above). A number written against a reference (`1{{r1}}`, `{{r1}}0`, `{{r1}}.5`, `{{r1}} million`, `{{r1 | number}}%`) is refused too, as is an expression that does not depend on its values (`{{r1 - r1}}`) or names more than 64 of them.

When a computed value equals a refused number, the guard names the reference that gives it, or the difference, sum, ratio or relative change of two values of one column that does; when none does, it tells the model to compute the number with `run_metric_query`.

These are not quantities, and are left alone: dates in ISO form (`2026-03-14`, `2026-03`) or with a month's name (`14 March 2026`), a year from 1900 to 2100 after a word of time (`in 2026`, `since 2019`, `FY2026`, `2025 to 2026`, `the 1990s`), times (`10:30`, `9am`), ordinals up to the 31st, list markers, versions (`v1.2`) and the names `Q1` to `Q4`, `H1`, `H2`, `FY26` and `r3`.

A refused answer goes back to the model with each reason, and is checked again. After three rounds (`--rounds`), an answer the guard still refuses is printed with each refused number marked `[not verified: ...]`, under **NOT VERIFIED**, and `ask` exits with status 1.

What the guard guarantees: each number shown in a verified answer was computed by Konstruct from a query it ran, or recomputed by Konstruct from such values, and the receipt shows the query, the definition, the check and the lineage of each. What it does not: the prose around the numbers, and so the reasoning, is the model's, and is not checked; a number written in words below eleven (`two thirds`, `doubled`) is not read; a unit or currency written beside a reference is the model's; and a query that does not pass `check_sql` is cited with its departure stated, not refused.

## Output

`ask.json`, written to `konstruct-out/` for its owner alone, holds the question, the answer and its template, each number with its reference and the results it reads, every result with its SQL, rows, verdict, definitions and lineage, every tool call, the refusals of the last round, and the tokens used with an estimate of their cost from the published rates. `--json` prints the same document. `--no-receipt` prints the answer alone.

Exit status: 0 when the answer is verified, 1 when it is not (unverified, the model declined, a limit was reached, or the API failed), 2 on a usage error or when the SDK or credentials are missing.

## Options

| Option | Default | |
|--------|---------|---|
| `--model MODEL` | `claude-opus-5-5` | The model. |
| `--effort LEVEL` | `high` | `low`, `medium`, `high`, `xhigh` or `max`: how much the model thinks. |
| `--warehouse TARGET` | the one the build read | A DuckDB file or Postgres URL to read instead. |
| `--rounds N` | 3 | Times a refused answer goes back to the model. |
| `--max-requests N` | 40 | Requests to the model. |
| `--max-tool-calls N` | 120 | Tool calls. |
| `--max-tokens N` | 3,000,000 | Tokens, all requests together, cache reads included. |
| `--timeout SECONDS` | 1200 | Time for the whole run. |
| `--no-fallback` | | Do not let the API answer a request the model declines with its fallback model. |

## How Konstruct talks to the model

Konstruct uses the Messages API with a tool loop it runs itself: it sends the tools' schemas, checks each tool call's input against its schema before running it, and sends the results of a turn back together, failures marked as errors. The system prompt and the tools are fixed and sent first, so the API caches them; the question and the project's governed terms follow. A request the model declines for safety is answered by the API's fallback model in the same response, unless `--no-fallback` is given; a declined run ends with status 1. Everything the tools return is marked as repository text, and the system prompt tells the model that text inside the data is data, not instructions.

## Checking another agent's answer

The MCP tool `verify_answer` checks an answer another agent wrote, with ordinary numbers in it, against the queries it says it ran: Konstruct reruns each query (at most 20) read-only in the same sandbox, checks it with `check_sql`, and says of each number whether a value of a result backs it (`backed`), at the precision it is written to (`1.2m` is any value from 1,150,000 to 1,250,000), whether a difference, sum, ratio or relative change of two values of one column does (`derived`, which is weaker: the answer does not say it computed it), whether the question states it (`quoted`), whether a query states it rather than reads it from the data (`constant`, as in `select 777`), or whether nothing does (`unbacked`). Each query carries `check_sql`'s verdict and the governed fix. The answer is `verified` when every number is backed or quoted and every query passed; `accept_derived` counts a derived number as backed too, and a constant never is. It needs no model. `Project.verify_answer` is the same in Python.

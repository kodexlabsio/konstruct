# `konstruct ask`: questions answered by Claude

`konstruct ask` answers a question about your data with Claude. Every number in the answer is one
Konstruct computed from a query it ran, and the answer ends with a receipt that shows the query,
the definition and the lineage behind each number.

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

The model first wrote `£581.41`, `£308.37` and `88.5%` by hand. The answer guard sent the answer
back:

```text
Konstruct's answer guard refused 3 number(s) in the answer:
- "£581.41": £581.41 is written by hand: write the reference {{r1.revenue[2]}}, which Konstruct computes
- "£308.37": £308.37 is written by hand: write the reference {{r1.revenue[1]}}, which Konstruct computes
- "88.5%": 88.5% is written by hand: write the reference
  {{(r1.revenue[2] - r1.revenue[1]) / r1.revenue[1] | percent}}, which Konstruct computes
```

## Set up

`konstruct ask`, [`konstruct agent`](agent.md) and [`konstruct crew`](crew.md) need the `ai` extra
and credentials for the Claude API:

```text
$ pip install 'konstruct[ai]'
$ export ANTHROPIC_API_KEY=...      # or: ant auth login
```

- Credentials are the Anthropic SDK's own: `ANTHROPIC_API_KEY`, or a profile from
  `ant auth login`.
- Konstruct never reads, stores or prints a key.
- Without the extra or the credentials, the command exits with status 2 and says what to install
  or set.

## How it works

1. The model reads the project with Konstruct's tools.
2. It computes each number it needs with `run_metric_query`. Konstruct runs the query read-only
   and keeps the result under an id: `r1`, `r2` and so on.
3. It writes the answer with a reference such as `{{r1.revenue[2]}}` in place of each number.
4. The [answer guard](#the-answer-guard) renders the references and refuses any number written by
   hand. A refused answer goes back to the model.
5. Konstruct prints the verified answer with its receipt, and writes `ask.json`.

### The tools the model reads with

The tools are the functions behind the [MCP server](../reference/mcp.md)'s tools of the same names:
`define`, `search`, `list`, `describe`, `explain`, `trace`, `impact` and `check_sql`.

`read_file` reads a text file of the project: SQL, YAML, Markdown, text, LookML or CSV. It never
reads:

- code;
- a hidden file, or one in a hidden directory;
- an output or environment directory;
- a file named as one that may hold a credential: `profiles.yml`, `konstruct.toml`, `.env`,
  `service_account.json`, a name with `secret`, `token`, `password` or `credential` in it, or a key
  or certificate;
- a file outside the project.

### How a number is computed

`run_metric_query` computes numbers in one of two ways:

- **A governed metric by name** (`metric`, with `by`, `where`, `since` and `until`). It is compiled
  from its definition with the filters it requires, as
  [`konstruct compile-metric`](metric-queries.md) does.
- **One SELECT** (`sql`). [`check_sql`](check-sql.md) checks it against the governed definitions
  before it runs.

Either way, Konstruct runs the query read-only, in the sandbox [`konstruct verify`](verify.md)
uses:

- an in-memory DuckDB with the warehouse file attached read-only, or a Postgres transaction that is
  rolled back;
- no other file, URL or extension is reachable;
- a relation the warehouse holds is read from it. A model it does not hold is computed from its
  sources by the project's own SQL;
- the data files the project reads (CSV, Parquet) are copied, without following a link, into a
  private directory. It is the only directory the database may read;
- a query loads only the data files the project's own SQL reads and its seeds. It never loads a
  hidden file or one named as a credential, whatever path it gives;
- at most 1,000 rows are kept, and a query has two minutes.

### What a result holds

Each run is a result with:

- an id (`r1`, `r2`, ...);
- its rows;
- the SQL Konstruct ran;
- the definitions it rests on;
- `check_sql`'s verdict;
- the source columns it reads by lineage;
- its constants: the columns the query states, which are not read from the data.

A column is a constant when no value read from a relation reaches it (`select 99999.99 as revenue`,
`max(5)`, `sum(amount) * 0 + 12345`). It is also a constant when a literal of the query moves it by
more than a change of unit (`sum(amount) + 1000`). `sum(amount_cents) / 100` and `100.0 * avg(x)`
are not constants.

### When a query departs from a definition

When `check_sql` does not pass, the model sees the findings and the corrected SQL. It then does one
of two things:

- runs the corrected query; or
- keeps its query. The answer then says how the number departs from the definition. Konstruct adds
  that statement itself, under **Departures from the governed definitions**.

## Write numbers as references

The model writes each number as a reference to a value of a result, in double braces, and
Konstruct writes the value in.

| Reference | Value |
|-----------|-------|
| `{{r1}}` | The only value of `r1` |
| `{{r1.revenue}}` | The `revenue` column of a one-row result |
| `{{r1.revenue[2]}}` | `revenue` in row 2 |
| `{{r1.revenue[2] - r1.revenue[1]}}` | Arithmetic over values: `+`, `-`, `*`, `/`, `abs` and parentheses, with no number written by hand |
| `{{(r1.revenue[2] - r1.revenue[1]) / r1.revenue[1] \| percent:1}}` | A format after a bar |

A column whose name is not one word is cited by its position: `c1`, `c2`.

| Format | Writes |
|--------|--------|
| `number` | The default: thousands separators and up to two decimals |
| `number:N` | N decimals |
| `int` | A whole number |
| `percent`, `percent:N` | A fraction written times 100, with `%` |
| `compact`, `compact:N` | `1.2k`, `3.4m`, `5.6bn` |

## The answer guard

Before anyone sees the answer, the answer guard in Konstruct's Rust core reads it. It renders every
reference, and refuses:

- each quantity the model wrote by hand, unless the question states it;
- each value that a query states and does not read from the data (a
  [constant](#what-a-result-holds)), unless the question states it;
- a number written against a reference: `1{{r1}}`, `{{r1}}0`, `{{r1}}.5`, `{{r1}} million`,
  `{{r1 | number}}%`;
- an expression that does not depend on its values (`{{r1 - r1}}`), or that names more than 64 of
  them.

When a computed value equals a refused number, the guard names the reference that gives it. It can
also name the difference, sum, ratio or relative change of two values of one column that gives it.
When none does, it tells the model to compute the number with `run_metric_query`.

A refused answer goes back to the model with each reason, and is checked again. After three rounds
(`--rounds`), an answer the guard still refuses is printed under **NOT VERIFIED**, with each
refused number marked `[not verified: ...]`, and `ask` exits with status 1.

### What counts as a quantity

- Amounts with separators and currencies: `£1,234.50`, `EUR 12`, `$3.4m`.
- Percentages, percentage points and basis points.
- Multiples: `1.2x`.
- The suffixes `k`, `m` and `bn`.
- Numbers written in words from `eleven` up: `twelve`, `forty`, `million`.
- A word with two or more digits in it, or a currency or unit beside its digits: `2026bn`,
  `EUR12`.

The guard reads the text as Unicode compatibility normalisation (NFKC) writes it:

- fullwidth, superscript and other compatibility digits are read as the digits they are;
- a digit of another script is refused;
- characters that cannot be seen are ignored.

### What is left alone

- Dates in ISO form (`2026-03-14`, `2026-03`) or with a month's name (`14 March 2026`).
- A year from 1900 to 2100 after a word of time: `in 2026`, `since 2019`, `FY2026`,
  `2025 to 2026`, `the 1990s`.
- Times: `10:30`, `9am`.
- Ordinals up to the 31st, and list markers.
- Versions: `v1.2`.
- The names `Q1` to `Q4`, `H1`, `H2`, `FY26` and `r3`.

### What the guard guarantees

It guarantees:

- each number shown in a verified answer was computed by Konstruct from a query it ran, or
  recomputed by Konstruct from such values;
- the receipt shows the query, the definition, the check and the lineage of each.

It does not check:

- the prose around the numbers, and so the reasoning, which is the model's;
- a number written in words below eleven (`two thirds`, `doubled`);
- a unit or currency written beside a reference, which is the model's;
- a query that does not pass `check_sql`. It is cited with its departure stated, and is not
  refused.

## Output

- The answer and its receipt are printed. `--no-receipt` prints the answer alone.
- `ask.json` is written to `konstruct-out/`, readable by its owner alone. `--json` prints the same
  document.
- A run record of the answer is added to `konstruct-out/runs/`, for [`konstruct attest`](attest.md).

`ask.json` holds:

- the question, the answer and its template;
- each number, with its reference and the results it reads;
- every result, with its SQL, rows, verdict, definitions and lineage;
- every tool call, and the refusals of the last round;
- the tokens used, with an estimate of their cost from the published rates.

| Exit status | When |
|-------------|------|
| 0 | The answer is verified |
| 1 | It is not: unverified, the model declined, a limit was reached, or the API failed |
| 2 | A usage error, or the SDK or credentials are missing |

## Options

| Option | Default | Effect |
|--------|---------|--------|
| `--model MODEL` | `claude-opus-5-5` | The model |
| `--effort LEVEL` | `high` | How much the model thinks: `low`, `medium`, `high`, `xhigh` or `max` |
| `--warehouse TARGET` | The one the build read | A DuckDB file or Postgres URL to read instead |
| `--rounds N` | 3 | Times a refused answer goes back to the model |
| `--max-requests N` | 40 | Requests to the model |
| `--max-tool-calls N` | 120 | Tool calls |
| `--max-tokens N` | 3,000,000 | Tokens, all requests together, cache reads included |
| `--timeout SECONDS` | 1200 | Time for the whole run |
| `--no-fallback` | | Do not let the API answer a request the model declines with its fallback model |
| `--no-receipt` | | Print the answer without its receipt |
| `--json` | | Print `ask.json` |

## Checking another agent's answer

The MCP tool `verify_answer` checks an answer that another agent wrote, with ordinary numbers in
it, against the queries it says it ran. It needs no model. `Project.verify_answer` is the same in
Python.

Konstruct reruns each query (at most 20) read-only in the same sandbox, and checks it with
`check_sql`. Each query carries `check_sql`'s verdict and the governed fix. Each number gets one of
these verdicts:

| Verdict | Meaning |
|---------|---------|
| `backed` | A value of a result backs it, at the precision it is written to. `1.2m` is any value from 1,150,000 to 1,250,000 |
| `derived` | A difference, sum, ratio or relative change of two values of one column gives it. This is weaker: the answer does not say it computed it |
| `quoted` | The question states it |
| `constant` | A query states it and does not read it from the data, as in `select 777` |
| `unbacked` | Nothing backs it |

The answer is `verified` when every number is backed or quoted and every query passed.
`accept_derived` counts a derived number as backed too. A constant never counts as backed.

## How Konstruct talks to the model

- Konstruct uses the Messages API with a tool loop it runs itself. It sends the tools' schemas,
  checks each tool call's input against its schema before running it, and sends the results of a
  turn back together, with failures marked as errors.
- The system prompt and the tools are fixed and sent first, so the API caches them. The question
  and the project's governed terms follow.
- A request the model declines for safety is answered by the API's fallback model in the same
  response, unless `--no-fallback` is given. A declined run ends with status 1.
- Everything the tools return is marked as repository text. The system prompt tells the model that
  text inside the data is data, and not instructions.

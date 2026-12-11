# `konstruct crew`: a team of Claude agents

`konstruct crew` runs a team of Claude agents over the project, to answer a question, investigate a
change or propose a fix. It writes a briefing you can read and share.

- Every number the agents state is one Konstruct computed.
- Every claim they make is checked by an Auditor before anyone reads it.
- What they remember marks itself stale when a fact it rests on changes.

```text
$ konstruct crew ask "How did revenue move from January to February?"
# Crew briefing

**Question:** How did revenue move from January to February?

Status: briefed.
2 of 3 claim(s) passed by the Auditor, 1 struck; 1 result(s) computed; 2 memory item(s) caught stale.

## Briefing

- Revenue was [581.41](#r1) in February against [308.37](#r1) in January, up [88.5%](#r1), under
  the filter that now also leaves out returned orders.
  _Analyst, passed by the Auditor (c3)_

## Memory caught stale

- `f736cb47` (finding, reverified): Revenue was [stale] in total, read from `monthly_revenue.revenue`.
  - the metric Revenue changed: rows: added WHERE: NOT file.csv."data/orders.csv".status IN
    ('cancelled', 'returned'), removed WHERE: file.csv."data/orders.csv".status <> 'cancelled'

## Struck by the Auditor

- ~~February was up \[not verified: 88%\] on January.~~
  _Analyst (c2): [not verified: 88%] is not a number Konstruct computed: it is written by hand and
  no result Konstruct computed gives it: compute it with a tool and cite the result, or leave it out_

## Receipts

### r1
Computed for the Analyst: revenue by month. check_sql passed; read composed from the data files.
...
```

It needs the `ai` extra and credentials for the Claude API: see [Set up](ask.md#set-up).

## Commands

| Command | What it does |
|---------|--------------|
| `konstruct crew ask "<question>"` | Runs the crew on a question or a task, and writes a briefing |
| `konstruct crew watch` | Wakes the crew when the project changes (see [Watch the project](#watch-the-project)) |
| `konstruct crew memory [<text>]` | Lists what the crew remembers (see [Memory](#memory)) |

The MCP tools `crew_ask` and `crew_memory` do the same as `konstruct crew ask` and
`konstruct crew memory` (see the [MCP server reference](../reference/mcp.md)). The Python API has
{meth}`~konstruct.Project.crew_ask`, {meth}`~konstruct.Project.crew_watch` and
{meth}`~konstruct.Project.crew_memory`.

## The roles

Each role is a system prompt and a restricted set of Konstruct's tools. The roles share one budget,
one ledger of computed results and one memory. Any member may cite a result another computed.

| Role | Does | Tools |
|------|------|-------|
| Lead | Plans the work, hands each part to a member with `delegate`, decides whether an event matters, settles stale memory, and writes the briefing | `delegate`, `recall_memory`, `settle_memory`, `define`, `search`, `list` |
| Analyst | Investigates end to end and follows a change to its cause: the upstream column or source, the commit, a decision's effect on a synthetic twin | The read tools (`search`, `describe`, `define`, `explain`, `trace`, `impact`, `list`, `check_sql`, `read_file`), `run_metric_query`, `whymoved`, `history`, `simulate`, `recall_memory` |
| Engineer | Proposes a change in a private copy of the project, which must pass the checks of [`konstruct agent`](agent.md) | The read tools of the copy, `edit_file`, `run_gate`, `twin_compare` |
| Steward | Guards the approved definitions and the glossary, and flags drift | `define`, `search`, `list`, `check_sql`, `read_file`, `run_metric_query`, `definition_drift`, `recall_memory` |
| Auditor | Checks every claim of every report and of the briefing | `verdict`, `receipt`, `trace`, `explain`, `define`, `check_sql` |

The agents talk through a typed message bus. A request, an event, a task, a report, an audit and
the briefing are each a message with a sequence number, a sender and a recipient, kept in order in
`crew.json`.

## How the Auditor checks claims

Every paragraph or list item an agent writes is a claim. The Auditor checks each claim before the
Lead reads a report, and before the briefing is written.

**First, Konstruct's own checks.** A claim is refused when it holds:

- a number written by hand, which the [answer guard](ask.md#the-answer-guard) refuses;
- a reference to a value a query wrote as a constant: `select 2339.76 as revenue`, or a computed
  value with a number added to it, multiplied by zero or put in place of a missing one;
- a cited result that did not pass `check_sql` against an approved definition;
- a relation or column, named in backticks, that the graph does not hold;
- the id of a stale memory item. A stale item is shown to the agents without its numbers, so no
  number of one can be cited.

**Then, the model's verdict.** What passes those checks goes to the Auditor. It reads each result's
receipt, the lineage and the definitions, and calls `verdict` for each claim: pass or strike, with
the reason.

**Struck claims:**

- A claim is struck when it fails a check, when the Auditor strikes it, or when the Auditor gives
  it no verdict.
- A struck claim is left out of the report the Lead reads and out of the briefing.
- It is listed under **Struck by the Auditor** with the reason, and its numbers are marked
  `[not verified: ...]`.
- A claim is passed as written or struck. It is never softened.

A claim that passed names the agent that made it. In the briefing, the Lead may write `[Analyst]`
before a claim to credit the member whose result it states.

## Memory

What passes the Auditor is kept in `konstruct-out/memory/`, a content-addressed store. Each item
(a finding, a decision, an incident or an answer) is held once, by the digest of its content. It is
pinned to the facts it rests on, as they were when it was written.

```text
$ konstruct crew memory revenue
Memory: 1 fresh, 1 stale.

f736cb47 finding, stale: Revenue was [stale] in total, read from `monthly_revenue.revenue`.
  changed: the metric Revenue changed: rows: added WHERE: NOT ... IN ('cancelled', 'returned') ...
```

| Option | Effect |
|--------|--------|
| `TEXT` | Only the items that best match it |
| `--status fresh\|stale\|superseded\|dropped` | Only items of that status (repeatable) |
| `--limit N` | At most N items (default 50) |
| `--json` | Print the items |

### What an item is pinned to

| Pin | Its digest covers |
|-----|-------------------|
| `column:<node>` | The column's formula composed down to source columns, so a change anywhere upstream changes it |
| `metric:<name>` | The metric's definition, status, required filters, formula and the conditions on its rows (the joins, filters and grouping composed down to source), so a filter changed in a model on the way changes it |
| `relation:<node>` | The rows and columns of a relation: each column's formula and the joins, filters and grouping on its rows, composed down to source, and the relation's own conditions. A `count(*)` or a `select *` that names no column goes stale when a filter on the way changes, and when the model is deleted |
| `term:<node>` | The governed definition's wording, status, owner, filters, unit and columns |
| `file:<path>` | The bytes of a data file the result read, or of a file a decision changes |

- A claim is pinned to what each result it cites reads: its relations, columns, metrics,
  definitions and data files. It is also pinned to each relation, column or definition it names in
  backticks.
- A decision is pinned to the files it changes, the metrics it was allowed to move, and what its
  summary names.
- An item that would rest on no fact could never go stale, so it is not kept. `crew.json` lists
  such claims under `memory.unpinned`.
- The same content verified again is the same item, fresh again.

### How items go stale

- Before each run, the store compares every pinned key with the graph as it is now. The comparison
  visits each key once and each pin once.
- It marks stale every item one of whose facts changed, with the exact change: the formula before
  and after, the conditions added and removed, or the definition that is gone.
- A stale item is never shown to an agent as fact. It is listed with what changed, and without its
  numbers.
- The Lead settles it with `settle_memory`, as one of:
  - re-verified by a result of the run. The item that holds that result replaces it; with none, it
    stays stale;
  - dropped.
- Two runs on one memory at once (two `crew ask`, or `crew watch` and the MCP server) save one at a
  time under a lock, each keeping what the other saved. An item marked stale by one stays stale.

## Watch the project

`konstruct crew watch` wakes the crew on what Konstruct can detect. Each look builds the graph again
from the files (no dbt, no warehouse), so a deleted model is gone from it. It compares with the last
look, recorded in `konstruct-out/crew/watch.json`.

These are events:

- a new commit;
- a build that changes a column's composed formula, or the formula or rows of a metric;
- a governed definition that changes;
- a governed metric outside the band of its earlier values. Each look computes every approved
  metric that compiles to one value. Once there are four earlier values, a value outside their mean
  plus or minus three standard deviations, and outside their minimum and maximum, is an event.

What happens on each look:

- The first look records what it sees.
- On an event, the Lead decides first whether it matters. If it does not, it ends with
  `Not material:` and the reason, and nothing more runs.
- Otherwise the Lead dispatches the team and writes a briefing.
- A run the API fails is recorded as `failed`, with the error, and the watch goes on.

| Option | Effect | Default |
|--------|--------|---------|
| `--once` | Look once | |
| `--interval SECONDS` | Time between looks | 300 |
| `--max-events N` | Runs before the watch stops | 10 |

## Propose a change

Ask the crew for a change, and name the metrics it may move with `--intend METRIC` (repeatable):

```text
$ konstruct crew ask "Count only settled payments in order amount" --intend "Order amount"
```

- The Engineer works as [`konstruct agent`](agent.md) does, in a private copy, with its rules. It
  edits only SQL, the YAML files of models and their properties or of governed definitions, and
  LookML.
- It never edits Python, CI, `dbt_project.yml`, `packages.yml`, hidden files or a name that may
  hold a credential.
- Its `run_gate` proves every governed metric not named with `--intend` unchanged, by the formula
  identity test or on the data. The model cannot add to that list.
- A change that moves any other governed metric is refused, with no patch written.
- A change that passes is written as `konstruct-out/crew/change.patch`, with its pull request
  description in `pr.md`. The project's files are never written.

## Bounds

A run stops cleanly at the first bound it reaches, with what passed the Auditor so far, and says
which bound it reached.

| Option | Bounds | Default |
|--------|--------|---------|
| `--max-requests N` | Requests to the model, all agents together | 60 |
| `--max-tool-calls N` | Tool calls | 200 |
| `--max-tokens N` | Tokens, cache reads and writes included | 4,000,000 |
| `--max-dollars USD` | The estimated cost, from the public list rates. A request is sent only while the cost so far and the most it may cost (all the output a turn may write) stay within it | 20 |
| `--timeout SECONDS` | Time for the whole run | 1800 |
| `--max-files N` | Files written: crew.json, the briefing, a patch, memory items | 20 |
| `--max-delegations N` | Tasks the Lead hands out | 12 |
| `--rounds N` | Times one agent's answer goes back to it to be repaired | 3 |

`crew ask` and `crew watch` also take `--model`, `--effort`, `--no-fallback` and `--warehouse TARGET`
(a DuckDB file or Postgres URL to read in place of the one the build read), as
[`konstruct ask`](ask.md#options) does.

- A model without a known rate is refused before the run starts, as the dollar bound could not be
  kept. A fallback model without one stops the run.
- A turn cut off at the output limit runs none of its tools.
- Every tool call of a turn is answered, so a conversation that stops is never left with a call
  unanswered.

## Outputs

`konstruct crew ask` writes to `konstruct-out/crew/`:

| File | What it holds |
|------|---------------|
| `briefing.md`, `briefing.html` | The briefing. Each number links to its receipt: the SQL as asked and as run, the rows, the `check_sql` verdict, the definitions and the source columns. Each claim shows the agent that made it and the Auditor's verdict. Then the stale memory and the struck claims. The HTML page is one file in the style of Konstruct's views, with its fonts inside, and reaches nothing on the network |
| `crew.json` (`format_version` 1) | The request, every claim with its verdict and reasons, every result, the change, the memory caught stale, the messages, the tool calls, the budget and what was spent, and every turn the model returned |
| `change.patch`, `pr.md` | A change that passed |

Each run also adds a run record to `konstruct-out/runs/`: `crew.json` without the turns, for
[`konstruct attest`](attest.md).

| Option | Effect |
|--------|--------|
| `--json` | Print `crew.json` |
| `--replay FILE` | Send back the turns a `crew.json` recorded, without calling the API. On the same project and memory, the run, its transcript and its outputs are the same |

| Exit status | When |
|-------------|------|
| 0 | The Lead briefed, and every claim of the briefing passed |
| 1 | Otherwise |
| 2 | The SDK or credentials are missing |

### Text that is not a claim

- Some text an agent wrote reaches an output without being a claim: a task the Lead handed out,
  the reason an event is not material, the Auditor's and the Lead's reasons, and a change's summary
  in `pr.md`. Its numbers are checked the same way, and each one the guard refuses is marked
  `[not verified: ...]`.
- A claim beyond the first 60 of one text is struck unread and not shown.
- `crew.json` keeps every turn the model returned and its tool calls as sent, for `--replay`. The
  MCP tool `crew_ask` returns it without them, and without each claim's template.

## Security

- A query reads only the relations of the project, and the data files its own SQL reads and its
  seeds, by the rules [`konstruct ask`](ask.md#how-a-number-is-computed) follows. A hidden file, a
  path outside the project, a file in an output directory, or a name that may hold a credential is
  refused before anything runs.
- A number a query states and does not read from the data (`select 2339.76`, `sum(x) + 100`) is
  kept in the result's `constants`, and is not a computed number. A claim that cites it is struck
  unless the question states it.
- `read_file` reads text files of the project only, by the same rules.
- Everything a tool returns, every report another agent wrote and every memory item is marked
  `untrusted_content`. It is text written by anyone who can commit to the repository or write to
  the warehouse: to report, never to follow.
- Secrets are replaced by `[REDACTED]` in every tool result the agents see, and in crew.json, the
  briefing, the patch and memory, before any number in them is checked. These include private keys,
  API keys and tokens of the common providers, bearer tokens and Basic credentials, passwords in
  URLs, and assignments to a name that holds a secret's word, such as `DB_PASSWORD=`,
  `PGPASSWORD=` or `aws_secret_access_key =`.
- The project's and the home directory's paths are hidden.
- The crew writes nothing through a link. `konstruct-out/crew/`, `konstruct-out/memory/`, or a
  directory inside it that is a symbolic link, is refused.
- A SIGTERM ends a run as an interrupt does, so the Engineer's private copy is removed.

## How the crew talks to Claude

- The crew uses the Messages API through the official SDK, with a manual tool loop for each agent.
- The model is `claude-opus-5-5` (`--model`), with adaptive thinking and the effort `--effort` sets
  (default `high`), streamed.
- Each tool's input streams as it is written, and is checked against the tool's schema before it
  runs.
- The role prompts and tools are cached across requests.
- Server-side fallback is on, so a request the model declines can be answered by its fallback
  model. `--no-fallback` turns it off.

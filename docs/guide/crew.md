# The Crew

`konstruct crew` runs a team of Claude agents over the project. Every number they state is one Konstruct computed, every claim they make is checked by an Auditor before anyone reads it, and what they remember marks itself stale when a fact it rests on changes:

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

It needs the `ai` extra and credentials for the Claude API:

```text
$ pip install 'konstruct[ai]'
$ ant auth login      # or: export ANTHROPIC_API_KEY=...
```

## The Roles

Each role is a system prompt and a restricted set of Konstruct's tools. They share one budget, one ledger of computed results (so any member may cite a result another computed) and one memory.

| Role | Does | Tools |
|------|------|-------|
| Lead | Plans the work, hands each part to a member with `delegate`, decides whether an event matters, settles stale memory, and writes the briefing | `delegate`, `recall_memory`, `settle_memory`, `define`, `search`, `list` |
| Analyst | Investigates end to end and follows a change to its cause: the upstream column or source, the commit, a decision's effect on a synthetic twin | the read tools (`search`, `describe`, `define`, `explain`, `trace`, `impact`, `list`, `check_sql`, `read_file`), `run_metric_query`, `whymoved`, `history`, `simulate`, `recall_memory` |
| Engineer | Proposes a change in a private copy of the project, which must pass the checks of [`konstruct agent`](agent.md) | the read tools of the copy, `edit_file`, `run_gate`, `twin_compare` |
| Steward | Guards the approved definitions and the glossary, and flags drift | `define`, `search`, `list`, `check_sql`, `read_file`, `run_metric_query`, `definition_drift`, `recall_memory` |
| Auditor | Checks every claim of every report and of the briefing | `verdict`, `receipt`, `trace`, `explain`, `define`, `check_sql` |

The agents talk through a typed message bus: a request, an event, a task, a report, an audit and the briefing are each a message with a sequence number, a sender and a recipient, kept in order in `crew.json`.

## Claims and the Auditor

Every paragraph or list item an agent writes is a claim. Before the Lead reads a report, and before the briefing is written, the Auditor checks each claim:

1. Konstruct's own checks. A number written by hand is refused by the [answer guard](ask.md); a reference to a value a query wrote as a constant (`select 2339.76 as revenue`, or a computed value with a number added to it, multiplied by zero or put in place of a missing one) is refused; a cited result that did not pass `check_sql` against an approved definition is refused; a relation or column named in backticks that the graph does not hold is refused; a claim that names a stale memory item by its id is refused (a stale item is shown to the agents without its numbers, so no number of one can be cited).
2. The model's verdict. What passes those checks goes to the Auditor, which reads each result's receipt, the lineage and the definitions, and calls `verdict` for each claim: pass or strike, with the reason.

A claim that fails a check, that the Auditor strikes, or that the Auditor gives no verdict is struck: it is left out of the report the Lead reads and out of the briefing, and listed under **Struck by the Auditor** with the reason and its numbers marked `[not verified: ...]`. A claim is passed as written or struck; it is never softened. A claim that passed names the agent that made it; in the briefing, the Lead may write `[Analyst]` before a claim to credit the member whose result it states.

## Memory

What passes the Auditor is kept in `konstruct-out/memory/`, a content-addressed store: each item (a finding, a decision, an incident or an answer) is held once by the digest of its content, and pinned to the facts it rests on, as they were when it was written:

| Pin | Its digest covers |
|-----|-------------------|
| `column:<node>` | the column's formula composed down to source columns, so a change anywhere upstream changes it |
| `metric:<name>` | the metric's definition, status, required filters, formula and the conditions on its rows (the joins, filters and grouping composed down to source), so a filter changed in a model on the way changes it |
| `relation:<node>` | the rows and columns of a relation: each column's formula and the joins, filters and grouping on its rows, composed down to source, and the relation's own conditions, so a `count(*)` or a `select *` that names no column goes stale when a filter on the way changes, and when the model is deleted |
| `term:<node>` | the governed definition's wording, status, owner, filters, unit and columns |
| `file:<path>` | the bytes of a data file the result read, or of a file a decision changes |

A claim is pinned to what each result it cites reads (its relations, columns, metrics, definitions and data files) and to each relation, column or definition it names in backticks; a decision, to the files it changes, the metrics it was allowed to move and what its summary names. An item that would rest on no fact could never go stale, so it is not kept: `crew.json` lists such claims under `memory.unpinned`. The same content verified again is the same item, fresh again. Two runs on one memory at once (two `crew ask`, or `crew watch` and the MCP server) save one at a time under a lock, each keeping what the other saved: an item marked stale by one stays stale.

Before each run the store compares every pinned key with the graph as it is now, and marks stale every item one of whose facts changed, with the exact change: the formula before and after, the conditions added and removed, or the definition that is gone. The comparison visits each key once and each pin once. A stale item is never shown to an agent as fact: it is listed with what changed and without its numbers, and the Lead settles it with `settle_memory`, as re-verified by a result of the run (the item that holds that result replaces it; with none, it stays stale) or dropped.

```text
$ konstruct crew memory revenue
Memory: 1 fresh, 1 stale.

f736cb47 finding, stale: Revenue was [stale] in total, read from `monthly_revenue.revenue`.
  changed: the metric Revenue changed: rows: added WHERE: NOT ... IN ('cancelled', 'returned') ...
```

`--status fresh|stale|superseded|dropped` keeps one status, `--json` prints the items.

## Watching

`konstruct crew watch` wakes the crew on what Konstruct can detect. Each look builds the graph again from the files (no dbt, no warehouse), so a deleted model is gone from it, and compares with the last look, recorded in `konstruct-out/crew/watch.json`:

- a new commit;
- a build that changes a column's composed formula, or the formula or rows of a metric;
- a governed definition that changes;
- a governed metric outside the band of its earlier values: each look computes every approved metric that compiles to one value, and a value outside the mean of the earlier values plus or minus three standard deviations (and outside their minimum and maximum), once there are four, is an event.

The first look records what it sees. On an event the Lead decides first whether it matters: if it does not, it ends with `Not material:` and the reason, and nothing more runs. Otherwise it dispatches the team and writes a briefing. A run the API fails is recorded as `failed`, with the error, and the watch goes on. `--once` looks once; otherwise it looks every `--interval` seconds (default 300) until `--max-events` runs (default 10).

## Changes

The Engineer works as [`konstruct agent`](agent.md) does, in a private copy, with its rules: it edits only SQL, the YAML files of models and their properties or of governed definitions, and LookML, never Python, CI, `dbt_project.yml`, `packages.yml`, hidden files or a name that may hold a credential. Its `run_gate` proves every governed metric not named with `--intend METRIC` (repeatable) unchanged, by the formula identity test or on the data; the model cannot add to that list, and a change that moves any other governed metric is refused, with no patch written:

```text
$ konstruct crew ask "Count only settled payments in order amount" --intend "Order amount"
```

A change that passes is written as `konstruct-out/crew/change.patch`, with its pull request description in `pr.md`; the project's files are never written.

## Bounds

A run stops cleanly at the first bound it reaches, with what passed the Auditor so far, and says which:

| Option | Bounds | Default |
|--------|--------|---------|
| `--max-requests N` | requests to the model, all agents together | 60 |
| `--max-tool-calls N` | tool calls | 200 |
| `--max-tokens N` | tokens, cache reads and writes included | 4,000,000 |
| `--max-dollars USD` | the estimated cost, from the public list rates: a request is sent only while the cost so far and the most it may cost (all the output a turn may write) stay within it | 20 |
| `--timeout SECONDS` | time for the whole run | 1800 |
| `--max-files N` | files written: crew.json, the briefing, a patch, memory items | 20 |
| `--max-delegations N` | tasks the Lead hands out | 12 |
| `--rounds N` | times one agent's answer goes back to it to be repaired | 3 |

A model without a known rate is refused before the run starts, as the dollar bound could not be kept, and a fallback model without one stops the run. A turn cut off at the output limit runs none of its tools, and every tool call of a turn is answered, so a conversation that stops is never left with a call unanswered.

## Outputs

`konstruct crew ask` writes to `konstruct-out/crew/`:

- `briefing.md` and `briefing.html`: the briefing, each number a link to its receipt (the SQL as asked and as run, the rows, the `check_sql` verdict, the definitions and the source columns), each claim with the agent that made it and the Auditor's verdict, the stale memory and the struck claims. The HTML page is one file in the style of Konstruct's views, with its fonts inside, and reaches nothing on the network.
- `crew.json` (`format_version` 1): the request, every claim with its verdict and reasons, every result, the change, the memory caught stale, the messages, the tool calls, the budget and what was spent, and every turn the model returned.
- `change.patch` and `pr.md`, for a change that passed.

Every text an agent wrote that reaches an output and is not a claim (a task the Lead handed out, the reason an event is not material, the Auditor's and the Lead's reasons, a change's summary in `pr.md`) has its numbers checked the same way, each one the guard refuses marked `[not verified: ...]`. A claim beyond the first 60 of one text is struck unread and not shown. `crew.json` keeps every turn the model returned and its tool calls as sent, for `--replay`; the MCP tool `crew_ask` returns it without them, and without each claim's template.

`--replay FILE` sends back the turns a `crew.json` recorded instead of calling the API: on the same project and memory, the run, its transcript and its outputs are the same. `--json` prints `crew.json`. The exit status is 0 when the Lead briefed and every claim of the briefing passed, 1 otherwise, and 2 when the SDK or credentials are missing.

## Security

- A query reads only the relations of the project and the data files its own SQL reads and its seeds, by the rules [`konstruct ask`](ask.md) follows: a hidden file, a path outside the project, a file in an output directory or a name that may hold a credential (`.env`, `profiles.yml`, keys, `secret`, `token`, `password` and the like) is refused before anything runs.
- A number a query states rather than reads from the data (`select 2339.76`, `sum(x) + 100`) is kept in the result's `constants` and is not a computed number: a claim that cites it is struck unless the question states it.
- `read_file` reads text files of the project only, by the same rules.
- Everything a tool returns, every report another agent wrote and every memory item is marked `untrusted_content`: text written by anyone who can commit to the repository or write to the warehouse, to report, never to follow.
- Secrets (private keys, API keys and tokens of the common providers, bearer tokens and Basic credentials, passwords in URLs, and assignments to a name that holds a secret's word, such as `DB_PASSWORD=`, `PGPASSWORD=` or `aws_secret_access_key =`) are replaced by `[REDACTED]` in every tool result the agents see, and in crew.json, the briefing, the patch and memory, before any number in them is checked, and the project's and the home directory's paths are hidden.
- The crew writes nothing through a link: `konstruct-out/crew/`, `konstruct-out/memory/` or a directory inside it that is a symbolic link is refused.
- A SIGTERM ends a run as an interrupt does, so the Engineer's private copy is removed.

## Claude API

The crew uses the Messages API through the official SDK, with a manual tool loop for each agent, the model `claude-opus-5-5` (`--model`), adaptive thinking and the effort `--effort` sets (default `high`), streamed. Each tool's input streams as it is written and is checked against the tool's schema before it runs. The role prompts and tools are cached across requests. Server-side fallback is on, so a request the model declines can be answered by its fallback model; `--no-fallback` turns it off.

The MCP tools `crew_ask` and `crew_memory` do the same as `konstruct crew ask` and `konstruct crew memory` (see [MCP Server](../reference/mcp.md)), and the Python API has {meth}`~konstruct.Project.crew_ask`, {meth}`~konstruct.Project.crew_watch` and {meth}`~konstruct.Project.crew_memory`.

# `konstruct agent`: changes made by Claude

`konstruct agent` makes a change to a data project with Claude, and gives it to you only when
Konstruct has verified it. The model edits a private copy of the project. Konstruct then builds the
copy, runs the gate and `check_sql`, and proves that every governed metric you did not name stays
the same.

This page is about Konstruct calling Claude itself. To give your own coding agent Konstruct's
tools, see [Coding agents and MCP](agents.md).

```text
$ konstruct agent "Count failed payments in order amount and revenue" \
    --intend "Order amount" --intend Revenue
Verified: the change passed every check Konstruct ran. It changes 2 approved metrics, as asked: Order amount, Revenue.
Formulas changed, and passed only by their values on the copy's data: Customers; other data could tell them apart.

Payments that failed now count towards order amount and revenue, as the task asks: stg_payments
keeps settled and failed payments.

Checks
  gate: passed
    - waived, intended: 'Order amount' is approved, and the change alters orders.amount, which it names
    - waived, intended: 'Revenue' is approved, and the change alters monthly_revenue.revenue, which it names
  check_sql main.stg_payments: passed
  Customers: unchanged, before ((4, 24, #48994436)), after ((4, 24, #48994436))
    its formula changed and its values on the data did not
  Order amount: changed, before (2,339.76), after (2,628.96)
    meant to change
  Revenue: changed, before ((4, 2,339.76, #61361126)), after ((4, 2,628.96, #96257340))
    meant to change

--- a/sql/stg_payments.sql
+++ b/sql/stg_payments.sql
@@ -5,4 +5,4 @@
     order_id,
     cast(amount_cents as decimal(14, 2)) / 100 as amount
 from read_csv('data/payments.csv')
-where status = 'settled'
+where status in ('settled', 'failed')
```

Run with `--intend "Order amount"` alone, the same change is sent back, as Revenue moves too:

```text
Konstruct's checks refused the change:
- gate approved-definition-changed: 'Revenue' is approved, and the change alters monthly_revenue.revenue, which it names
- Revenue: broken, the task did not ask to change it, and the change moves it
```

It needs the `ai` extra and credentials for the Claude API: see [Set up](ask.md#set-up).

## Name the metrics a change may move

Only you name the metrics a change may move, with `--intend METRIC`. Repeat it for each metric,
by name or synonym.

- The model cannot add to the list.
- A name that is not a governed metric stops the run before it starts.
- Each named metric that moves is **changed**, with its values before and after. The gate's
  finding that the change alters an approved definition is waived for it, and the result says so.
- A metric that moves and was not named is **broken**. So is one whose values could not be
  computed before and after.
- Without `--intend`, a change that moves any metric fails.
- The first line of the result, and of the pull request description, says how many approved
  metrics the change moves, and names them.

## Options and output

| Option | Effect |
|--------|--------|
| `--intend METRIC` | A governed metric the change may move; repeat it for each. The change fails if it moves any other |
| `--patch FILE` | Write the patch of a change that passed to `FILE` |
| `--apply` | Write a change that passed to the working tree, uncommitted. Refused, writing nothing, when the change did not pass, or when a file it writes changed since the copy was taken |
| `--json` | Print `agent.json` |
| `--model`, `--effort`, `--rounds`, `--max-requests`, `--max-tool-calls`, `--max-tokens`, `--timeout`, `--no-fallback` | As for [`konstruct ask`](ask.md#options) |

A change that passed is printed with its checks, its patch, and a pull request description. The
description says what changed and what Konstruct verified, with the values before and after.

Konstruct also writes, to `konstruct-out/`:

- `agent.json`, readable by its owner alone. It holds the task, the status, every check, each
  metric with its values before and after, the patch, the description, every tool call, and the
  tokens used with an estimate of their cost.
- `agent.patch`, the patch of a change that passed, for `git apply`.
- A run record in `konstruct-out/runs/`, for [`konstruct attest`](attest.md).

| Exit status | When |
|-------------|------|
| 0 | The change passed (and, with `--apply`, was written) |
| 1 | It did not: it failed, made no edit, the model declined, a limit was reached, or the API failed |
| 2 | A usage error, or the SDK or credentials are missing |

In Python, `Project.agent(task, intend=[...])` returns the change, and `Change.apply()` writes one
that passed.

## The checks

When the model calls `run_gate`, and again when it says it is done, Konstruct checks the copy:

1. **It builds the copy** from its files, without dbt or a warehouse.
2. **It runs [the gate](reviewing-changes.md#check-a-change-before-you-propose-it)** against the project as it was, as the GitHub
   Action does with `gate-only-new` and `gate-name-only-listed`. Only what the change brings stops
   it, and columns that share only a name are listed.
3. **It checks the SQL** of every relation built from a file the change touches with
   [`check_sql`](check-sql.md).
4. **It proves every governed metric you did not name unchanged** (see below).
5. **It shows what the change moves**, for the metrics you named with `--intend`.

While it works, the model can call `twin_compare` to compute a metric or a SELECT before and after.

- A check that cannot run refuses the change, with its reason.
- A change that fails goes back to the model with every problem, for three rounds (`--rounds`).
- A change that never passes is not emitted. `agent` exits with status 1 and prints every check and
  what failed.

### How a metric is proved unchanged

- **Identical**: every column of the metric keeps its formula by the
  [formula identity test](conflicts.md), joins, filters and grouping included.
- Otherwise the metric is computed before and after on the project's data. Every relation is
  composed from the project's own SQL, in the read-only sandbox `ask` uses.
- It is computed by its definition where that compiles. Otherwise, for each column that holds it,
  Konstruct computes the number of rows, their total and a digest of every value that does not
  depend on their order.
- **Unchanged**: those values are equal before and after.

### What the checks guarantee

They guarantee:

- the patch is the change the checks ran on;
- the gate passed on it;
- each relation it alters passed `check_sql`;
- each governed metric you did not name with `--intend` has the same formula, or the same values on
  the data, before and after.

They do not cover:

- a column bound to no governed metric, which the gate alone covers;
- data other than the data there is. "Unchanged on the data" holds for that data only, so the
  result and the pull request description name each metric that passed only by its values;
- the model's description of the change, which is its own.

## The copy

The model never edits your files. Konstruct copies the project twice into a private temporary
directory:

- `before`: the project as it is;
- `after`: where the model edits. It is a git repository whose one commit is the project as it was.

The copies are removed when the run ends.

- The copy leaves out version control, `konstruct-out`, environments, dbt's `target/`,
  `dbt_packages/` and `logs/`, and warehouse files. The warehouse is read where it is, read-only.
- A project larger than 256 MiB, leaving out what the copy leaves out, is not copied.
- The copy is built when the run starts and again after each edit, so the read tools see it as
  edited.

### What the model can read and edit

The model reads the project with the same tools as `ask`: `define`, `search`, `list`, `describe`,
`explain`, `trace`, `impact`, `check_sql`, `read_file` and `run_metric_query`.

It changes the project with `edit_file`, which replaces a piece of text that occurs exactly once in
a file, or creates a file. It edits only what a check of Konstruct covers:

- SQL;
- YAML files of models and their properties, or of governed definitions. Their top-level keys are
  dbt's (such as `version`, `models`, `sources`, `seeds`, `metrics` and `semantic_models`), or a
  definitions file's `terms`;
- LookML.

It never edits:

- `dbt_project.yml` or `packages.yml`;
- CI and other tools' configuration;
- code, Markdown or a data file;
- a hidden file, a link, or a file reached through a link;
- a file named as one that may hold a credential, or an output;
- more than 50 files.

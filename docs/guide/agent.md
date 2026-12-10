# Changes by Claude

`konstruct agent` makes a change to a data project with Claude, and keeps it only when Konstruct has verified it:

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

It needs the `ai` extra and credentials for the Claude API, as [`konstruct ask`](ask.md) does.

## The copy

The model never edits your files. Konstruct copies the project twice into a private temporary directory, leaving out version control, `konstruct-out`, environments, dbt's `target/`, `dbt_packages/` and `logs/`, and warehouse files (the warehouse is read where it is, read-only): `before`, the project as it is, and `after`, where the model edits, a git repository whose one commit is the project as it was. The copies are removed when the run ends.

The model reads the project with the same tools as `ask` (`define`, `search`, `list`, `describe`, `explain`, `trace`, `impact`, `check_sql`, `read_file`, `run_metric_query`), and changes it with `edit_file`, which replaces a piece of text that occurs exactly once in a file, or creates a file. It edits only what a check of Konstruct covers: SQL, YAML files of models and their properties or of governed definitions (whose top-level keys are dbt's, such as `version`, `models`, `sources`, `seeds`, `metrics` and `semantic_models`, or a definitions file's `terms`), and LookML. It never edits `dbt_project.yml`, `packages.yml`, CI and other tools' configuration, code, Markdown, a data file, a hidden file, a link, a file reached through a link, a file named as one that may hold a credential or an output, and never more than 50 files. The copy is built when the run starts and again after each edit, so the read tools see it as edited. A project larger than 256 MiB, leaving out what the copy leaves out, is not copied.

## The checks

When the model calls `run_gate`, and again when it says it is done, Konstruct checks the copy:

1. **It builds the copy** from its files, without dbt or a warehouse, and runs [the gate](github-action.md#the-gate) against the project as it was, as the GitHub Action does with `gate-only-new` and `gate-name-only-listed`: only what the change brings stops it, and columns that share only a name are listed.
2. **It checks the SQL** of every relation built from a file the change touches with `check_sql`.
3. **It proves every governed metric unchanged** that you did not name with `--intend`. A metric whose columns all keep their formula, by the [formula identity test](conflicts.md), joins, filters and grouping included, is **identical**. A metric whose formula changed is computed before and after on the project's data, every relation composed from the project's own SQL in the read-only sandbox `ask` uses: by its definition where it compiles, or else, for each column that holds it, the number of rows, their total and a digest of every value that does not depend on their order. It is **unchanged** when those are equal.
4. **It shows what the change moves.** Only you name the metrics the change may move, with `--intend METRIC` (repeatable, by name or synonym); the model cannot add to them, and a name that is not a governed metric stops the run before it starts. Each of those that moves is **changed**, with its values before and after, and the gate's finding that the change alters an approved definition is waived for it, and said to be. A metric that moves and was not named is **broken**, and so is one whose values could not be computed before and after, so without `--intend` a change that moves any metric fails. The first line of the result and of the pull request description says how many approved metrics the change moves, and names them.

`twin_compare` lets the model compute a metric or a SELECT before and after while it works.

A check that cannot run refuses the change, with its reason. A change that fails goes back to the model with every problem, for three rounds (`--rounds`). A change that passes is emitted; one that never passes is not, and `agent` exits with status 1 and prints every check and what failed.

What the checks guarantee: the patch is the change the checks ran on; the gate passed on it; each relation it alters passed `check_sql`; and each governed metric you did not name with `--intend` has the same formula or the same values on the data before and after. What they do not: a column bound to no governed metric is covered by the gate alone; "unchanged on the data" holds for the data there is, not every possible data, so the result and the pull request description name each metric that passed only by its values; and the model's description of the change is its own.

## Output

A change that passed is printed with its checks and patch, and a pull request description that says what changed and what Konstruct verified, with the values before and after. `agent.json`, written to `konstruct-out/` for its owner alone, holds the task, the status, every check, each metric with its values before and after, the patch, the description, every tool call and the tokens used with an estimate of their cost; `agent.patch` holds the patch of a change that passed, for `git apply`. `--json` prints `agent.json`.

| Option | |
|--------|---|
| `--intend METRIC` | A governed metric the change may move; repeat it for each. The change fails if it moves any other. |
| `--patch FILE` | Write the patch of a change that passed to `FILE`. |
| `--apply` | Write a change that passed to the working tree, uncommitted. Refused, writing nothing, when the change did not pass, or a file it writes changed since the copy was taken. |
| `--model`, `--effort`, `--rounds`, `--max-requests`, `--max-tool-calls`, `--max-tokens`, `--timeout`, `--no-fallback` | As for [`konstruct ask`](ask.md#options). |

Exit status: 0 when the change passed (and, with `--apply`, was written), 1 when it did not (failed, no edit, the model declined, a limit was reached, or the API failed), 2 on a usage error or when the SDK or credentials are missing.

In Python, `Project.agent(task, intend=[...])` returns the change, and `Change.apply()` writes one that passed.

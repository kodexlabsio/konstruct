# The GitHub Action

The Konstruct GitHub Action reviews every pull request for what it does to the meaning of the
business's numbers, then column by column. It posts the review as one comment, updated in place on
each push, writes it to the job summary, annotates each breaking change, and fails the check when a
change removes a column that something downstream still reads.

## Add it to a repository

Save this as `.github/workflows/konstruct.yml`:

```yaml
name: konstruct
on: pull_request
permissions:
  contents: read
  pull-requests: write
jobs:
  lineage:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
      - uses: kodexlabsio/konstruct@v0
```

With the defaults, the Action needs no credentials, never runs dbt or the pull request's macros, and
reads no warehouse. It builds the graph from the committed files, runs
[`konstruct diff` and `konstruct review`](reviewing-changes.md), and comments on the pull request.

- `@v0` moves to each new 0.x release. Pin a release, such as `@v0.7.0`, for a fixed version.
- [`docs/examples/pull-request.yml`](../examples/pull-request.yml) shows the same steps written out,
  for adding your own steps around them. Like the Action, it never runs dbt or the pull request's
  macros.

## Inputs

| Input | Default | Purpose |
|-------|---------|---------|
| `working-directory` | `.` | Where the dbt project, SQL or DAGs are |
| `base` | the pull request's base branch | The commit to compare with. Outside a pull request, the merge base with main |
| `comment` | `true` | Post the review on the pull request |
| `fail-on-breaking` | `true` | Fail the check on a breaking change, or on a changed model something reads that could be read at the base (or is new) and cannot be read at the head |
| `gate` | `false` | Run [`konstruct gate`](#the-gate) and fail the check when it fails |
| `gate-only-new` | `false` | With `gate`, fail only on what the pull request brings (`konstruct gate --only-new`) |
| `gate-name-only-listed` | `false` | With `gate`, list a conflicting pair of columns that share only a name, and do not fail on it (`konstruct gate --name-only-listed`) |
| `build-args` | `--no-warehouse --no-dbt` | Arguments for `konstruct build`. See [Reading a warehouse](#reading-a-warehouse) before removing `--no-warehouse` |
| `effect` | `none` | What the comment's data effect runs on: `seeds`, a DuckDB file inside the workspace, or `none` (see [The data effect](#the-data-effect)) |
| `effect-warehouse` | none | A warehouse reached with secrets for the data effect: `snowflake`, `bigquery`, `databricks`, `trino` or a Postgres URL. Used only with `trusted-warehouse` |
| `trusted-warehouse` | `false` | Allow `effect-warehouse`, on `push`, `workflow_dispatch` and `merge_group` runs and on pull requests from the repository's own branches only |
| `extras` | none | Konstruct extras to install, such as `snowflake` or `bigquery,databricks` |
| `python-version` | `3.12` | The Python version Konstruct runs with |
| `token` | `${{ github.token }}` | The token used to post the comment |

A project's seeds seldom hold rows that a change moves, so the comment leaves the data effect out
unless `effect` asks for it.

## Outputs

Later steps in the job can act on these.

| Output | Value |
|--------|-------|
| `breaking` | How many breaking changes there are |
| `unknown` | How many changed models something reads could be read at the base (or are new) and cannot be read at the head. `fail-on-breaking` fails on these too |
| `gate` | `passed` or `failed` when the gate ran, empty otherwise |
| `summary` | A one-line summary of the change |
| `report` | The path to the column-level review, as Markdown |
| `json` | The path to the column-level review, as JSON |
| `meaning` | How many business numbers change meaning |
| `declared` | How many of them the project declares (the first line of the comment is about these) |
| `departs` | How many of them depart from an approved definition |
| `comment` | The path to the pull request comment, as Markdown |
| `comment-json` | The path to the meaning review the comment shows, as JSON |

## What the comment shows

The comment is the output of `konstruct review`. It leads with meaning, for the people who own the
numbers, and collapses the column-level changes under "For engineers".
[Review what a change means](reviewing-changes.md#review-what-a-change-means) explains which numbers
it names, how it ranks them and what counts as a change.

For a pull request that removes the filter leaving returned orders out of the example's approved
customer lifetime value, the comment is:

````markdown
### Konstruct: Customer lifetime value now includes orders whose status is 'return_pending' or 'returned', against its approved definition; its total rises by 5.5%, from 1,585 to 1,672 AUD

**Customer lifetime value** no longer leaves out payments on orders whose status is 'return_pending' or 'returned'.

- **Effect on the repository's sample data (dbt seeds, not production):** the total rises from 1,585 to 1,672 AUD (+5.5%), and 6 of 100 customers get a new value. For example, customer 1 goes from 23 to 33.
- **Sign-off needed:** the approved definition (Priya Shah, Head of Finance, 30 Oct 2026) says "Returned orders, and orders waiting to be returned, are left out." This change alters what it computes since that approval, so Priya Shah needs to approve it again, or the definition must be updated.
- **Shown on:** Customer dashboard (owner: Analytics).
- **The change:** In `models/customers.sql`, the filter `NOT orders.status IN ('return_pending', 'returned')` was removed. The formula `SUM(payments.amount / 100)` is unchanged.

<details><summary>For engineers: column-level changes, dbt build command, notes</summary>

**Column-level changes:** Row logic changed in 1 relation, 1 exposure affected.

| Column | Change | Detail | Downstream |
|--------|--------|--------|------------|
| `customers` rows | condition removed | `LEFT JOIN WHERE: NOT stg_orders.status IN ('returned', 'return_pending')` | 5 columns, 1 relation, 3 tests, 1 exposure, 3 tasks and 2 business terms downstream (exposures: customer_dashboard) |

**dbt:** Build 1 of the 1 model state:modified+ would, and 3 tests.

```
dbt build --select customers not_null_customers_customer_id relationships_orders_customer_id__customer_id__ref_customers_ unique_customers_customer_id
```

<sub>1 file compared between `main` and `working tree` by Konstruct. Expressions are compared with CTEs and aliases inlined, so formatting and renames do not count.</sub>

**Customer lifetime value**, composed down to its sources:
- no longer: on the side a left join may find no match in, rows are joined only where \[status (raw_orders, as read through the first reading of stg_orders, through the first reference to its CTE)\] has a value that is not one of ('return_pending', 'returned')

Notes:

- the columns of models whose files differ from today's are read from their SQL, not dbt's catalog: customers

</details>

<sub>Konstruct compared `main` with `working tree`; the data effect ran on the repository's sample data (dbt seeds, not production), read only.</sub>
````

For a pull request that only adds a column, the comment is one line:

```markdown
**Konstruct:** no business number changes meaning (1 column added: `customers.surname`).
```

To see the same comment locally, run `konstruct review --base origin/main --format markdown`
(without the data effect), or `konstruct verify --effect --base origin/main --seeds --format markdown`
(with it; see [The effect of a pull request](verify.md#the-effect-of-a-pull-request)).

### When the Action comments

- A pull request that changes no number's meaning and breaks nothing gets no comment. If an earlier
  push had a comment, it is replaced by a single line.
- There is one comment per pull request: the first one that the Action's token wrote with its marker.
  Each push updates it. A comment anyone else wrote is never edited.
- If the review itself cannot run, the comment says so and shows the column-level review. The check
  passes or fails on that, as before.

### How long comments are cut

Past 10,000 characters, Konstruct cuts the comment:

- The review comes first, then the gate's findings.
- Each cut falls on a line outside any fenced block. A collapsed section the cut leaves open is
  closed, and one it leaves empty is dropped.
- The last line links to the job summary, which holds the whole review.
- A review that fails shows the column-level review instead or, when that is longer, says it is in
  the job summary.

### How text is shown

- Values the repository or the data holds are shown as text or code, never as Markdown. A mention,
  an email address, a link, a reference such as `#123` or `GH-123`, an emoji code, strikethrough or
  HTML in them does nothing.
- A character that sets the direction of the text around it (a right-to-left override) is left out.
- A formula whose words would nest more than three brackets deep, or name more than three branches of
  a union, is shown as its SQL.
- A piece of SQL or a sentence too long to read whole is left out, never cut short.
- Tables are named without the readings Konstruct tells them apart by, and by the names the models
  give them, where no other table has that name, without the database and schema the warehouse keeps
  them in.

## The data effect

The data effect shows how each changed number's total moves on real rows. `effect` says what it
runs on. It always runs through `konstruct verify`: each side of a change must be a single query that
only reads, and nothing is written to a warehouse.

| `effect` | What it runs on |
|----------|-----------------|
| `seeds` | Two DuckDB files in a private temporary directory, one for the base and one for the head, each built from the project's dbt seeds |
| a DuckDB file inside the workspace | A sample that holds no secrets, committed or made by an earlier step |
| `none` | Nothing. The comment says what would be checked and gives the command |

Any other value is refused. A warehouse reached with secrets goes in `effect-warehouse`.

### On the seeds

- The measured model and every dbt model on its way are built on the seeds from their files as they
  are on that side, by Konstruct's sandboxed rendering. dbt is not run.
- A number is measured at its own model, so the effect includes every change on its way.
- A project with no dbt seeds gets the review without the data effect, and the command to run with a
  warehouse.

A pull request cannot use the seeds to reach anything else on the runner:

- A seed is copied into the temporary directory before DuckDB reads it, and only when it is a regular
  file inside the project, outside `.git`, with no symbolic link on its path.
- DuckDB may read that directory alone. Its access to files, URLs and extensions is otherwise off,
  and its settings are locked.
- Each side runs with a memory limit, two threads, a cap on what it may spill to disk, and a time
  limit. No further model is built once its database file passes 1 GB.
- A model that cannot be built this way is named in the notes, and a number that reads it says why
  its effect could not be worked out.

### On a DuckDB sample or a warehouse

A DuckDB file must be inside the workspace. A link, or a file outside the workspace, is refused.

The models upstream are as the data holds them now, so a number is measured at the nearest model the
change alters, run as it is at the base and at the head. A change to a model further up the number's
way is not in that effect: the comment names it, and the number is not cleared, whatever the data
shows.

### A warehouse with secrets

The pull request writes the SQL the data effect runs, and the comment shows what that SQL returns:
totals and an example row. On a warehouse reached with secrets, a pull request could therefore put
any value those credentials can read into the comment. That is why the default reads only the
repository's own seeds, why a sample must hold no secrets, and why a warehouse with secrets needs two
inputs:

```yaml
      - uses: kodexlabsio/konstruct@v0
        with:
          effect-warehouse: snowflake
          trusted-warehouse: true
          extras: snowflake
```

- The Action refuses `effect-warehouse` without `trusted-warehouse: true`.
- It uses the warehouse only on `push`, `workflow_dispatch` and `merge_group` runs and on pull
  requests from the repository's own branches. It never uses it on a pull request from a fork, a
  `pull_request_target` run or any other event, whatever the inputs say.
- Turn it on only where everyone who can push a branch to the repository may read everything the
  credentials reach.
- Give the warehouse a role that reads only the tables the models read, and keep the credentials in
  an environment protected to those branches.

## Reading a warehouse

With `--no-warehouse` left out of `build-args`, the build reads the warehouses your own profile
names. It skips any that the repository's `konstruct.toml` or `profiles.yml` names, because the pull
request under review could change them (see
[Trusting a project's connections](../reference/configuration.md#trusting-a-projects-connections)).

For pull requests, write the profile from the workflow's secrets outside the checkout and point
`DBT_PROFILES_DIR` at it:

```yaml
      - name: Write the dbt profile
        run: printf '%s' "$PROFILE" > "$RUNNER_TEMP/profiles.yml"
        env:
          PROFILE: ${{ secrets.DBT_PROFILE }}
      - uses: kodexlabsio/konstruct@v0
        with:
          build-args: --no-dbt
          extras: snowflake
        env:
          DBT_PROFILES_DIR: ${{ runner.temp }}
```

On a branch whose content is already reviewed, such as a push to the default branch, add
`--trust-config` to `build-args` (or set `KONSTRUCT_TRUST_CONFIG: "1"` in `env`). The build then uses
the repository's own connections and, without `--no-dbt`, runs its dbt project. Never set either for
pull requests from forks, or for any pull request whose `konstruct.toml` and `profiles.yml` have not
been reviewed.

## The gate

`gate: true` makes the Action run [`konstruct gate`](reviewing-changes.md#check-a-change-before-you-propose-it),
the check a change must pass before it is proposed, and fail when it fails:

```yaml
      - uses: kodexlabsio/konstruct@v0
        with:
          gate: true
          gate-only-new: true
          gate-name-only-listed: true
```

- `gate-only-new: true` fails the check only on what the pull request brings. A conflicting
  definition the base has as well is listed as not counted.
- `gate-name-only-listed: true` lists a pair of columns that share only a name, and does not fail on
  it. Two sums or averages of amounts of one name still fail.
- The gate uses the graph built with `build-args`, so it runs no dbt the build did not.
- The Action adds the findings to the review and annotates each one.

## How the Action installs Konstruct

The Action installs Konstruct from its own checkout, which compiles it. It sets up a Rust toolchain
(`dtolnay/rust-toolchain`) for that, and later steps in the job see it.

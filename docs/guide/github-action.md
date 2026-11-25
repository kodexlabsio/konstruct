# The GitHub Action

Konstruct is also a GitHub Action. It reviews every pull request by what it does to the meaning of the business's numbers, then column by column, posts the review as one comment (updated in place on each push), writes it to the job summary, annotates each breaking change, and fails the check when a change removes a column that something downstream still reads:

```yaml
# .github/workflows/konstruct.yml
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

| Input | Default | Purpose |
|-------|---------|---------|
| `working-directory` | `.` | Where the dbt project, SQL or DAGs are |
| `base` | the pull request's base branch | Commit to compare with |
| `comment` | `true` | Post the review on the pull request |
| `fail-on-breaking` | `true` | Fail the check on a breaking change |
| `gate` | `false` | Run [`konstruct gate`](#the-gate) and fail the check when it fails |
| `build-args` | `--no-warehouse --no-dbt` | Arguments for `konstruct build`. The default needs no credentials and never runs the pull request's dbt macros. Without `--no-warehouse`, see [Reading a Warehouse](#reading-a-warehouse) |
| `effect` | `seeds` | What the comment's data effect runs on: `seeds`, a DuckDB file holding a sample without secrets, or `none` (see [The Data Effect](#the-data-effect)) |
| `effect-warehouse` | none | A warehouse reached with secrets for the data effect, in place of `effect`: `snowflake`, `bigquery`, `databricks`, `trino` or a Postgres URL. Used only with `trusted-warehouse` |
| `trusted-warehouse` | `false` | Allow `effect-warehouse`, never for a pull request from a fork or a `pull_request_target` run |
| `extras` | none | Konstruct extras, such as `snowflake` |

The outputs `breaking`, `gate`, `summary`, `report` (the column-level review, markdown) and `json`, and `meaning` (how many business numbers change meaning), `departs` (how many of them depart from an approved definition), `comment` (the comment, markdown) and `comment-json` (the meaning review as JSON) let later steps act on the result. The Action installs Konstruct from its own checkout, which compiles it: it sets up a toolchain (`dtolnay/rust-toolchain`) for that, and later steps in the job see it. Pin a release (`@v0.7.0`) for a fixed version; `@v0` moves to each new 0.x release. [`docs/examples/pull-request.yml`](../examples/pull-request.yml) shows the same steps written out, for adding a `dbt parse` or other setup first.

## What the Comment Shows

The comment leads with meaning. For each metric or business term whose meaning the change alters (its formula composed down to the sources, the rows it is computed over, its required filters, its definition, grain, columns, unit or currency, as [`konstruct timeline`](timeline.md) compares them, but between the base and the head as one change), it shows:

- the change in plain English, and as SQL;
- the written definition from `definitions.yml`, when there is one, and whether the change departs from it: the term was approved before the change and the change gives it a new meaning without a new approval, so its owner needs to approve it again;
- the data effect: the relation the number is measured at, run as it is at the base and as it is in the pull request on the same rows, with the rows each returns, the rows of the same key whose value changes, the keys that appear or disappear, the total of the measured column before and after, and one example row. Without data, the comment says what would run and gives the command;
- the dashboards and other exposures (dbt exposures, Looker views, Power BI tables) downstream of what the change alters that read the number.

A number is measured at its own column when the change alters that column's model, and otherwise at the nearest model upstream of it that the change alters. The changes are ranked by consequence: a departure from an approved definition first, then a change the data shows moving values, then one with readers, then one with a written definition, then by how much the data moved. The first three are shown in full and the rest in one line each, collapsed; a number the data shows not moving is always collapsed. The column-level review of [`konstruct diff`](reviewing-changes.md) follows, collapsed, and the gate's findings after it when `gate` is on.

A pull request that changes no number's meaning and breaks nothing gets no comment, or, after an earlier one, a single line in its place. There is one comment per pull request: each push updates it.

For a pull request that removes the filter leaving returned orders out of the example's approved customer lifetime value, the comment is:

````markdown
### Konstruct: 2 business numbers change meaning, 1 departing from an approved definition.

**Customer lifetime value** (approved, owner Priya Shah (Head of Finance)): the rows it is computed over changed.

- No longer: on the side a left join may find no match in, rows are joined only where [status] has a value that is not one of ('return_pending', 'returned').
- SQL: `SUM(raw_payments.amount / 100)`, no longer `LEFT JOIN WHERE: NOT raw_orders.status IN ('return_pending', 'returned')`
- Definition: "Total value of every payment a customer has made, across all orders and payment methods, in Australian dollars." Exceptions: Returned orders, and orders waiting to be returned, are left out. Approved on 2026-10-30. **The change departs from it**: Priya Shah (Head of Finance) needs to approve it again.
- Data: On the project's seeds: 100 rows in both; the sum of customer_lifetime_value rises from 1,585 to 1,672 (+5.5%); 6 of 100 rows with the same customer_id change customer_lifetime_value (measured at customers.customer_lifetime_value). Example: customer_id 1: customer_lifetime_value 23 before, 33 after.
- Read by: Customer dashboard (dbt dashboard, owner Analytics).

<details><summary>1 more, ranked lower: number of orders</summary>

- **number of orders** (proposed by Konstruct from the SQL): the rows it is computed over changed. On the project's seeds: 100 rows in both; the sum of number_of_orders is 99 in both; 0 of 100 rows with the same customer_id change number_of_orders (measured at customers.number_of_orders). Read by Customer dashboard.

</details>

<details><summary>Column-level changes: Row logic changed in 1 relation, 1 exposure affected.</summary>

| Column | Change | Detail | Downstream |
|--------|--------|--------|------------|
| `customers` rows | condition removed | `LEFT JOIN WHERE: NOT jaffle_shop.main."stg_orders#1/1".status IN ('returned', 'return_pending')` | 5 columns, 1 relation, 3 tests, 1 exposure, 3 tasks and 2 business terms downstream (exposures: customer_dashboard) |

**dbt:** Build 1 of the 1 model state:modified+ would, and 3 tests.

```
dbt build --select customers not_null_customers_customer_id relationships_orders_customer_id__customer_id__ref_customers_ unique_customers_customer_id
```

<sub>1 file compared between `main` and `working tree` by Konstruct. Expressions are compared with CTEs and aliases inlined, so formatting and renames do not count.</sub>

</details>

<details><summary>Notes</summary>

- the columns of models whose files differ from today's are read from their SQL, not dbt's catalog: customers

</details>

<sub>Meaning compared between `main` and `HEAD` by Konstruct; the data effect ran on the project's seeds, read only.</sub>
````

and for one that only adds a column:

```markdown
**Konstruct:** no business number changes meaning. 1 column added.
```

`konstruct review --base origin/main --format markdown` prints the same comment without the data effect, and `konstruct verify --effect --base origin/main --seeds --format markdown` with it (see [The Effect of a Pull Request](verify.md#the-effect-of-a-pull-request)). A dbt project's models are in the review once `target/manifest.json` is there: commit it, or run `dbt parse` in a step before the Action, which renders the pull request's own macros with dbt ([`docs/examples/pull-request.yml`](../examples/pull-request.yml) shows the step).

## The Data Effect

`effect` says what the data effect runs on, always through `konstruct verify`: each side of a change must be a single query that only reads, the tables it reads are copied into a scratch DuckDB, and nothing is written anywhere else.

| `effect` | What it runs on |
|----------|-----------------|
| `seeds` (the default) | A DuckDB file in a temporary directory, made from the project's dbt seeds, with every dbt model built on them from its files as Konstruct's sandboxed rendering reads them. dbt is not run, and nothing outside the repository is read: a seed reached through a symbolic link, or outside the project, is not loaded |
| a path to a DuckDB file | A sample that holds no secrets, committed or made by an earlier step |
| `none` | Nothing: the comment says what would be checked and gives the command |

A project with no dbt seeds gets the review without the data effect, and the command to run with a warehouse.

The pull request writes the SQL the data effect runs, and the comment shows what that SQL returns: totals and an example row. On a warehouse reached with secrets, a pull request could therefore put any value those credentials can read into the comment. That is why the default reads only the repository's own seeds, why a sample must hold no secrets, and why a warehouse with secrets needs two inputs:

```yaml
      - uses: kodexlabsio/konstruct@v0
        with:
          effect-warehouse: snowflake
          trusted-warehouse: true
          extras: snowflake
```

The Action refuses `effect-warehouse` without `trusted-warehouse: true`, and refuses it on a `pull_request_target` run or for a pull request from a fork, whatever the inputs say. Turn it on only where everyone who can push a branch to the repository may read everything the credentials reach, give the warehouse a role that reads only the tables the models read, and keep the credentials in an environment protected to those branches.

## Reading a Warehouse

With `--no-warehouse` left out of `build-args`, the build reads the warehouses your own profile names, but skips any that the repository's `konstruct.toml` or `profiles.yml` names, because the pull request under review could change them (see [Trusting a Project's Connections](../reference/configuration.md#trusting-a-projects-connections)). For pull requests, write the profile from the workflow's secrets outside the checkout and point `DBT_PROFILES_DIR` at it:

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

On a branch whose content is already reviewed, such as a push to the default branch, `--trust-config` in `build-args` (or `KONSTRUCT_TRUST_CONFIG: "1"` in `env`) uses the repository's own connections and, without `--no-dbt`, runs its dbt project. Never set either for pull requests from forks, or for any pull request whose `konstruct.toml` and `profiles.yml` have not been reviewed.

## The Gate

`konstruct gate` is the check a change must pass before it is proposed. A coding agent runs it before opening a pull request (the Konstruct skills, the plugin's hook and the `gate` MCP tool tell it to), and `gate: true` makes the Action run the same check:

```yaml
      - uses: kodexlabsio/konstruct@v0
        with:
          gate: true
```

It fails when the change:

| Rule | Fails when |
|------|------------|
| `breaking` | It removes a column that a model, task or dashboard still reads, whatever `fail-on-breaking` says |
| `approved-definition-changed` | A term approved in `definitions.yml` gets a new meaning: its wording, columns, filters or grain change, or a column it names, or one upstream of it, is computed differently, removed, or gains or loses a row condition. The fix is for the term's owner to re-approve it |
| `conflicting-definition` | A column it adds or changes, or one that changes because of it (a new filter on its relation, a change upstream), computes a business idea differently from an existing column (another filter, source, join or aggregation), as [`konstruct conflicts`](conflicts.md) finds, unless the two are bound to different terms. The pairs `konstruct conflicts` lists only with `--all`, one measure at another grain or columns that share only a name, count too, and the message says which kind it is; `konstruct gate --measure-conflicts-only` counts the measure conflicts alone |
| `data-law-broken` | A data law that `konstruct verify --laws` found to hold on all the data no longer follows from the SQL of a model the change alters: a join on a key no test covers, a new filter, another factor, a `SUM` become an `AVG`, a removed model. The laws are read from `konstruct-out/laws.json` as committed at the base, so run `konstruct verify --laws` on the main branch and commit that file; the result says where the laws came from, or that none was checked (see [Laws in the Gate](verify.md#laws-in-the-gate)). The finding names the model |
| `platform-definition-differs` | A metric of a semantic view, metric view or Ossie model that conformed to the code, or whose required filters held, when `konstruct conform` last recorded it (`konstruct-out/conform.json`, committed) is now an error, or the graph no longer has what it reads: its layer files are read again and checked against the code at the head. Only errors count, which are differences matched by name or a synonym or against an approved formula (see [Checking Semantic Layers](conform.md)); a change that only removes or alters the metric it was compared with is reported as the pair of the two |
| `consumer-pin-changed` | A column a repository listed in `repositories` pins in its `konstruct.lock` is altered by the change: its formula, row conditions, sources or type, or the approved term bound to it (see [Pinning What You Read](reviewing-changes.md#pinning-what-you-read)). The finding names the consumer and the command it runs to accept the change |
| `sensitive-flow` | A column or an exposure it adds or changes, or one that changes because of it, receives sensitive data, or a relation it changes reads data sensitive at the base through SQL whose columns are not known, and nothing on the base marks the model or exposure to hold it (see [Sensitive Data and Erasure](sensitivity.md)) |
| `unmasked-copy` | A table or materialised view it adds or changes copies a column the warehouse masks, unsanitised, with no masking policy of its own |
| `sensitivity-removed` | It takes a `sensitivity` mark out of `definitions.yml`, turns off an ontology pack whose terms mark columns sensitive, or leaves a column a sensitive term binds at the base unbound |

A conflict between columns the change does not touch does not fail it; a change to either side of an existing conflict does, until the two agree. Two columns bound to different terms in `definitions.yml`, such as net and gross revenue, are two definitions on purpose and do not fail it. In the Action the gate uses the graph built with `build-args`, so it runs no dbt the build did not. Each finding names the file and says how to fix it; the Action adds the findings to the review and annotates each one.

```text
$ konstruct gate
Gate failed: 1 finding to fix before proposing the change.

conflicting-definition: gross.revenue computes 'revenue' differently from ltv.revenue (filter
  WHERE: orders.status <> 'void')
  file  sql/gross.sql
  fix   Compute it the way the existing column does, or name the difference in definitions.yml.
```

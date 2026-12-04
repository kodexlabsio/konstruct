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
| `fail-on-breaking` | `true` | Fail the check on a breaking change, or on a changed model something reads that could be read at the base (or is new) but not at the head |
| `gate` | `false` | Run [`konstruct gate`](#the-gate) and fail the check when it fails |
| `gate-only-new` | `false` | With `gate`, fail only on what the pull request brings: a conflicting definition the base has as well is listed as not counted (`konstruct gate --only-new`) |
| `gate-name-only-listed` | `false` | With `gate`, list a conflicting pair of columns that share only a name rather than fail on it (`konstruct gate --name-only-listed`) |
| `build-args` | `--no-warehouse --no-dbt` | Arguments for `konstruct build`. The default needs no credentials and never runs the pull request's dbt macros. Without `--no-warehouse`, see [Reading a Warehouse](#reading-a-warehouse) |
| `effect` | `none` | What the comment's data effect runs on: `seeds`, a DuckDB file inside the workspace holding a sample without secrets, or `none` (see [The Data Effect](#the-data-effect)). A project's seeds seldom hold rows a change moves, so the comment leaves the data effect out unless this asks for it |
| `effect-warehouse` | none | A warehouse reached with secrets for the data effect, in place of `effect`: `snowflake`, `bigquery`, `databricks`, `trino` or a Postgres URL. Used only with `trusted-warehouse` |
| `trusted-warehouse` | `false` | Allow `effect-warehouse`, on `push`, `workflow_dispatch` and `merge_group` runs and pull requests from the repository's own branches only |
| `extras` | none | Konstruct extras, such as `snowflake` |

The outputs `breaking`, `unknown` (how many changed models something reads could be read at the base, or are new, but not at the head), `gate`, `summary`, `report` (the column-level review, markdown) and `json`, and `meaning` (how many business numbers change meaning), `declared` (how many of them the project declares, which the first line is about), `departs` (how many of them depart from an approved definition), `comment` (the comment, markdown) and `comment-json` (the meaning review as JSON) let later steps act on the result. The Action installs Konstruct from its own checkout, which compiles it: it sets up a toolchain (`dtolnay/rust-toolchain`) for that, and later steps in the job see it. Pin a release (`@v0.7.0`) for a fixed version; `@v0` moves to each new 0.x release. [`docs/examples/pull-request.yml`](../examples/pull-request.yml) shows the same steps written out, for adding your own steps around them; like the Action, it never runs dbt or the pull request's macros.

## What the Comment Shows

The comment leads with meaning, written for the people who own the numbers, and names a number up front only when the project declares it: a term bound in `definitions.yml` or a vocabulary, an approved definition, a metric of dbt's semantic layer, a Looker or Power BI measure, or a number a dashboard reads (a dbt exposure, a Looker view or a Power BI table downstream of it). Its first line names the declared number whose meaning changes most, what the change does to it in a few words, whether that departs from its approved definition, and once the data effect ran, which way its total moves. With no declared number changed, the first line names up to three numbers computed in the SQL whose kind of change is most often a real one, a filter added or removed or a formula changed other than in its casts, each with the change itself, then how many more may change: "average order value: rows now need `orders.status = 'completed'`; 4 more numbers computed in the SQL may change meaning (check each)". A number is named only when what changed can be shown exactly: a constant changed, a filter added or removed shown as its SQL, a filter changed said by the part of it that changed (a condition added to it or taken from it, or the smallest part that reads otherwise), or a column swapped; numbers of one name changed alike in several models are named once, and two of one name are told apart by their models. A change to a number's joins or grouping, a formula changed only in its casts or too long to show by its changed part, or a condition moved to another model is counted there but not named, and past ten numbers the count says how many models they are in. A rewrite that keeps every value is no change: a flag written as `CASE WHEN p THEN TRUE ELSE FALSE END` rewritten as `COALESCE(p, FALSE)`, or a label spelt anew in a CASE branch that no comparison can match. Neither is a table the change renames, which reads as the same table, nor a left join to a relation with one row per key it is joined by (grouped by it, its first row kept, or tested unique, there or on a column it passes on unchanged through models that repeat no row; a test on the other side of the join, or on a model computed from the relation, is not enough; joined by its key as it is or cast to text on both sides, not under a collation in the ON, or on the other side's key in a model upstream, or a cast to a number; a grouping by a key collated before it holds one row per key under that collation), which keeps every row of each number and of the model, whether the change adds it or takes it away. Nor is a condition the change adds inside a query a model left joins grouped by the columns the join reads of it, such as a filter before the grouping, for a number that reads none of that query's columns in its value, its filters, its grouping or a later join, and none unnested into rows, when the join's ON sets the query's keys equal to columns as they are (not under a collation, a cast other than to text on both sides, or a computed value; the ON is read without the columns' types, so a key of text that the warehouse casts to compare it with a number reads as compared as it is), no `UNION`, `EXCEPT` or `INTERSECT` other than `UNION ALL` merges or matches rows after the join, and the base's SQL made the same join: the model keeps each of its rows once, as it did before. When the change alters a model's join or filter conditions and no number listed shows it, the comment is never an all clear: it says which model's row logic changed, what changed where it can be shown exactly, and how many columns, the model's own and those downstream, it reaches. The first line opens with the models Konstruct could not read, when there are any. For each declared number whose meaning the change alters (its formula composed down to the sources, the rows it is computed over, its required filters, its definition, grain, columns, unit or currency, as [`konstruct timeline`](timeline.md) compares them, but between the base and the head as one change), it shows:

- the change in plain words, with tables by the names their readers use (`orders` for `raw_orders` or `stg_orders`): a filter is what it leaves out or keeps, as in "no longer leaves out payments on orders whose status is 'returned'";
- the effect on the data: the rows and keys that change, the total before and after, in the term's currency, and one example row (see [The Data Effect](#the-data-effect)). Without data, the comment gives the command that works it out;
- the sign-off: when an approved definition in `definitions.yml` covers the number and the change gives it a new meaning without a new approval, what the definition says and that its owner needs to approve it again;
- the dashboards and other exposures (dbt exposures, Looker views, Power BI tables) downstream of what the change alters that read the number;
- the change as SQL, and the files of the change on the number's way: the models it is computed from, through their columns or through the filters and joins of their rows.

Every other number is one Konstruct proposes from the SQL (a measure, rollup or flag column a model computes), which may or may not be a number anyone reads. These are listed after the declared ones, the likeliest first: five in all, counting the declared ones shown in full, each with its short name, its model and what the change may do to it, and the rest collapsed, by model. Numbers the change does the same thing to share one line, which counts as one of the five and names five numbers at most; they share it only where the SQL the change alters in them is the same.

Each condition on a number's rows that changes is said on a line of its own or counted:

- a filter whose value changed is one line ("rows now need `d >= '2023-10-01'` (was `d >= '2025-01-01'`)"), with its subqueries shortened alike at both sides where one is too long to show;
- a filter moved to another step of its query says so ("`o.x = 1` now applies after the window functions, not to the rows read before the window functions"), unless its clause cannot tell where it applied, as a `WHERE` over a subquery applies after the subquery's grouping, window functions and `LIMIT`: a filter moved into or out of a subquery with a window function or a `LIMIT`, between a `HAVING` and a `WHERE` that tests an aggregate, or between a `QUALIFY` and a `WHERE` before no window function, is counted;
- a join whose ON holds the same conditions at both sides and whose kind changed is said by the rows it keeps ("rows with no match in `payments` are now kept"), naming the table it may find no match in, and otherwise by its ON ("the join on `payments.order_id = orders.id` is now an inner join (was a left join)"): where another condition at either side but a `GROUP BY` reads that table, as a filter or a join a filter reads in turn may drop those rows, where the model joins that table more than once, or where the change adds or removes another outer join;
- filters too long to show, other join conditions, grouping, `DISTINCT`, other conditions and conditions moved to another model are counted by kind ("a join condition changes").

In the review's JSON each number has `declared`. Without a dbt manifest (`target/manifest.json`), the review reads the project's terms, vocabularies and Looker and Power BI models, but not its dbt exposures or its semantic layer, so only a manifest makes a number declared through those.

The changes are ranked by consequence: a departure from an approved definition first, then the declared numbers before the proposed ones, and among each, a change the data shows moving values, then one with readers, then one with a written definition, then by how much the data moved. The first three declared numbers are shown in full. A number the data shows not moving is listed under "Checked, no change", unless it departs from its definition, and a number Konstruct proposes from the SQL that the data shows not moving is not counted. The other declared numbers are listed in one line each, collapsed, or past five, by model, and the column-level review of [`konstruct diff`](reviewing-changes.md), with the dbt build command and Konstruct's notes, is collapsed under "For engineers": the columns added with nothing downstream are one line for each model, naming five of them at most and counting the rest, and the numbers composed down to the same sources are said once, naming five of them at most and counting the rest. The gate's findings follow when `gate` is on. Values the repository or the data holds are shown as text or code, never as markdown, so a mention, an email address, a link, a reference such as `#123` or `GH-123`, an emoji code, strikethrough or HTML in them does nothing, and a character that sets the direction of the text around it (a right-to-left override) is left out. A formula whose words would nest more than three brackets deep, or name more than three branches of a union, is shown as its SQL; a piece of SQL or a sentence too long to read whole is left out, never cut, and tables are named without the readings Konstruct tells them apart by, and by the names the models give them rather than the database and schema the warehouse keeps them in, where no other table has that name. Past 10,000 characters, the comment is cut by Konstruct, which knows its structure: the review first, then the gate's findings, each at a line outside any fenced block, with a collapsed section the cut leaves open closed and one it leaves empty dropped; its last line links the job summary, which holds the whole review. A review that fails shows the column-level review instead, or, when that is longer, says it is in the job summary.

A pull request that changes no number's meaning and breaks nothing gets no comment, or, after an earlier one, a single line in its place. There is one comment per pull request, the first that the Action's token wrote with its marker: each push updates it, and a comment anyone else wrote is never edited.

The review needs no dbt artefacts and never runs dbt: the models at the base and at the head are both read from that commit's files and rendered by Konstruct's own sandbox, so a model the change does not touch reads alike at both. A model is read for the target `[dbt] target` in `konstruct.toml` names, else `DBT_TARGET`, else the `target` of the project's profile; with none, or one written as a template (`{{ env_var(...) }}`, which Konstruct does not render), as a production target builds it (`target.name` is `prod`).

A dbt project none of whose models can be read is never given an all clear: the comment says its numbers were not checked. Nor is a number Konstruct proposed at the base that it no longer proposes at the head while its column is still there (a measure the change adds over it), which the comment names as not checked. Nor is a model the change alters that Konstruct cannot read, or whose columns it cannot trace: the comment opens with "Konstruct could not read `models/x.sql` at the head (why), so its numbers were not checked", its columns count as unknown rather than removed, so nothing breaks, and `dbt build` selects it. Each number computed from such a model, or from a model built from it, is named as not checked, whether or not it reads differently, unless its formula is composed to source at both sides: then a change of its formula is still said, and its rows are named as not checked. The comment counts these in one line after every number that changes, and lists them collapsed beneath it, one line for the models and sides they are computed past, naming five of the models and five of the numbers and counting the rest; the review's JSON names each in `unchecked`. Nor is a changed SQL file in a model or snapshot path that no model or snapshot is read from, such as a model of a package installed in the repository (in its `packages-install-path`, by default or where it is written as a template `dbt_packages/`, or in `dbt_modules/`), whose deleted files count too (a model of the project the change moves, deletes or disables was read at the base): the comment names it as not read, at the side where dbt builds it, and the changed files of an installed package in one line for the package. A model or snapshot dbt disables (`enabled=false` in its `config()`, its YAML or `dbt_project.yml`, for the target the build reads) is not counted at a side where it is disabled, and one disabled at both sides is not named.

A number whose formula is written another way that computes the same thing (`amount / 100` as `amount * 0.01`, `SUM(a) / 2` as `SUM(a * 0.5)`, by the formula identity test [`konstruct conform`](conform.md) uses), or that new columns also hold, keeps its meaning; so does a cast to a double that no division reads, and a cast to text of no set length that is only counted. A cast to a decimal (which rounds a value with more places: `0.1234` as `NUMERIC(38, 2)` is `0.12`), to `FLOAT` or `REAL` (four bytes in PostgreSQL and DuckDB), to a whole number, or to text that is compared, ordered or taken the largest of, is a change of formula, and so is a self-join whose sides change places (`a.id = b.customer_id` for `a.customer_id = b.id`). The plain words read such a cast as the value ("budget as a number with 2 decimal places is greater than 0"), the formulas are shown without their SQL comments, and a truncation written with its date part last (BigQuery's `DATE_TRUNC(order_date, MONTH)`) is read the right way round when the project's dialect is not known. A change that leaves a number's rows alone is not a change of its rows: a second reading of a relation beside the first, a left join to a relation or CTE with one row per value of the columns it joins by (unique by its tests, grouped by them, or a QUALIFY that keeps the first row of each), whose own filters leave out rows of it and none of the left side, how dbt materialises the model, or a new model that holds the same number. A filter moved across a `QUALIFY`, a `LIMIT` or a window function whose result the number reads (over a window written in place or named in a `WINDOW` clause) is a change of its rows, wherever other windows stand on the number's way, as it changes which rows are ranked, counted or kept; a window added to a query, or one that computes a column the number does not read, keeps the rows its filters keep. The largest and the smallest of a measure (`MAX(total_rooms)`) are numbers as a sum or a count is.

If the review itself cannot run, the comment says so and shows the column-level review, and the check passes or fails on that as before.

For a pull request that removes the filter leaving returned orders out of the example's approved customer lifetime value, the comment is:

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

and for one that only adds a column:

```markdown
**Konstruct:** no business number changes meaning (1 column added: `customers.surname`).
```

`konstruct review --base origin/main --format markdown` prints the same comment without the data effect, and `konstruct verify --effect --base origin/main --seeds --format markdown` with it (see [The Effect of a Pull Request](verify.md#the-effect-of-a-pull-request)).

## A Pull Request on GitHub

`konstruct review` also reviews a public pull request on GitHub, given by its URL or as `OWNER/REPO#N`, without a clone of your own:

```bash
konstruct review https://github.com/OWNER/REPO/pull/N
```

It prints the review as above, in any `--format`, with `--json-file` and `--comment` as for a local change. Konstruct clones the repository into a temporary directory without its files' contents (a blobless partial clone), fetches the pull request's head, checks out only the dbt project's directory, with the files directly in each folder above it and their CI workflows, at the base and at the head, compares them, and removes the clone. Nothing from the repository runs: no dbt, no `dbt deps`, and none of the warehouse connections, paths or plugins its `konstruct.toml` names, as for a project you have not trusted; Git LFS files stay as the pointers the commits hold. The head is built with the macros of the dbt packages its project names, fetched without dbt (see [How Lineage Works](inputs.md#how-lineage-works)), unless `--no-packages` is given.

- **The base** is the merge base of the head with the pull request's base branch, which GitHub's REST API names, with the token in `GITHUB_TOKEN` when it is set. When the API cannot be reached, the base branch is the repository's default branch, and the review says so. A pull request that was merged with a merge commit, into the base branch or into a branch merged into it later, is compared with the base branch as it was when the change entered it. A pull request whose head is on the base branch's own first-parent line, as a fast-forward merge leaves it, gives no sign in git of where it began: it is refused unless the API names a base before its head, and can then be reviewed in a clone with `--base`.
- **The dbt project** is the one whose SQL files the pull request changes most. `--project-dir DIR` picks another, by its directory in the repository, and Konstruct names the other projects whose SQL the pull request changes.
- **Limits.** `--max-size MB` (default 500) bounds the temporary clone on disk and `--timeout SECONDS` (default 600) the time fetching, building and reviewing take together; reaching either stops the review with a message naming the option to raise.
- **The dbt project** is the one whose SQL files (models and macros) and `dbt_project.yml` the pull request changes most. A change to a macro or to the project's vars alone is reviewed like a change to a model: the models are rendered at both sides and compared. `--project-dir DIR` picks another, by its directory in the repository, and Konstruct names the other projects whose SQL the pull request changes.

A private repository, a pull request that does not exist, a repository with no `dbt_project.yml` and a pull request that changes no SQL file (a model or a macro) and no `dbt_project.yml` each end with a message and exit status 1. For a private repository, clone it and run `konstruct review --base` in the clone.

[Reviews of Public Pull Requests](review-gallery.md) shows what it prints on merged pull requests of public dbt projects.

## The Data Effect

`effect` says what the data effect runs on, always through `konstruct verify`: each side of a change must be a single query that only reads, and nothing is written to a warehouse.

| `effect` | What it runs on |
|----------|-----------------|
| `seeds` | Two DuckDB files in a private temporary directory, one for the base and one for the head, each made from the project's dbt seeds with the measured model and every dbt model on its way built on them from its files as they are on that side, by Konstruct's sandboxed rendering. dbt is not run. A number is measured at its own model, so the effect includes every change on its way |
| a DuckDB file inside the workspace | A sample that holds no secrets, committed or made by an earlier step. A link, or a file outside the workspace, is refused |
| `none` | Nothing: the comment says what would be checked and gives the command |

Any other value is refused: a warehouse reached with secrets goes in `effect-warehouse`.

On the seeds, a seed is copied into the temporary directory before DuckDB reads it, and only when it is a regular file inside the project, outside `.git`, with no symbolic link on its path, so a pull request cannot point a seed at another file on the runner. DuckDB may then read that directory alone, with its access to files, URLs and extensions otherwise off and its settings locked, so a model's SQL reaches nothing else; each side runs with a memory limit, two threads, a cap on what it may spill to disk past that memory, and a time limit, and no further model is built once its database file passes 1 GB. A model that cannot be built so is named in the notes, and a number that reads it says why its effect could not be worked out. A project with no dbt seeds gets the review without the data effect, and the command to run with a warehouse.

On a DuckDB sample or a warehouse, the models upstream are as the data holds them now, so a number is measured at the nearest model the change alters, run as it is at the base and at the head. A change to a model further up the number's way is not in that effect: the comment names it, and the number is not cleared, whatever the data shows.

The pull request writes the SQL the data effect runs, and the comment shows what that SQL returns: totals and an example row. On a warehouse reached with secrets, a pull request could therefore put any value those credentials can read into the comment. That is why the default reads only the repository's own seeds, why a sample must hold no secrets, and why a warehouse with secrets needs two inputs:

```yaml
      - uses: kodexlabsio/konstruct@v0
        with:
          effect-warehouse: snowflake
          trusted-warehouse: true
          extras: snowflake
```

The Action refuses `effect-warehouse` without `trusted-warehouse: true`, and uses it only on `push`, `workflow_dispatch` and `merge_group` runs and on pull requests from the repository's own branches: never on a pull request from a fork, a `pull_request_target` run, or any other event, whatever the inputs say. Turn it on only where everyone who can push a branch to the repository may read everything the credentials reach, give the warehouse a role that reads only the tables the models read, and keep the credentials in an environment protected to those branches.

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
          gate-only-new: true
          gate-name-only-listed: true
```

`gate-only-new: true` fails the check only on what the pull request brings, not on a conflicting definition the base has as well. `gate-name-only-listed: true` lists a pair of columns that share only a name rather than fail the check on it; a gate that passes gives how many there are, and the JSON lists them. It leaves out every pair of names alike that read no source column in common, so two models that compute one number from different tables pass unless both are sums or averages of amounts of one name, which still fail the check. Bind the columns to [business terms](definitions.md) for the gate to judge them by meaning rather than by name: one term when they are one number, a term of its own for each when they are not.

It fails when the change:

| Rule | Fails when |
|------|------------|
| `breaking` | It removes a column that a model, task or dashboard still reads, or a model something reads could be read at the base (or is new) but not at the head, so whether it removes one is not known, whatever `fail-on-breaking` says. A model unread at both sides is not a finding |
| `approved-definition-changed` | A term approved in `definitions.yml` gets a new meaning: its wording, columns, filters or grain change, or a column it names, or one upstream of it, is computed differently, removed, or gains or loses a row condition. The fix is for the term's owner to re-approve it |
| `conflicting-definition` | A column it adds or changes, or one that changes because of it (a new filter on its relation, a change upstream), computes a business idea differently from an existing column (another filter, source, join or aggregation), as [`konstruct conflicts`](conflicts.md) finds, unless the two are bound to different terms. The pairs `konstruct conflicts` lists only with `--all`, one measure at another grain or columns that share only a name, count too, and the message says which kind it is, except a pair that is not a measure conflict, groups by different columns, differs only in its joins and counts distinct values, a minimum or a maximum: one such formula over the same source columns and filters, counted by another entity (distinct calls per company and per contact), does not fail the gate, while a sum, an average or a count of every row over the join, which counts again each row the join repeats, does, and so does a join that repeats rows at the same grain; `konstruct gate --measure-conflicts-only` counts the measure conflicts alone. With `--only-new` (the Action's `gate-only-new: true`), a conflict the base has as well (between the same two columns, with the same idea and differences; a model the change renames keeps its columns) is listed as not counted; when the base cannot be built from its files, every conflict counts and the result says so (in the JSON, `base_unread` says why). With `--name-only-listed` (the Action's `gate-name-only-listed: true`), a pair of columns that share only a name is listed under `name_only` in the JSON and does not fail the gate, unless both are sums or averages of amounts of one name. A pair both of whose columns the change alters is one finding |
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

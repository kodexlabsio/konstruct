# Review a change

Konstruct compares a branch with its base and tells you what the change does to the data: which
columns, filters and joins change, what breaks downstream, and which business numbers change
meaning. It reads both sides from git and renders dbt models in its own sandbox, so it needs no
dbt run, no warehouse and no credentials.

| Command | Use it to |
|---------|-----------|
| `konstruct diff` | See the column-level changes, the breaking ones and the dbt models to rebuild |
| `konstruct review` | See which business numbers change meaning, in words the owners of those numbers read |
| `konstruct review URL` | Review a public pull request on GitHub without cloning it |
| `konstruct gate` | Check a change before you propose it |
| `konstruct lock` | Pin the upstream columns your project reads, and fail CI when one changes |

The [GitHub Action](github-action.md) runs `diff`, `review` and, if you ask, `gate` on every pull
request. To see how a number changed across many commits, see
[History of formulas and metrics](release-notes.md).

## Compare a branch with main

```text
$ konstruct diff
Diff main..working tree (4 files changed)
1 breaking change, 1 column changed, 1 column removed, 1 column added, row logic changed in 1
relation, 1 DAG changed, 1 exposure affected.

models/orders.sql  (model orders, modified)
  rows     + WHERE jaffle_shop.main.stg_orders.status <> 'returned'
           affects 10 tests, 1 exposure and 1 task downstream (exposures: customer_dashboard)

models/staging/stg_payments.sql  (model stg_payments, modified)
  added    method
  changed  amount
             was  jaffle_shop.main.raw_payments.amount / 100
             now  jaffle_shop.main.raw_payments.amount / 100.0 * 1.2
           affects 8 columns, 4 relations, 5 tests, 1 exposure and 2 tasks downstream (exposures:
           customer_dashboard)
  removed  payment_method
           BREAKS orders, which still reads it
           affects 4 columns, 1 relation, 5 tests, 1 exposure and 1 task downstream (exposures:
           customer_dashboard)

dags/jaffle_shop_daily.py  (DAG jaffle_shop_daily, modified)
  runs     task `dbt_run_marts`: no longer runs orders
```

![konstruct diff on a branch of the example project](../images/demo-diff.gif)

For each dbt model, SQL file and DAG file that changed, `diff` analyses the base and the current
version and compares each output column's canonical expression: the expression with every CTE,
subquery and alias inlined down to physical columns. It reports:

- columns added, removed and changed, with the expression before and after;
- join, filter and grouping conditions added or removed (the `rows` lines);
- breaking changes: a removed column that a model downstream still reads;
- DAG changes, such as a task that no longer runs a model;
- dbt tests, sources and exposures added or removed in YAML, and descriptions changed;
- what each change affects downstream: columns, relations, tests, exposures and tasks.

Reformatting, renaming a CTE and reordering columns leave every canonical expression as it was, so
`diff` does not list them. A real change is shown in full.

### Choose the commits to compare

The base is the merge base with main, and the head is the working tree. Either can be a date:

```bash
konstruct diff --base 2026-10-01 --head HEAD
```

This shows what changed in the data stack since the first of October, column by column, starting
from the last commit on the current branch before that date.

- A date alone means the start of that day. A date and time (`"2026-10-01 14:30"`) also works.
  Both are read in the machine's local time zone.
- A branch or tag named like a date is taken as that ref.
- The JSON output keeps the date as `base` and gives the commit it stands for as `base_commit`.

### Rebuild only what changed

`diff` works out what dbt has to rebuild: the changed models, the models whose columns, joins or
filters are downstream of a changed column, and the tests on them. It prints this as a
`dbt build --select` command and compares it with what `state:modified+` would build. On the
example above it builds 3 of the 4 models, because the reformatted `stg_customers` needs nothing.

```bash
dbt build --select $(konstruct diff --format selector)
```

A change to a macro, `dbt_project.yml` or the packages files compares every model whose rendered SQL
it changes, even when the model's own file is unchanged, and those models are in the selection. A
change that only rewords a comment or moves whitespace in a macro changes no model's SQL and selects
none.

### Breaking changes

A removed column is breaking when a model downstream still reads it in its current SQL.

- Any mention counts. A column that a CTE selects breaks the model without it, even where nothing
  after the CTE uses it.
- A change that also updates the models that read the column is not breaking.
- With `--fail-on-breaking`, `diff` also fails on a changed model that something reads when the head
  can no longer be read, or on a new model it cannot read. A model that could not be read at the base
  either is named, and does not fail the check.

### Changes to dbt YAML

`diff` reports tests, sources and exposures added or removed, and descriptions changed.

- A test turned off with `enabled: false` counts as removed, since dbt neither runs nor lists it.
- A YAML file whose base or head version cannot be read is listed with the reason, and nothing in it
  is compared, so its tests are not reported as removed.

### Options for `diff`

| Option | Effect |
|--------|--------|
| `--base REF` | The commit to compare with (default: the merge base with main). A date means the last commit on the current branch before it |
| `--head REF` | The commit to compare (default: the working tree) |
| `--format text\|markdown\|json\|selector` | `markdown` suits a pull request comment; `selector` prints only the dbt selection |
| `--json` | The same as `--format json` |
| `--json-file FILE` | Also write the result as JSON, with the list of breaking changes, whatever `--format` is |
| `--fail-on-breaking` | Exit with status 1 on a breaking change, for CI |
| `--dialect NAME` | Build the graph in that dialect first, and read both sides in it |

## Review what a change means

`konstruct review` says what a change does to the meaning of the business's numbers, for the
people who own them. It lists each number whose formula, rows, required filters, definition, grain,
columns, unit or currency changed, ranked by consequence, with the change in plain English and as
SQL. The column-level `diff` comes with it, collapsed under "For engineers".

Here it is on a public pull request that raises a sale fee from 5% to 8%:

```text
$ konstruct review https://github.com/KacperChojnacki1337/cs2-market-data-platform/pull/85
Konstruct: Fee amount pln and net sell price pln: its formula has 8.0 where it had 5.0

2 numbers computed in the SQL may change meaning (proposed by Konstruct, check each):

- fee amount pln (fct_realized_pnl): its formula has 8.0 where it had 5.0.
- net sell price pln (fct_realized_pnl): its formula has 8.0 where it had 5.0.
```

On your own branch, run `konstruct review` (or `konstruct review --base origin/main`).
`--format markdown` prints the pull request comment that the GitHub Action posts; see
[What the comment shows](github-action.md#what-the-comment-shows) for a full example. `review` runs
no SQL. To add the data effect (how each total moves on real rows), run
`konstruct verify --effect --base origin/main` (see
[The effect of a pull request](verify.md#the-effect-of-a-pull-request)).

### Declared and proposed numbers

The review leads with the numbers the project declares, and names one in its first line only when
it is declared. A number is declared when it is:

- a term bound in `definitions.yml` or a vocabulary;
- an approved definition;
- a metric of dbt's semantic layer;
- a Looker or Power BI measure;
- a number a dashboard reads: a dbt exposure, a Looker view or a Power BI table downstream of it.

Every other number is one Konstruct proposes from the SQL: a measure, rollup or flag column that a
model computes, which may or may not be a number anyone reads. In the JSON, each number has
`declared`.

Without a dbt manifest (`target/manifest.json`), the review reads the project's terms, vocabularies
and Looker and Power BI models, but not its dbt exposures or semantic layer. Only a manifest makes a
number declared through those.

### What the first line says

- When a declared number changes meaning, the first line names the one that changes most, says what
  the change does to it in a few words, and says whether that departs from its approved definition.
  Once the data effect has run, it also says which way its total moves.
- When no declared number changes, the first line names up to three proposed numbers whose kind of
  change is most often a real one (a filter added or removed, or a formula changed other than in its
  casts), each with the change, then how many more may change: "average order value: rows now need
  `orders.status = 'completed'`; 4 more numbers computed in the SQL may change meaning (check each)".
- When Konstruct could not read some models, the first line opens with them.

### What each declared number shows

For each declared number whose meaning changes, the review shows:

- **The change in plain words.** Tables are named as their readers know them (`orders` for
  `raw_orders` or `stg_orders`), and a filter is described by what it leaves out or keeps: "no longer
  leaves out payments on orders whose status is 'returned'".
- **The effect on the data**, once it has run: the rows and keys that change, the total before and
  after in the term's currency, and one example row. Without data, the review gives the command that
  works it out.
- **The sign-off.** When an approved definition in `definitions.yml` covers the number and the
  change gives it a new meaning without a new approval, the review quotes the definition and says its
  owner needs to approve it again.
- **Where it is shown**: the dbt exposures, Looker views and Power BI tables downstream of the change
  that read the number.
- **The change as SQL**, and the files on the number's way: the models it is computed from, through
  their columns or through the filters and joins of their rows.

A number's meaning is compared as [`konstruct timeline`](release-notes.md#follow-the-business-model-commit-by-commit)
compares it, with the base and the head taken as one change.

### How numbers are ranked and listed

The review ranks changes by consequence:

1. a departure from an approved definition;
2. declared numbers, then proposed ones;
3. within each group, a change the data shows moving values, then one with readers, then one with a
   written definition, then by how much the data moved.

It then lists them as follows:

- The first three declared numbers are shown in full. The other declared numbers get one line each,
  or are grouped by model past five.
- Proposed numbers follow, the likeliest first, up to five numbers in all (counting the declared ones
  shown in full). Each has its short name, its model and what the change may do to it. The rest are
  grouped by model.
- Numbers that the same change alters in the same SQL share one line. That line counts as one of the
  five and names at most five numbers.
- A number the data shows not moving is listed under "Checked, no change", unless it departs from its
  definition. A proposed number the data shows not moving is not counted.
- The column-level review is collapsed under "For engineers", with the dbt build command and notes.
  Columns added with nothing downstream take one line for each model. Numbers composed down to the
  same sources are listed once. Both name at most five and count the rest.
- The gate's findings follow when the gate ran.

### Which changes are named

A number is named only when the change can be shown exactly:

- a constant changed;
- a filter added or removed, shown as its SQL;
- a filter changed, shown by the part that changed (a condition added or taken away, or the smallest
  part that reads differently);
- a column swapped for another.

Other changes are counted without naming the number: a change to its joins or grouping, a formula
changed only in its casts or too long to show by the part that changed, and a condition moved to
another model. Past ten numbers, the count says how many models they are in.

Numbers of one name changed alike in several models are named once. Two numbers of one name are told
apart by their models.

When the change alters a model's join or filter conditions and no listed number shows it, the review
is never an all clear. It says which model's row logic changed, what changed where it can be shown
exactly, and how many columns it reaches, in the model and downstream.

### How changes to rows are worded

Each condition on a number's rows that changes gets its own line, or is counted:

- **A filter whose value changed**: "rows now need `d >= '2023-10-01'` (was `d >= '2025-01-01'`)".
  Where a subquery in it is too long to show, it is shortened alike on both sides.
- **A filter moved to another step of its query**: "`o.x = 1` now applies after the window functions,
  not to the rows read before the window functions".
- **A join whose kind changed** and whose ON holds the same conditions on both sides is described by
  the rows it keeps: "rows with no match in `payments` are now kept".
- **Everything else** is counted by kind ("a join condition changes"): filters too long to show,
  other join conditions, grouping, `DISTINCT`, and conditions moved to another model.

Some moves and joins are counted, or described by their ON:

- A filter's clause sometimes cannot tell where it applied, as a `WHERE` over a subquery applies
  after the subquery's grouping, window functions and `LIMIT`. So a filter moved into or out of a
  subquery with a window function or a `LIMIT`, between a `HAVING` and a `WHERE` that tests an
  aggregate, or between a `QUALIFY` and a `WHERE` before no window function, is counted.
- A join whose kind changed is described by its ON ("the join on `payments.order_id = orders.id` is
  now an inner join (was a left join)") when another condition on either side, except a `GROUP BY`,
  reads the table it may find no match in; when the model joins that table more than once; or when
  the change adds or removes another outer join.

### What counts as a change of meaning

These keep a number's meaning:

- A formula written another way that computes the same thing: `amount / 100` as `amount * 0.01`,
  `SUM(a) / 2` as `SUM(a * 0.5)`, by the formula identity test that
  [`konstruct conform`](conform.md) uses.
- A rewrite that keeps every value: `CASE WHEN p THEN TRUE ELSE FALSE END` as `COALESCE(p, FALSE)`,
  or a label spelt anew in a `CASE` branch that no comparison can match.
- A number that new columns also hold, or a new model that holds the same number.
- A cast to a double that no division reads, and a cast to text of no set length that is only
  counted.
- A table the change renames, which reads as the same table.
- How dbt materialises the model.
- A second reading of a relation beside the first.
- A window added to a query, or one that computes a column the number does not read.

These change it:

- A cast to a decimal, which rounds a value with more places (`0.1234` as `NUMERIC(38, 2)` is
  `0.12`).
- A cast to `FLOAT` or `REAL` (four bytes in PostgreSQL and DuckDB), to a whole number, or to text
  that is compared, ordered or taken the largest of.
- A self-join whose sides change places (`a.id = b.customer_id` for `a.customer_id = b.id`).
- A filter moved across a `QUALIFY`, a `LIMIT` or a window function whose result the number reads
  (over a window written in place or named in a `WINDOW` clause), wherever other windows stand on the
  number's way, as it changes which rows are ranked, counted or kept.

The largest and the smallest of a measure (`MAX(total_rooms)`) are numbers, as a sum or a count is.

In the plain words, a cast reads as the value ("budget as a number with 2 decimal places is greater
than 0"). Formulas are shown without their SQL comments. A truncation written with its date part last
(BigQuery's `DATE_TRUNC(order_date, MONTH)`) is read the right way round when the project's dialect
is not known.

#### Left joins that keep every row

A left join that the change adds or removes keeps every row of each number and of the model, so it
is no change, when the joined relation has one row per key it is joined by:

- The relation has one row per key when it is grouped by the key, keeps the first row of each key
  (with `QUALIFY`, for example), or is tested unique. The test may be on the relation, or on a column
  it passes on unchanged through models that repeat no row.
- A test on the other side of the join, or on a model computed from the relation, is not enough.
- The join must use the key as it is, or cast to text on both sides. A key under a collation in the
  ON, the other side's key in a model upstream, or a cast to a number does not count.
- A grouping by a key collated before it holds one row per key under that collation.
- The joined relation's own filters may leave out rows of it, as long as they leave out none of the
  left side.

#### Filters inside a grouped query that a model left joins

A condition the change adds inside a grouped query that a model left joins (such as a filter before
the grouping) keeps a number's meaning when all of these hold:

- the query is grouped by the columns the join reads of it;
- the number reads none of that query's columns, in its value, its filters, its grouping or a later
  join, and none unnested into rows;
- the join's ON sets the query's keys equal to columns as they are: not under a collation, not cast
  other than to text on both sides, and not computed. The ON is read without the columns' types, so a
  text key that the warehouse casts to compare with a number counts as compared as it is;
- no `UNION`, `EXCEPT` or `INTERSECT` other than `UNION ALL` merges or matches rows after the join;
- the base's SQL made the same join.

The model then keeps each of its rows once, as it did before.

### When a number is not checked

The review never gives an all clear for what it could not read. It names these as not checked:

- **A dbt project none of whose models can be read.** The review says its numbers were not checked.
- **A model the change alters that Konstruct cannot read**, or whose columns it cannot trace. The
  review opens with "Konstruct could not read `models/x.sql` at the head (why), so its numbers were
  not checked". Its columns count as unknown, so nothing breaks, and `dbt build` selects it.
- **Each number computed from such a model**, or from a model built from it, whether or not it reads
  differently. When its formula is composed to source on both sides, a change of formula is still
  reported and only its rows are named as not checked.
- **A number Konstruct proposed at the base and no longer proposes at the head** while its column is
  still there (for example, because the change adds a measure over it).
- **A changed SQL file that no model or snapshot is read from**, in a model or snapshot path. An
  example is a model of a package installed in the repository, in its `packages-install-path`
  (`dbt_packages/` by default or where the setting is a template) or in `dbt_modules/`. Deleted files
  count too. The file is named as not read, on the side where dbt builds it, and an installed
  package's changed files take one line for the package.

The review counts what was not checked in one line after every number that changes, and lists them
collapsed beneath it: one line for the models and sides they are computed past, naming five models
and five numbers and counting the rest. The JSON names each in `unchecked`.

A model or snapshot that dbt disables (`enabled=false` in its `config()`, its YAML or
`dbt_project.yml`, for the target the build reads) is not counted on a side where it is disabled. One
disabled on both sides is not named.

### Which dbt target is read

The review needs no dbt artefacts and never runs dbt. A model is rendered for the target named by:

1. `[dbt] target` in `konstruct.toml`;
2. otherwise the `DBT_TARGET` environment variable;
3. otherwise the `target` of the project's profile.

With none of these, or with a target written as a template (`{{ env_var(...) }}`, which Konstruct
does not render), a model is rendered as a production target builds it (`target.name` is `prod`).

### Options for `review`

| Option | Effect |
|--------|--------|
| `--base REF` | The commit to compare with (default: the merge base with main) |
| `--head REF` | The commit to compare (default: the working tree, read at HEAD) |
| `--format text\|markdown\|json` | `markdown` is the pull request comment, one line when nothing changes meaning |
| `--json` | The same as `--format json` |
| `--json-file FILE` | Also write the result as JSON |
| `--comment FILE` | Also write the comment the GitHub Action posts, within 10,000 characters |
| `--gate FILE` | With `--comment`, add the gate's findings from that file (written by `konstruct gate --json-file`) when the gate failed or there is something to review |
| `--summary-url URL` | With `--comment`, the link a cut comment ends with |
| `--vars YAML` | Build the graph with these dbt vars first, and read both sides with them |
| `--dialect NAME` | Build the graph in that dialect first, and read both sides in it |
| `--no-dbt`, `--no-warehouse` | Never run dbt, or connect to no warehouse, in that build |

## Review a public pull request

`konstruct review` also reviews a public pull request on GitHub, given by its URL or as
`OWNER/REPO#N`, without a clone of your own:

```bash
konstruct review https://github.com/OWNER/REPO/pull/N
```

It prints the review as for a local change, in any `--format`, and takes `--json-file` and
`--comment`. [Reviews of public pull requests](review-gallery.md) shows what it prints on merged
pull requests of public dbt projects.

### What it fetches and runs

- Konstruct clones the repository into a temporary directory without its files' contents (a blobless
  partial clone) and fetches the pull request's head.
- It checks out only the dbt project's directory, the files directly in each folder above it and the
  CI workflows, at the base and at the head. It compares them, then removes the clone.
- Nothing from the repository runs: no dbt, no `dbt deps`, and none of the warehouse connections,
  paths or plugins its `konstruct.toml` names. Git LFS files stay as the pointers the commits hold.
- The head is built with the macros of the dbt packages its project names, fetched without dbt (see
  [dbt packages](inputs-dbt.md#dbt-packages)). `--no-packages` turns this off.

### Which base and which project

- **The base** is the merge base of the head with the pull request's base branch, which GitHub's REST
  API names. Konstruct uses the token in `GITHUB_TOKEN` when it is set.
- When the API cannot be reached, the base branch is the repository's default branch, and the review
  says so.
- A pull request merged with a merge commit, into the base branch or into a branch merged into it
  later, is compared with the base branch as it was when the change entered it.
- A pull request whose head is on the base branch's own first-parent line, as a fast-forward merge
  leaves it, gives git no sign of where it began. It is refused unless the API names a base before
  its head. You can then review it in a clone with `--base`.
- **The dbt project** is the one whose SQL files (models and macros) and `dbt_project.yml` the pull
  request changes most. Konstruct names the other projects whose SQL it changes.
- A change to a macro or to the project's vars alone is reviewed like a change to a model: the models
  are rendered on both sides and compared.

### Options for a pull request

| Option | Default | Effect |
|--------|---------|--------|
| `--project-dir DIR` | the project the pull request changes most | The dbt project to review, by its directory in the repository |
| `--max-size MB` | 500 | The most the temporary clone may take on disk |
| `--timeout SECONDS` | 600 | The most time fetching, building and reviewing may take together |
| `--no-packages` | off | Build without the dbt packages the project names |

Reaching `--max-size` or `--timeout` stops the review with a message naming the option to raise.

### When it cannot review

Each of these ends with a message and exit status 1:

- a private repository (clone it and run `konstruct review --base` in the clone);
- a pull request that does not exist;
- a repository with no `dbt_project.yml`;
- a pull request that changes no SQL file (a model or a macro) and no `dbt_project.yml`.

## Check a change before you propose it

`konstruct gate` is the check a change must pass before it is proposed. It brings the graph up to
date with the working tree, compares it with the base, and exits with status 1 when it finds a
problem. A coding agent runs it before opening a pull request (the Konstruct skills, the plugin's
hook and the `gate` MCP tool tell it to), and the GitHub Action runs it with `gate: true`.

```text
$ konstruct gate
Gate failed: 1 finding to fix before proposing the change.

conflicting-definition: gross.revenue computes 'revenue' differently from ltv.revenue (filter
  WHERE: orders.status <> 'void')
  file  sql/gross.sql
  fix   Compute it the way the existing column does, or name the difference in definitions.yml.
```

Each finding names the file and says how to fix it. The gate also fails on the findings of checks
that plugins add.

### What the gate checks

| Rule | Fails when the change |
|------|-----------------------|
| `breaking` | Removes a column that a model, task or dashboard still reads, or changes a model something reads so that the head can no longer be read |
| `approved-definition-changed` | Gives a term approved in `definitions.yml` a new meaning |
| `conflicting-definition` | Makes a column compute a business idea differently from an existing column |
| `data-law-broken` | Breaks a data law that `konstruct verify --laws` found to hold on all the data |
| `platform-definition-differs` | Makes a semantic layer metric that conformed to the code an error |
| `consumer-pin-changed` | Alters a column that another repository pins in its `konstruct.lock` |
| `sensitive-flow` | Moves sensitive data into a model or exposure not marked to hold it |
| `unmasked-copy` | Copies a column the warehouse masks into a table, unsanitised |
| `sensitivity-removed` | Takes away a mark that makes a column sensitive |

The three sensitivity rules are described in [Sensitive data and erasure](sensitivity.md#the-gate).

Only what the change touches is judged:

- A conflict between columns the change does not touch does not fail it. A change to either side of
  an existing conflict does, until the two agree.
- Two columns bound to different terms in `definitions.yml`, such as net and gross revenue, are two
  definitions on purpose and do not fail it.
- A pair of conflicting columns that the change both alters is one finding.

#### `breaking`

- It fails whatever `fail-on-breaking` says in the Action.
- A changed model something reads that could be read at the base (or is new) and cannot be read at
  the head fails it, since whether it removes a column is not known.
- A model that could not be read on either side is not a finding.

#### `approved-definition-changed`

A term approved in `definitions.yml` gets a new meaning when its wording, columns, filters or grain
change, or when a column it names, or one upstream of it, is computed differently, is removed, or
gains or loses a row condition. The fix is for the term's owner to approve it again.

#### `conflicting-definition`

The change adds or alters a column, or alters one through a new filter on its relation or a change
upstream, that computes a business idea differently from an existing column: with another filter,
source, join or aggregation, as [`konstruct conflicts`](conflicts.md) finds.

- The pairs that `konstruct conflicts` lists only with `--all` (one measure at another grain, or
  columns that share only a name) count too, and the message says which kind it is.
- `--measure-conflicts-only` counts measure conflicts alone.
- One kind of pair does not fail: a pair that is not a measure conflict, groups by different columns,
  differs only in its joins, and counts distinct values or takes a minimum or maximum. For example,
  distinct calls per company and per contact, over the same source columns and filters, pass.
- A sum, an average or a count of every row over the join, which counts again each row the join
  repeats, still fails, and so does a join that repeats rows at the same grain.

With `--only-new` (the Action's `gate-only-new: true`), the gate fails only on what the change
brings:

- A conflict the base has as well (between the same two columns, with the same idea and differences)
  is listed as not counted. A model the change renames keeps its columns.
- When the base cannot be built from its files, every conflict counts and the result says so. In the
  JSON, `base_unread` says why.

With `--name-only-listed` (the Action's `gate-name-only-listed: true`), a pair of columns that share
only a name is listed under `name_only` in the JSON and does not fail the gate:

- A gate that passes gives how many such pairs there are.
- Pairs of names alike that read no source column in common are left out, so two models that compute
  one number from different tables pass.
- Two sums or averages of amounts of one name still fail.

Bind the columns to [business terms](definitions.md) so the gate judges them by meaning: one term
when they are one number, and a term of its own for each when they are not.

#### `data-law-broken`

A data law that `konstruct verify --laws` found to hold on all the data no longer follows from the
SQL of a model the change alters. Examples are a join on a key no test covers, a new filter, another
factor, a `SUM` become an `AVG`, or a removed model.

- The laws are read from `konstruct-out/laws.json` as committed at the base. Run
  `konstruct verify --laws` on the main branch and commit that file.
- The result says where the laws came from, or that none was checked (see
  [Laws in the gate](verify.md#laws-in-the-gate)).
- The finding names the model.

#### `platform-definition-differs`

A metric of a semantic view, metric view or Ossie model fails the gate when it conformed to the code,
or its required filters held, when `konstruct conform` last recorded it (in
`konstruct-out/conform.json`, committed), and is now an error, or the graph no longer has what it
reads.

- Its layer files are read again and checked against the code at the head.
- Only errors count: differences matched by name, by a synonym or against an approved formula (see
  [Checking semantic layers](conform.md)).
- A change that only removes or alters the metric it was compared with is reported as the pair of the
  two.

#### `consumer-pin-changed`

A repository listed in `repositories` pins a column in its `konstruct.lock`, and the change alters
the column's formula, row conditions, sources or type, or the approved term bound to it (see
[Warn consumers before a change reaches them](#warn-consumers-before-a-change-reaches-them)). The
finding names the consumer and the command it runs to accept the change.

### Options for `gate`

| Option | Effect |
|--------|--------|
| `--base REF` | The commit to compare with (default: the merge base with main) |
| `--no-update` | Use the graph as it is |
| `--no-dbt`, `--no-warehouse`, `--vars YAML` | As for `build`, for the update. The base is built with the same vars |
| `--only-new` | Fail only on what the change brings |
| `--name-only-listed` | List a pair of columns that share only a name, and do not fail on it |
| `--measure-conflicts-only` | Fail on a measure conflict alone |
| `--format text\|markdown\|json` | `--json` for short |
| `--json-file FILE` | Also write the result as JSON |

## Pinning what you read

A repository that reads another team's data, such as a dashboard repository, a downstream dbt
project or a feature pipeline, pins exactly what it relies on with `konstruct lock`, and fails its CI
when that changes.

```bash
konstruct lock                    # write konstruct.lock; commit it
konstruct lock --check            # in CI: fail when a pinned column changed
```

```text
$ konstruct lock --check
konstruct.lock: 1 of 2 pinned upstream columns changed since it was locked.

main.ltv.total  (ltv.total, built by finance, ../finance/ltv.sql)
  formula changed
    locked  SUM(orders.amount)
    now     SUM(orders.amount) * 2
    change  added * 2
  changed by         Ana in 327233e on 2026-11-11: Double lifetime value
                     ltv.total: was SUM(orders.amount)
                                now SUM(orders.amount) * 2
  your columns       report.doubled
  accept it          konstruct lock --update main.ltv.total
  or keep the old    ask finance to revert 327233e (by Ana)
```

### What a pin records

`konstruct lock` pins each upstream column the project reads: one it does not build, from a
repository listed in `repositories` or a table in a shared warehouse. For each, `konstruct.lock`
records:

- a fingerprint of the column's formula, composed down to source columns;
- the row conditions of every relation on the way, including those of the relations it is joined
  to, filtered or grouped by (with the labels in [Conditions on rows](#conditions-on-rows));
- the source columns it reaches, and its type;
- the business terms bound to it, with a version of their meaning;
- its verification state.

Names limit the lock to those columns, relations, exposures or terms:
`konstruct lock weekly_dashboard` pins what that exposure reads. The lockfile is written at the root
the graph was built from.

### Check the pins in CI

`konstruct lock --check` exits with status 1 when a pinned column's formula, row conditions, sources
or type, or an approved term bound to it, differs from what was locked, or when the column is no
longer built. For each change it shows:

- the locked and the current formula side by side;
- who changed it, from git history;
- which of the project's own columns read it;
- the command to accept it, or the commit to revert to keep the locked meaning.

`--format markdown` gives the check for a pull request comment, naming no commit or author. `--json`
gives the result for scripts, and the `lock_check` MCP tool gives it to an agent.

### Accept a change

A pinned column keeps its pin, as a package lockfile keeps its versions. A plain `konstruct lock`:

- adds what the project newly reads, and drops what it no longer reads;
- brings up to date what fails no check, such as an approval date or a verification;
- keeps the rest as locked.

`konstruct lock --update` accepts every change after review, and
`konstruct lock --update main.ltv.total` accepts the change to one column.

### What is not a change to a pin

Fingerprints are built from canonical expressions, so these leave a pin as it was: reformatting,
renamed CTEs, reordered columns, passthrough models, a mirrored comparison (`10 <= a` is `a >= 10`),
conjuncts in another order, and a filter moved into a model upstream.

- A relation reached through the side of an outer join that may find no row, or before a window
  function or `LIMIT`, is pinned as such (`LEFT JOIN main.customers BEFORE WINDOW`). Moving a filter
  across the join or the window is a change.
- The lockfile writes a `RIGHT JOIN` as the `LEFT JOIN` of its sides the other way round, and drops
  `OUTER` and `INNER`.
- A seed is pinned by a checksum of its file, and a column with no formula (a Python model) by a
  checksum of the file that builds it.
- A relation that more than one statement writes (a `CREATE` and an `INSERT`) is pinned with the
  conditions of every one of them.

### After upgrading Konstruct

- The lockfile records the canonical form it was printed in. A Konstruct that prints formulas
  differently fails the check once, asking you to lock again after review.
- Earlier versions pinned only the last statement of a relation that several statements write. After
  an upgrade, the check reports the pins on such a relation's columns as changed, once. A
  `konstruct diff` between a graph an earlier Konstruct built and a new one shows the other
  statements' conditions as added.

### Warn consumers before a change reaches them

A producer that lists its consumers in `repositories` learns what a change does to them first:
`konstruct gate` fails with `consumer-pin-changed` when the change alters a column a consumer pins.
The finding names the consumer, what changed and the command the consumer runs to accept it.

- Only the pins on columns the change alters are checked, so a consumer that has not locked again
  since an earlier change does not fail every later change.
- A consumer lockfile that cannot be read fails only a change to a column that repository reads.
- A consumer lockfile written in another canonical form still fails a change to a column it pins,
  and says that the change to the pin cannot be told apart from the change of form.

### Options for `lock`

| Option | Effect |
|--------|--------|
| `name ...` | Pin only these columns, relations, exposures or terms |
| `--check` | Compare the lockfile with the build, and exit 1 when a pinned column changed |
| `--update [COLUMN ...]` | Accept every change, or the changes to these columns |
| `--no-history` | With `--check`, read no git history for who changed what |
| `--format markdown` | With `--check`, a pull request comment |
| `--no-write` | Show what would be written, and write nothing |
| `--json` | The result as JSON |

## How changes are compared

### Formulas

Each output column is compared by its canonical expression, with every CTE, subquery and alias
inlined down to physical columns. Join, filter and grouping conditions are compared the same way.

### Conditions on rows

A relation's conditions are the clauses that decide which rows it has. Each is listed with a label
that says where it applies, so moving a condition to where it decides other rows is a change.

| Label | Where the condition applies |
|-------|-----------------------------|
| `WHERE`, `JOIN ON`, `GROUP BY`, `HAVING`, `QUALIFY` | The rows of the query, wherever in its CTEs and subqueries it is written |
| `LEFT JOIN ON`, `RIGHT JOIN ON`, `FULL JOIN ON` | Which rows an outer join joins |
| `LEFT JOIN WHERE`, `RIGHT JOIN WHERE`, `FULL JOIN WHERE` | Any other filter on the side of an outer join that may find no row |
| `DISTINCT`, `DISTINCT ON` | The rows a `SELECT DISTINCT` keeps, or the one row for each key a `DISTINCT ON` keeps |
| `LIMIT`, `OFFSET`, `ORDER BY` | How many rows a query keeps or skips, and the order it picks them in |
| `UNION`, `INTERSECT`, `EXCEPT` | A set operation that removes duplicates or matches rows, as `UNION: DISTINCT` or `INTERSECT: ALL` |
| `ROWS FROM` | The rows a query makes itself, which no column of a relation describes |
| `SAMPLE` | The rows a `TABLESAMPLE` of a source, or DuckDB's `USING SAMPLE` of a query, keeps |
| `... BEFORE WINDOW`, `... BEFORE LIMIT` | A condition applied before a window function or `QUALIFY`, or before a `LIMIT` or `OFFSET` |

More on each label:

- A join is labelled with its kind, as written (`INNER JOIN ON`, `SEMI JOIN ON`).
- `GROUP BY ALL` is listed as the keys it groups by: the select items without an aggregate, a window
  function or a function sqlglot does not know (which may aggregate).
- A CTE or subquery that only selects and filters, alone on the side of an outer join that may find
  no row, has its `WHERE` listed under `... JOIN ON`, as the same condition in the ON would be. That
  side is the one a `LEFT JOIN` joins, or the one read `FROM` or after a comma before a first
  `RIGHT JOIN` (a `JOIN` binds tighter than a comma).
- A filter under `... JOIN WHERE` decides which rows join. The same filter outside the join removes
  rows.
- An `ORDER BY` is listed only where a `LIMIT`, an `OFFSET` or a `DISTINCT ON` picks rows by it.
- A `UNION ALL` keeps every row of each branch and has no label.
- `ROWS FROM` covers a table function such as `range(2)`, a `VALUES` list, an `UNNEST`, a `LATERAL`,
  a `LATERAL VIEW`, a Snowflake `TABLE(...)`, a `PIVOT` or `UNPIVOT`, a CTE or subquery that reads no
  relation, and a set-returning function a `SELECT` selects (`unnest(items)`).
- The `BEFORE` steps are listed nearest first, as `WHERE BEFORE WINDOW, LIMIT`.
- In an [OpenLineage export](exporting.md), a filter listed under a `LEFT JOIN ON` has the subtype
  `JOIN`, and one listed as a `LEFT JOIN WHERE` keeps the subtype `FILTER`.

### Relations read more than once

Each condition names its columns, and the tables a subquery in it reads, by their relations without
aliases, so renaming an alias is no change.

Where a query reads a relation more than once (a self-join, a role-playing join such as an order's
billing and shipping customer, or a CTE that two others read), each reading is numbered,
`"orders#1"` and `"orders#2"`, in its conditions and in its columns' formulas. Which reading each
column, filter or join comes from is part of what is compared.

- The numbers come from what the query says, whatever its aliases or the order it is written in. Of
  the ways to number the readings, Konstruct takes the one whose conditions and formulas come first
  once printed with the operands of `=`, `<>`, `AND` and `OR` in order.
- A CTE referenced more than once names a reading through one of its references by its reading in
  the CTE and the reference's number: `"orders#2/1"`.
- A `#` in a relation's own name is written `##`.

These are changes:

- joining each order to its parent where it was joined to its child;
- joining an order to every order of its kind where it was joined to every order;
- moving a filter from one reading to another;
- passing on another reading's columns through a `SELECT *` (listed as `SELECT: "orders#2".*`);
- turning a `LEFT JOIN` of a relation to itself into a `RIGHT JOIN`.

These are not:

- renaming aliases;
- reordering the select items, the CTEs, or the branches of a `UNION` or `INTERSECT` (the branches of
  an `EXCEPT` stay in their order);
- writing the two sides of an `=` or a comparison the other way round (`a < b` as `b > a`);
- writing a relation on the other side of an inner join, or a whole `ON` on another inner join.

#### Inner, cross and outer joins

- Inner joins commute. An `ON` split into its conjuncts across two inner joins is listed as two
  conditions.
- A cross join, a comma join and `ON TRUE` are one join. A relation the query inner-joins that none
  of its inner joins' `ON`s names is listed as joined: `JOIN payments ON: TRUE`.
- An outer, semi or anti join whose `ON` names none of the relations or readings it joins is listed
  once more with each of them named, `LEFT JOIN "orders#2" ON: TRUE`, as the side it keeps decides
  which rows it has.

### How each side is read

Each side of a change is read from its own commit.

- The base's models are rendered with the base's macros and `dbt_project.yml`, and the head's with
  the head's. Where the head is the working tree, that is the working tree's files, or the commit
  checked out in it when nothing has changed.
- The dbt packages installed now render both sides, since git does not hold them.
- Each side reads a model against the columns its own versions of the upstream models make. So a
  change that drops a column and its use downstream compares the downstream model on both sides, and
  reports the column it removes.
- dbt models are rendered without dbt (see [Without a manifest](inputs-dbt.md#without-a-manifest)).
- `konstruct review` reads both sides this way, so its "For engineers" table shows the same changes
  as `diff`.

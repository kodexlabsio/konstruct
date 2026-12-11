# History of formulas and metrics

Konstruct reads a repository's git history and shows how its numbers changed: which formula,
filter or definition changed, in which commit, by whom, and whether anyone approved it since. Use it
to answer "when did this number's calculation change?", to write a change log for the people who read
the numbers, or to see how the model of the business grew.

| Command | What it shows |
|---------|---------------|
| `konstruct history <table.column>` | Every change to one column's formula, and to the business terms bound to it |
| `konstruct release-notes` | A change log of formulas, filters and terms over a range of commits |
| `konstruct timeline` | How the entities, relationships, properties and metrics changed, commit by commit |
| `konstruct verify --effect` | What each of those changes does on today's data |

Each compares what Konstruct makes of the SQL, so a commit that only reformats SQL or renames a CTE
is not listed. To compare one branch with its base, see [Review a change](reviewing-changes.md). To
find why a metric's value moved between two periods, see [Why a metric moved](whymoved.md).

## Trace one column's formula

`konstruct history` answers "when did this number's calculation change, and who approved it?"

```text
$ konstruct history ltv.total
History of ltv.total (ltv.sql)
2 formula changes; 'lifetime value' last approved by Grace in 745d991, before the latest formula
change.

  2026-01-05  c9e560a  Ada  Add lifetime value
    added  SUM(orders.amount)
    term  'lifetime value'  definition  none → What a customer has paid us.
                            owner       none → Ada
                            status      none → draft

  2026-02-01  745d991  Grace  Approve lifetime value
    term  'lifetime value'  owner   Ada → Grace
                            status  draft → approved

  2026-04-01  d71c2ce  Linus  Net of refunds
    was  SUM(orders.amount)
    now  SUM(orders.amount - orders.refund)
```

The summary line says whether a bound term was approved after the latest formula change, so a
formula that changed after its approval stands out.

### What it reads

- The git history of the file that defines the column (a dbt model, a SQL file, or the SQL file a DAG
  task runs), following renames.
- The column's formula at each commit and at its parent, with the same analysis as the build. A
  commit that only reformats the SQL, and a merge, are not listed.
- The history of every `definitions.yml` that binds a business term to the column. Each change to the
  term's status, approval date, owner and definition is listed with the commit's author and date.
- Uncommitted edits, which come last.

### How approvals are counted

- Commits are ordered by ancestry, whatever their dates, so a change rebased onto a branch after an
  approval comes after it.
- A term is approved by a commit that makes its status `approved`, or that moves its `approved` date
  while it stays approved.
- A term that first appears already approved, such as a renamed one, is not an approval.

Where the history is incomplete (a shallow clone, or more commits than `--limit`), or a version's SQL
cannot be analysed, a note says so.

| Option | Effect |
|--------|--------|
| `-n/--limit N` | The most commits read for each file (default 50) |
| `--json` | The result as JSON, for scripts and agents |

The `history` MCP tool gives the same result to an agent.

## Write release notes for a range of commits

`konstruct release-notes` writes a change log of a data stack's formulas for the people who read its
numbers: what changed in each formula and filter, in which commit, by whom, what it affects
downstream, and whether the business term it holds was approved after the change.

```text
$ konstruct release-notes --since v1
Release notes since v1 (HEAD)
2 changes in 2 of 2 commits since v1.

  2026-11-03  53bd699  Sam  Leave gift cards out of lifetime value
    customers.customer_lifetime_value: formula changed
      was  SUM(stg_payments.amount)
      now  SUM(CASE WHEN stg_payments.payment_method <> 'gift_card' THEN stg_payments.amount ELSE 0 END)
      - it was the sum of [amount]; it is now the sum of ([amount] if [payment method] has a value other than 'gift_card', else 0)
      - affects 1 column, 1 relation downstream
      - 'Customer lifetime value' (bound to it) is approved, but not since this change
```

For every commit in the range, each dbt model and SQL file it changed is compared with its parent,
the way [`konstruct diff`](reviewing-changes.md) compares a branch. Each entry is one of:

- **A formula** added, removed or changed, with the column's own expression before and after, in SQL
  and in plain English (see [In plain English](explain.md#in-plain-english)).
- **Rows**: a relation whose joins, filters or grouping changed, with each condition removed and
  added, in SQL and in plain English.
- **A term**: a change to a business term's status, approval date, owner or definition in
  `definitions.yml`.

Each formula and row change lists:

- what is downstream of it: columns, relations, and dbt exposures with their owners;
- for each business term bound to it or downstream of it, the first commit at or after the change
  that approved the term, with the commit's author and date, or that none has.

A term from an ontology pack is not listed, as it has no approval of its own.

### Options for `release-notes`

| Option | Effect |
|--------|--------|
| `--since REF` | Start after this commit, tag or date (`2026-10-01`). Default: the latest tag before `--until`, or the whole history when there is no tag |
| `--until REF` | End the range here (default: HEAD) |
| `-n/--limit N` | The most commits read (default 200) |
| `--format text\|markdown\|json` | `markdown` to post to a wiki, a chat channel or a pull request |
| `--json` | The same as `--format json` |

With the default `--since`, the notes up to a release's tag cover that release.

### Details

- A file a commit moves is compared with itself at its old path, as git pairs moves. A SQL file
  deleted and another added in one commit that build the same tables are taken as one file moved too.
- In a shallow clone, the oldest commit read cannot be compared with its parent, so it is left out,
  with a note saying to fetch more history.
- Where the SQL has templating Konstruct cannot render, it shows `'__konstruct__'`, and a note says
  so.
- dbt refs and macros are rendered as they are now for every version, as `konstruct history` does.
- Uncommitted changes are not listed.

## Follow the business model commit by commit

`konstruct timeline` shows how the model of the business changed, one commit at a time. For each
commit it builds the world (the entities, their properties and relationships, and the metrics) as
the commit's files hold it, and compares it with the world at the commit before. Each entry lists
what was added, removed, renamed or changed, in plain English, with the commit's author, co-authors
and date.

```text
$ konstruct timeline --since v1
Timeline since v1 (HEAD)
4 changes to the business in 3 of 3 commits since v1.

  2026-02-01  c23fc4e  Sam  Count returned orders in revenue
    metric 'Revenue': filters changed
      - answers no longer have to keep only rows where [status] has a value other than 'returned'

  2026-02-20  5749f3b  Ada  Test that orders belong to customers
    relationship 'order -> customer (orders.customer_id = customers.customer_id)': added
      - each order now refers to a customer through orders.customer_id = customers.customer_id, many-to-one, trusted as declared
    property 'order.customer_id': refers_to changed
      - it now refers to customer

  2026-03-05  da5c347  Priya  Approve customer lifetime value
    metric 'Customer lifetime value': approved, status changed
      - approved on 2026-03-05
      - its status changed from draft to approved
```

### What counts as a change

The timeline compares what the build makes of each commit, whatever the text of its files. A commit
that only reformats SQL, renames a CTE, moves `definitions.yml`, or puts a model that only passes
columns on between two others has no entry. It reports changes to:

- **Entities**: added, removed or renamed (the same keys under another name), and changes to their
  keys, the relations that hold them, the business term that names them (with its status, owner and
  approval date), and how far they are trusted.
- **Relationships**: one entity referring to another through a pair of columns, added or removed,
  and changes to its cardinality and trust.
- **Properties**: the columns that describe an entity, added, removed or renamed (the same formula
  under another name), and changes to their formula composed down to source columns, their
  description, the terms bound to them and the entity they refer to.
- **Metrics**: every metric, including those Konstruct proposes from the code, added, removed or
  renamed (the same columns, formula and definition under another name). It also reports changes to
  the formula composed down to source columns, the joins, filters and grouping it is computed over,
  its required filters, its grain, unit and aggregation, its status, owner and approval date, and how
  far it is trusted.

Trust is a fact's confidence (`verified`, `declared` or `inferred`) and what `konstruct verify`
found of it, with the evidence. Removing a uniqueness test, for instance, lowers the trust of the
entity whose key it tested, and can remove the relationships that relied on it.

### A release note for each metric

Each metric change also gives a release note: what changed, in which commit and by whom, and whether
the metric was approved since and by whom.

```text
Revenue: the required filter that keeps only rows where [status] has a value other than 'returned' was removed in c23fc4e (Sam); agreed, not approved since
Customer lifetime value: renamed from 'Lifetime value' in fe1f53f (Sam); approved in a commit by Priya on 2026-03-05 (da5c347)
```

An approval counts only when the approving commit contains the change. One made on a branch that
does not contain the change approved something else.

### Options for `timeline`

| Option | Effect |
|--------|--------|
| `--since REF` | Start after this commit, tag or date (`2026-10-01`). Default: the whole history |
| `--until REF` | End the range here (default: HEAD) |
| `--file PATH` | Read only the commits that changed this file or directory, relative to the project. Repeatable. Each commit is still compared with the whole world before it |
| `-n/--limit N` | The most recent commits read (default 50). A note says when there were more |
| `--format text\|markdown\|json` | `markdown` to post to a wiki, a chat channel or a pull request |
| `--json` | The same as `--format json` |

Commits are taken in the order of history, so a commit rebased onto a later one still comes after it,
and its date is the date its author wrote it. Merges are left out: what a merge brings is the commits
it merges, which are read themselves.

## The effect on today's data

A number moves when its definition changes or when its data does. `konstruct verify --effect`
separates the first: it runs each changed definition as it was before the commit and as it was
after, on the same data (the warehouse as it is now), and reports the difference.

### Add the effect to release notes

```bash
konstruct verify --effect --since v1
```

For each formula and row change, it runs the changed model's SQL before and after the commit and adds
the difference to the release note:

```text
      - on today's data: 100 rows in both; the sum of customer_lifetime_value falls from 1,672 to 1,467 (-12.3%); 10 of 100 rows with the same customer_id change customer_lifetime_value
```

For each change it gives:

- the rows each version returns;
- the sum of the changed column in each, when its values are numbers;
- where the relation has a key (a unique test or a primary key), how many rows of the same key
  changed value, and how many keys appeared or disappeared;
- with no key, how many of the column's values only one version gives.

A change to a relation's joins, filters or grouping changes no formula but can change every column.
So every column both versions return is compared, and those that moved are named. With no key to
match rows by, the rows themselves are compared too, so values that move between rows show even where
every sum stays the same.

### Add the effect to the timeline

```bash
konstruct verify --effect --timeline
```

This adds what each change to a metric's formula, or to the rows it is computed over, does on today's
data. It runs the change that the same commit made to one of the metric's columns or relations, or
to one upstream of them, before and after the commit. The release note ends with the difference:

```text
Lifetime value: the formula changed in b2034a5 (Linus); it was the sum of [amount]; it is now the sum of ([amount] times 2); approved in a commit by Grace on 2026-03-05 (0c203a7); on today's data: 20 rows in both; the sum of total rises from 8,729 to 17,458 (+100.0%); 20 values of total only before and 20 only after
```

### Options for the effect

| Option | Effect |
|--------|--------|
| `--since`, `--until` | The range of commits, as for `release-notes` or `timeline` |
| `--timeline` | Measure the timeline's metric changes, in place of the release notes' changes |
| `-m/--model` | Measure only these models |
| `--warehouse` | The warehouse to run on, as for `verify` |
| `--rows N` | The most rows copied from each table (default one million) |
| `--format` | As for `release-notes` or `timeline` |

### How it runs

It runs in `verify`'s engines and sandbox (see [How much to trust the lineage](verify.md)):

- Each version must be a single query that only reads.
- The tables either version reads are copied, up to `--rows` rows each. Where a copy reaches that
  limit, the result says it may be on a sample.
- Nothing is written to the warehouse.
- With no formula or row change in the range, no warehouse is opened.

A version is run only as it would be run. These are not run, and the result says why:

- a version whose dbt Jinja renders only with the dbt artefacts;
- a version whose SQL file has Jinja blocks;
- a version whose SQL still holds templating Konstruct could not render;
- a change whose relation is no longer in the graph, or whose SQL is not a single query that reads.

## How each commit is built

The timeline builds each commit's world as the ordinary build of that commit's own files, read from
git's objects without checking anything out, so a `.gitattributes` the commit sets cannot hide or
change a file.

- Nothing runs dbt, connects to a warehouse or runs a plugin.
- The project's `konstruct.toml` at that commit is read as an untrusted one is.
- dbt's artefacts (`target/manifest.json` and `catalog.json`) are not in git, so build the project
  first: each commit's manifest is made from the manifest as it is now.

### Models and macros

- A model's SQL is its file at the commit, rendered with the commit's own macros and with the values
  its `dbt_project.yml` gives `var()`. A change to a project macro or a var is a change to every model
  that uses it.
- Where the commit's `dbt_project.yml`, package files, YAML and macros are all today's, a model whose
  file, and the file of every model upstream of it, is today's keeps the SQL dbt compiled.
- The macros of installed packages (`dbt_packages/`) are not in git, so a model rendered from a
  commit's files goes without them, and a note names those models.
- A package's models keep the SQL dbt compiled today. A note names those that read an ephemeral model
  the commit changed.
- A model the commit holds in another folder than today keeps the configuration and relation dbt
  gives it today, and a note names it.

### Nodes, columns and YAML

- A source's table, schema and database come from the commit's YAML.
- A model, seed, snapshot or test whose file is gone is left out. A new model or seed file, or a new
  `{% snapshot %}` block, is a new node, with the dependencies its refs and sources name.
- Tests, documented columns, descriptions, constraints, configuration and sources come from that
  commit's YAML. A snapshot defined in YAML keeps today's SQL.
- A seed's columns are its CSV header at the commit.
- A model whose file at the commit differs from today's takes its columns from its SQL at that
  commit, and a note says so. The others keep the catalog's columns and types, which are today's, so
  a property's type is not compared.
- dbt's semantic layer metrics and exposures are read as they are now.

### What is not read

- A dbt project whose `dbt_project.yml` at the commit names a target or model directory outside the
  project is not read, and a note says so.
- The other repositories `konstruct.toml` lists are not read at each commit.
- Where a commit's world cannot be built, it is listed, and the next commit is compared with the last
  commit before it whose world could be.

What `konstruct verify` found of keys and relationships in today's data holds at every commit, and a
note says so. A change of trust between commits comes from the evidence a commit changed.

### The cache

Each commit's world is kept in your user cache directory, so a second run builds only new commits
and reuses the analyses of SQL it made before.

- The directory is `$XDG_CACHE_HOME/konstruct/timeline`, otherwise under `~/.cache`,
  `~/Library/Caches` or `%LOCALAPPDATA%`.
- A world is keyed by repository, commit, the project's directory, the versions of Konstruct,
  sqlglot and the installed plugins, and the dbt manifest and catalog it is made from. The key leaves
  out when dbt wrote them and the catalog's row counts, sizes and modification times, so a dbt run or
  a load of data that changes nothing else keeps them.
- The cache holds at most 512 MB, the worlds built longest ago going first. A world larger than 64 MB
  is not kept, and is built again when it is next needed.
- The cache is never in the repository. One that is a link, or that someone else can write, is not
  used. Nor is one for a work tree whose `.git` file no git directory names back (as
  `git init --separate-git-dir` leaves it).
- In CI (`CI` or `GITHUB_ACTIONS` set) there is no cache.

## From Python and agents

| Python | MCP tool | Gives |
|--------|----------|-------|
| `Project.release_notes` | `release_notes` | The release notes |
| `Project.effect` | `definition_effect` | The effect of the release notes' changes on today's data |
| `Project.timeline` | `timeline` | The timeline |
| `Project.timeline_effect` | | The effect of the timeline's changes on today's data |
| | `history` | One column's history |

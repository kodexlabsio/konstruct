# Command line

Every Konstruct command, grouped by what it is for, with a link to the guide page that explains
it. The [details](#command-details) below give each command's behaviour, and
[every command and option](#every-command-and-option) lists every option, generated from the
command line itself.

```bash
konstruct build                      # build konstruct-out/ from the repository
konstruct impact stg_payments.amount # everything downstream of a column
konstruct --help                     # the commands, by what they are for
konstruct gate --help                # one command's options, ending with examples
```

## Commands

### Set up and build

| Command | What it does | Guide |
|---------|--------------|-------|
| `konstruct build [path \| REPOSITORY] [-u]` | Build `konstruct-out/`: `graph.json`, `REPORT.md`, `graph.html`, `ontology.yml` and `BRIEF.md` | [Getting started](../getting-started.md) |
| `konstruct status` | What Konstruct finds here, and whether the graph is up to date | [Getting started](../getting-started.md) |
| `konstruct trust [path]` | After review, use the project's own connections and run its dbt | [Trusting a project's connections](configuration.md#trusting-a-projects-connections) |
| `konstruct init` | Write a commented `konstruct.toml` from what discovery found | [Configuration](configuration.md) |
| `konstruct open` | Open `graph.html` in a browser | [The graph viewer](../guide/viewer.md) |
| `konstruct serve [project]` | Serve the viewer and the HTTP API, reloading after each build | [HTTP API](http-api.md) |
| `konstruct export <format>` | The graph or the ontology in another tool's format | [Exporting](../guide/exporting.md) |
| `konstruct install` | Add the Konstruct skills and instructions to coding agents | [Coding agents and MCP](../guide/agents.md) |
| `konstruct hook post-edit` | Check a file a coding agent just edited, from its hook event | [Coding agents and MCP](../guide/agents.md) |
| `konstruct mcp` | Run the MCP server on stdio | [MCP server](mcp.md) |
| `konstruct plugins` | List installed plugins and whether each runs for this project | [Writing a Konstruct plugin](../guide/plugins.md) |

### Explore lineage

| Command | What it does | Guide |
|---------|--------------|-------|
| `konstruct impact <table.column>` | Everything downstream of a table, model or column, as a tree | [Getting started](../getting-started.md) |
| `konstruct trace <table.column>` | Everything upstream of a table, model or column, as a tree | [Getting started](../getting-started.md) |
| `konstruct path <a> <b>` | The shortest connection between two tables or columns | |
| `konstruct search <words>` | Find nodes by name or description, or by meaning with `-m` | [Search by meaning](../guide/search.md#search-by-meaning) |
| `konstruct describe <name>` | Columns, types, descriptions, tests and neighbours of one node | |
| `konstruct list [kind ...]` | Every node of the given kinds | |
| `konstruct query "<question>"` | Answer a free-text question from the graph | |
| `konstruct explain <table.column>` | How a column is calculated, composed down to its source columns | [Explaining a column](../guide/explain.md) |
| `konstruct history <table.column>` | When a column's formula changed, and who approved its terms | [Trace one column's formula](../guide/release-notes.md#trace-one-columns-formula) |

### Business meaning

| Command | What it does | Guide |
|---------|--------------|-------|
| `konstruct define <term>` | What a business term means, who owns it and which columns hold it | [Business definitions](../guide/definitions.md) |
| `konstruct ontology` | The entities, measures and relationships derived from the data stack | [The ontology](../guide/ontology.md) |
| `konstruct entity <name>` | One business entity: its key, properties, relationships and metrics | [Entities, metrics and relationships](../guide/ontology.md#entities-metrics-and-relationships) |
| `konstruct metric [name]` | Business metrics, defined and proposed, with formula, grain and confidence | [The ontology](../guide/ontology.md) |
| `konstruct relate <from> <to>` | How two entities connect, and the joins that follow | [The ontology](../guide/ontology.md) |
| `konstruct brief <question>` | What a question needs: its terms, tables, column meanings and joins | [Coding agents and MCP](../guide/agents.md) |
| `konstruct compile-metric <metric>` | A metric by entities and properties, compiled to SQL that joins safely, unrun | [Compiling metric queries](../guide/metric-queries.md) |
| `konstruct joins` | The joins the data supports | [Joins found in the data](../guide/joins.md) |
| `konstruct benchmark [metric]` | Each metric against how public dbt projects define it | [Benchmarking a metric](../guide/benchmark.md) |
| `konstruct conflicts` | Columns that compute the same business idea in different ways | [Finding conflicting definitions](../guide/conflicts.md) |
| `konstruct conform [path...]` | Check semantic views, metric views and Ossie models against the code | [Checking semantic layers](../guide/conform.md) |
| `konstruct check-sql <file>` | Check SQL against the project's definitions, keys and relationships, without running it | [Checking SQL against the project](../guide/check-sql.md) |
| `konstruct redefine <term>` | Change what a term means once, and rewrite every tool that computes it | [Redefining a term](../guide/redefine.md) |

### Sensitive data

| Command | What it does | Guide |
|---------|--------------|-------|
| `konstruct sensitivity [name]` | Where sensitive data is, where the lineage takes it and which transforms stop it | [Sensitive data and erasure](../guide/sensitivity.md) |
| `konstruct erasure <key>` | Every relation that holds one person's rows, for an erasure request | [Sensitive data and erasure](../guide/sensitivity.md) |

### Review changes

| Command | What it does | Guide |
|---------|--------------|-------|
| `konstruct diff [--base REF]` | What a change does, column by column, compared with a base commit | [Review a change](../guide/reviewing-changes.md) |
| `konstruct review [PULL_REQUEST] [--base REF]` | What a change does to the meaning of the business's numbers | [Review what a change means](../guide/reviewing-changes.md#review-what-a-change-means) |
| `konstruct gate [--base REF]` | The check a change must pass before it is proposed | [Check a change before you propose it](../guide/reviewing-changes.md#check-a-change-before-you-propose-it) |
| `konstruct release-notes` | The changes to formulas, filters and terms in a range of commits | [History of formulas and metrics](../guide/release-notes.md) |
| `konstruct timeline` | How the business's meaning changed, commit by commit | [Follow the business model commit by commit](../guide/release-notes.md#follow-the-business-model-commit-by-commit) |
| `konstruct lock [name ...]` | Pin what each upstream column the project reads means, in `konstruct.lock` | [Pinning what you read](../guide/reviewing-changes.md#pinning-what-you-read) |
| `konstruct contract check FILE` | Test the claims of an ODCS data contract against the graph | [Data contracts](../guide/exporting.md#data-contracts) |

### Run on the data

| Command | What it does | Guide |
|---------|--------------|-------|
| `konstruct verify` | Test the column lineage against the data by perturbing inputs | [Check the lineage against the data](../guide/verify.md) |
| `konstruct whymoved METRIC --from PERIOD --to PERIOD` | Why a metric moved between two periods | [Why a metric moved](../guide/whymoved.md) |
| `konstruct twin` | A synthetic copy of the raw data the project reads | [Synthetic twins and simulated decisions](../guide/twin.md) |
| `konstruct simulate` | Run a business decision through the project's models, on synthetic twins | [Simulate a decision](../guide/twin.md#simulate-a-decision) |
| `konstruct heal` | Rewrite the SQL that reads a source whose shape changed, and prove no number moved | [Heal after a source changes shape](../guide/heal.md) |

### Claude

| Command | What it does | Guide |
|---------|--------------|-------|
| `konstruct ask <question>` | Answer a question about the data with Claude, every number computed by Konstruct | [`konstruct ask`: questions answered by Claude](../guide/ask.md) |
| `konstruct agent <task>` | Make a change with Claude in a copy of the project, kept only if Konstruct verifies it | [`konstruct agent`: changes made by Claude](../guide/agent.md) |
| `konstruct crew ask <question>` | Run a team of Claude agents on a question, every claim audited | [`konstruct crew`: a team of Claude agents](../guide/crew.md) |
| `konstruct crew watch` | Wake the crew on what changed since its last look | [`konstruct crew`: a team of Claude agents](../guide/crew.md) |
| `konstruct crew memory [text]` | The crew's memory, compared with the graph | [`konstruct crew`: a team of Claude agents](../guide/crew.md) |

### Proofs, receipts and handshakes

| Command | What it does | Guide |
|---------|--------------|-------|
| `konstruct prove METRIC [--where col=value] [--as-of DATE]` | Prove that a metric was computed by its formula over specific rows | [Prove a metric to an auditor](../guide/proofs.md) |
| `konstruct audit PROOF` | Check a proof of a metric, without the warehouse | [Prove a metric to an auditor](../guide/proofs.md) |
| `konstruct assure run`, `confirm`, `verify` | An audit of financial statement lines, and anyone's check of it without the data | [Audit financial statements](../guide/assure.md) |
| `konstruct diligence pack`, `open`, `verify`, `match` | A pack of KPIs proven from the company's code, and the counterparty's check of it | [Diligence packs](../guide/diligence.md) |
| `konstruct receipts issue <name> ...` | Record what an answer rests on, and check later whether it still holds | [Answer receipts](../guide/receipts.md) |
| `konstruct handshake start`, `answer`, `finish` | Learn how many customers two organisations share, without either showing a list | [Private data handshake](../guide/handshake.md) |
| `konstruct pledge check`, `offer`, `answer`, `finish`, `verify` | Learn whether two lenders hold the same collateral, and how much each advanced, without either showing its schedule | [Collateral pledge check](../guide/pledge.md) |
| `konstruct attest build`, `verify`, `sample` | A signed ledger of a period's agent runs, anyone's check of it, and a sample that opens the numbers of the runs drawn | [`konstruct attest`: a signed ledger of agent runs](../guide/attest.md) |

## Naming tables and columns

- Name a table or column as `orders`, `main.orders`, `orders.amount` or
  `jaffle_shop.main.orders.amount`.
- Name a dbt source as `ecom.raw_orders`, and a task as `dag_id.task_id`.
- Any node can also be named by its dbt unique id.
- When nothing matches, Konstruct suggests the three closest names, by the words they share or, for
  a misspelling, by spelling, with a search to try.
- When a name is ambiguous, Konstruct lists the candidates.

## Options every command takes

| Option | Effect |
|--------|--------|
| `-C DIR` | Work on another directory. It goes before or after the command name |
| `--no-plugins` | Run no plugin, whatever `konstruct.toml` enables |
| `--trust-config` | Trust the project for this command, as `KONSTRUCT_TRUST_CONFIG=1` does |
| `--no-color` | Turn colour off and keep the layout |
| `-q`, `-v` | Hide the progress spinner, or print the stages as lines |

Query commands also take these:

| Option | Effect |
|--------|--------|
| `--refresh` | Update the graph first |
| `--json` | Structured output |
| `--graph FILE` | Read a specific graph |

How query commands find a graph:

- They find `konstruct-out` in any parent directory.
- They build the graph if there is none.
- In a directory with nothing to build (no `konstruct.toml` and no input Konstruct discovers), they
  read the graph that `build OWNER/REPO` wrote into its `konstruct-out/`. A warning names the
  repository and when it was built. When there are several, they exit 2 and list the `--graph` of
  each.
- They warn when inputs changed since the last build.

## Exit statuses

| Status | When |
|--------|------|
| 0 | Success |
| 1 | An error. Also when `gate`, `check-sql`, `conform`, `lock --check` or `contract check` fails, `compile-metric` refuses a query, the answer of `ask` or the change of `agent` is not verified, or `crew ask` stops before a briefing or strikes a claim of it |
| 2 | A usage error. Also when `ask`, `agent` or `crew` lacks the Anthropic SDK or credentials |
| 3 | `path` or `relate` finds no connection, or `define`, `entity`, `metric`, `relate` or `compile-metric` finds nothing by that name |

Some commands add their own statuses; the [details](#command-details) give them.

## Output

Every result starts with a line naming what it is about and a one-line summary, then sections of
aligned tables. `impact` and `trace` draw a tree whose edges say how each value is derived.

| Where the output goes | What it looks like |
|-----------------------|--------------------|
| A terminal | Box-drawing connectors and colour: bold headings, the subject in cyan, green, yellow and red for state, faint text for what is secondary, and SQL keywords and literals picked out. Only the sixteen standard ANSI colours are used, so the terminal's theme keeps them readable on a light or dark background. Tables fit the window: less important columns are left out first, then long values are cut with an ellipsis. Summaries and formulas wrap |
| A pipe or a file, or `TERM=dumb` | Plain ASCII text with no escape codes, no truncation and no wrapping, one record per line, so it is stable for `grep`, diffs and coding agents. It is the same text as `str(result)` in Python |
| `--json` | The result's data, unchanged by where it goes |

- `NO_COLOR` or `--no-color` turns colour off and keeps the layout. `FORCE_COLOR` turns it on in a
  pipe.
- While a build, an update, `verify`, `diff` or `gate` runs, a spinner on stderr shows the stage and
  how many models have been analysed. It appears only on a terminal, never in CI (where `CI` is set)
  or with `-q`. `-v` prints the stages as lines instead.
- Progress, warnings and errors go to stderr, so stdout holds only the result.
- An error says what went wrong on its first line, then why, the names it may have meant, and a
  command to try.

## Command details

### build

`konstruct build [path | REPOSITORY] [-u]` writes `konstruct-out/`: `graph.json`, `REPORT.md`,
`graph.html`, `ontology.yml` and `BRIEF.md`. A build writes nothing outside its output directory.

| Option | Effect |
|--------|--------|
| `-u`, `--update` | Reuse cached analyses of anything unchanged, keyed by file hashes, compiled SQL, manifest checksums and the upstream columns each model sees |
| `--no-dbt` | Never run dbt |
| `--no-warehouse` | Connect to no warehouse |
| `--no-packages` | Fetch no dbt packages for a project without a manifest or `dbt_packages/`. A repository on GitHub and `[dbt] fetch_packages` fetch them (see [dbt packages](../guide/inputs-dbt.md#dbt-packages)) |
| `--vars YAML` | dbt vars, as YAML or JSON as `dbt build --vars` takes them, such as `'{claims_enabled: true}'` (see below) |
| `--dialect` | The SQL dialect, over the one the dbt manifest, the warehouse, the dbt profile or the repository's files name (see below) |
| `--out` | The output directory |
| `--json` | A machine-readable summary, with the dialect under `dialect` and the findings under `findings` |
| `--strict` | Exit 1 on warnings |

`--vars`:

- sets what `var()` gives in the models Konstruct renders, and whether a model's `enabled` setting
  enables it, over `[dbt] vars` and the vars in `dbt_project.yml`;
- is passed to dbt when Konstruct runs it;
- is recorded in graph.json as `meta.dbt_vars`, and used again for each commit `review`, `diff`,
  `gate` and `timeline` read.
- A later build without it, such as a query command's `--refresh`, reads the project without the
  vars. Set `[dbt] vars` for vars every build should use (see
  [dbt vars](configuration.md#dbt-vars)).

`--dialect`:

- Where no profile names an adapter, the models are rendered for that dialect's adapter too, so
  `target.type` and `adapter.dispatch` see it.
- The summary says which dialect was used and why.

The summary ends with up to six findings, each one line with the command that shows more:

- Up to three conflicts between columns the project's own terms bind to one term. A conflict can
  also be between a bound column and another, bound to no term of its own, that is named like the
  term or a synonym and is a likely measure conflict with it. Each has a sentence that explains the
  difference, and how the two differ on the data once `verify --conflicts` has run them.
- An approved term the code no longer matches (none when a dbt project was found but not read).
- A claim the data contradicted when `verify` last ran, or that the lineage is unchecked, where
  there is data.
- The project's own column (not a dbt package's) whose change reaches the most exposures.

**Build a public repository on GitHub.** Give `https://github.com/OWNER/REPO` or `OWNER/REPO`,
either with `@REF` for a branch, tag or commit (a directory of that name comes first). See
[Build a public repository from GitHub](../guide/building.md#build-a-public-repository-from-github).

- Konstruct builds its dbt project from a temporary clone that holds only that project's files, into
  `konstruct-out/OWNER-REPO` (or `--out`). You need no clone of your own, and nothing from the
  repository runs.
- `--project-dir DIR` picks the dbt project.
- `--max-size MB` (default 500) bounds the clone, and `--timeout SECONDS` (default 600) the fetch and
  the build together.
- The dbt packages the project names are fetched, unless it has `dbt_packages/` or `--no-packages` is
  given.
- The commands of the findings name the graph with `--graph`.
- With `--json`, `root` is the project's tree at the commit on GitHub, and `repository` names the
  repository, ref, commit and project.

### status

`konstruct status` shows what Konstruct finds:

- the configuration;
- dbt projects and whether their artefacts are current;
- warehouses, DAG, Dagster, PySpark, SQL, LookML and TMDL files, definitions files, vocabularies and
  Ossie models;
- the inputs of each other repository listed in `repositories`;
- the ontology packs, loader lineage and usage the last build read;
- whether the project's own connections are trusted;
- whether the graph is out of date, and which inputs changed;
- with no graph, the repositories built from GitHub into `konstruct-out/` (under
  `graph.repositories` in its `--json`), and which of them the query commands read;
- where the skills are installed;
- each installed plugin, with whether the project enables it.

### trust

`konstruct trust [path]` trusts the project, after you review it. Its own warehouse connections and
paths outside it in `konstruct.toml` and `profiles.yml` are then used, and dbt is run in it, until
those settings change (see
[Trusting a project's connections](configuration.md#trusting-a-projects-connections)).

- Until then, a build skips those connections, refuses those paths and never runs dbt.
- It prints the files covered, the environment variables they read, and the dbt projects it runs dbt
  in.
- `--revoke` removes the record. `--json` gives structured output.

### init

`konstruct init` writes a commented `konstruct.toml` from what discovery found. `--stdout` prints it
instead.

### impact

`konstruct impact <table.column>` draws everything downstream as a tree, from the column, or for a
table, from the table through the tables it feeds.

- It lists derived columns, relations, models that join, filter or group on it, tests, exposures, the
  DAG tasks that run them, and the business entities it touches.
- The relations it counts include those that join or filter on it, whether or not they also derive a
  column from it. The text says how many read the column in a join or filter, and the Relations
  section lists every relation counted.
- `--json` lists the joining and filtering relations under `joins_and_filters`, and the others under
  `relations`.
- `--depth N` stops after N hops.

### trace

`konstruct trace <table.column>` draws everything upstream as a tree. Each step is marked `direct`
(passed through or renamed) or `transformed`. It lists the business entities involved, its own
included.

### path, describe and list

- `konstruct path <a> <b>` gives the shortest connection between two tables or columns.
- `konstruct describe <name>` gives the columns, types, descriptions, tests and neighbours of one
  node.
  - For a text column with few distinct values, when `[categories] columns` lists it, it gives those
    values and how often each occurs.
  - For a task, it gives what the task runs and its neighbours in the DAG.
- `konstruct list [kind ...]` lists every node of the given kinds (`models`, `tables`, `sources`,
  `tasks`, ...). The default is all relations.

### search

`konstruct search <words>` finds nodes by name or description.

- `--kind model` limits the results to one kind.
- `-m`, `--meaning` also finds them by meaning, through synonyms, abbreviations, formulas and lineage
  (see [Search by meaning](../guide/search.md#search-by-meaning)).

### query

`konstruct query "<question>"` ranks nodes by the words of a free-text question, and returns them
with their connections, plus impact or lineage when the question asks for it. There is no language
model in this command; the agent reads the result.

### explain

`konstruct explain <table.column>` shows how a column is calculated (see
[Explaining a column](../guide/explain.md)):

- its expression as SQL, with CTEs and aliases inlined;
- the same formula composed down to source columns;
- step by step, each column on the way, with the joins, filters and grouping that shape its rows;
- the business terms defined on the column, each holding it or reading it.
- For a column with no expression, it says why, with the build's warning when the SQL that builds it
  could not be followed.
- `--english` also words the formula, its joins, filters and grouping, its grain and its terms in
  plain English (see [In plain English](../guide/explain.md#in-plain-english)).

### history

`konstruct history <table.column>` shows when the column's formula changed in git history (see
[Trace one column's formula](../guide/release-notes.md#trace-one-columns-formula)), with each
commit's author, date and subject.

- It lists every change to the status, approval date, owner or definition of the business terms bound
  to the column.
- It says whether a term was approved after the latest formula change.
- `-n`, `--limit N` sets the commits read per file (default 50). `--json` gives structured output.

### define

`konstruct define <term>` shows what a business term means: its definition, owner, status, grain,
required filters and the columns that hold it.

- For a term declared elsewhere (dbt's semantic layer), it says where the term comes from, and its
  formula.
- It takes a term, a synonym or a column. For a column it lists the terms that define it.
- Exit status 3 when no term matches.

### ontology, entity and metric

- `konstruct ontology` lists the entities, measures and relationships derived from the data stack,
  each with its confidence, and any broken rules (see [The ontology](../guide/ontology.md)).
  `--format yaml` gives YAML. `--strict` exits 1 when a rule is broken.
- `konstruct entity <name>` shows one business entity: its key and the relations holding it, its
  properties, the relationships it takes part in and the metrics whose grain it is, each with its
  confidence and evidence. Exit status 3 when no entity has that name.
- `konstruct metric [name]` lists every business metric, or those a name, a synonym or a column
  finds.
  - It covers the measures the ontology holds, those dbt's semantic layer, Looker and Power BI
    define, and the metrics Konstruct proposes from the code.
  - Each has its definition, formula, grain, filters, owner, status and confidence.
  - `-n`, `--limit N` limits the list. Exit status 3 when the name finds no metric.

### relate

`konstruct relate <from> <to>` shows how two entities connect: one row that holds both, or the
relationships on the way.

- It gives the cardinality, weakest confidence and check of the path, and the SQL joins that follow
  it.
- A table no entity holds joins over declared foreign keys.
- Exit status 3 when no relationship connects them, or either name is no entity or table.

### brief

`konstruct brief <question>` gives what one question needs, in one call:

- the business terms it names (by name, synonym or acronym) or means, each with what it is built
  from and its formula;
- the tables and columns that hold them, with what each column means, the values of label columns,
  and declared foreign keys;
- the joins between the tables.
- `--hide TERM ...` leaves terms out, and what they say through their columns.
- `--json` gives structured output. Exit status 3 when a term to hide is unknown.

### compile-metric

`konstruct compile-metric <metric>` compiles a metric by entities, properties and time grains to SQL,
without running it (see [Compiling metric queries](../guide/metric-queries.md)).

| Option | Effect |
|--------|--------|
| `--by PROP` | Group by an entity, `entity.property`, a property, or a grain such as `month` or `order_date:month`. Repeatable |
| `--where EXPR` | A condition on properties. Repeatable |
| `--since DATE`, `--until DATE` | The period |
| `--time PROP` | The property that dates the rows |
| `--dialect NAME` | The SQL dialect to write |
| `--format text\|sql\|json` | The output format (`--json` for short) |

- It joins only along relationships the project shows many-to-one or one-to-one, onto keys shown
  unique.
- It adds the metric's required filters, and lists the facts it rests on with their confidence.
- Exit status 1 when the query is refused, with the reason and the link whose join would repeat
  rows. Exit status 3 when the name finds no metric.

### joins

`konstruct joins` finds the joins the data supports (see
[Joins found in the data](../guide/joins.md)).

- It reads column values read-only from the DuckDB file or Postgres database the build read, and the
  CSV seeds it lacks.
- It proposes each column whose distinct values a unique key holds, with containment and its 95%
  interval, cardinality, confidence, and whether the graph has it.
- Options: `--warehouse`, `--rows`, `--timeout`, `--budget`, `--min-containment`, `--min-confidence`,
  `--sketch-size`, `--no-names`, `--status` and `-n`.

### benchmark

`konstruct benchmark [metric]` compares each metric, or the one named, with how the public dbt
projects in the [definition atlas](../guide/benchmark.md) define the same metric.

- It gives the variants and the share of projects using each, and which one yours is.
- It says how yours differs from the most common one: a filter added or missing, another
  denominator, distinct or non-distinct counting, NULL handling, grain, joins.
- It lists the nearest public projects, with links and licences.
- `--atlas FILE` reads another atlas. Exit status 3 when the metric asked for has no concept in the
  atlas.

### conflicts

`konstruct conflicts` finds columns that compute the same business idea in different ways (see
[Finding conflicting definitions](../guide/conflicts.md)).

- Each pair shows the sources, filters, joins and aggregations that differ, and the file each is in.
  The pairs most likely to be two definitions come first.
- By default it lists the likely conflicts: two amounts likely to be two definitions of one number
  (check each), each with a sentence that explains the difference.
- `--all` also lists the other measure conflicts, the segments, the pairs that are one measure at
  another grain, and those that share only a name.
- It writes `CONFLICTS.md` and `conflicts.json`: every pair, by downstream weight, with its `kind`,
  `confident` and `rank`.

| Option | Effect |
|--------|--------|
| `--format markdown` | Markdown output |
| `--fail-on-conflict` | Exit 1 on any pair, the pairs `--all` adds included |
| `--fail-on-measure-conflict` | Exit 1 on a measure conflict, confident or not |
| `-n N` | How many pairs to show |

### conform

`konstruct conform [path...]` checks Snowflake semantic views, Databricks metric views and Apache
Ossie models against what the code computes (see [Checking semantic layers](../guide/conform.md)).

- It gives a verdict for every metric (`conforms`, `differs`, `unbound`, `unparsed`), key,
  relationship and column.
- Paths are files or folders of `.sql`, `.yaml` and `.yml` files.
- `--warehouse` also reads the layers the project's Snowflake and Databricks connections serve, by
  metadata statements only. The project must be trusted.
- `--view NAME` (repeatable) reads only those views.
- Without `--warehouse`, it writes `conform.json` beside the graph, and `gate` holds the files to it.
- Exit status 1 when a finding is an error.

### check-sql

`konstruct check-sql <file>` checks SQL against the project's definitions, keys and relationships,
without running it (see
[Checking SQL against the project](../guide/check-sql.md)). It finds:

- a measure that leaves out a filter its definition requires, or computes it differently;
- a measure named for a term that reads only other terms' columns;
- a result in cents of a column the project reads in whole units;
- a column of a retired term;
- a sum, count or average over a join that repeats its rows;
- mixed grains, and joins off a relationship;
- relations and columns the project does not have.

Each finding has its fix and evidence, and the corrected SQL is given where a fix changes nothing
else.

- `-` reads standard input.
- `--format text|markdown|json` sets the output (`--json` for short).
- Exit status 1 when the query breaks an approved definition or a statement could not be analysed.
  `--strict` also exits 1 on a warning.

**Shadow metrics.** With `--history`, it checks the query history of the configured Snowflake,
BigQuery and Databricks warehouses for shadow metrics instead (see
[Shadow metrics](../guide/usage.md#shadow-metrics)).

- `--days N` sets the history read, and `-n`, `--limit N` the distinct queries (default 5000).
- `--pseudonymise` hides who ran each query.
- `--strict` exits 1 on a shadow metric of an approved term.

### redefine

`konstruct redefine <term>` changes what a business term means once, and rewrites every tool that
computes it (see [Redefining a term](../guide/redefine.md)).

- `--where CONDITION` gives the term's new filter, or `--formula EXPRESSION` its new formula. Give one
  of the two.
- It finds the term's implementations by the formula identity test among the columns of SQL, dbt
  models and Airflow DAGs, and the measures of LookML and Power BI.
- It plans a text edit for each, at the span of its condition or expression. A Power BI measure is
  reported, not edited.
- It proves each rewrite by building the project before and after in a temporary copy.

It prints the certificate:

- what was found, what was rewritten and where, and the proof of each;
- the columns and exposures that move;
- what was found but cannot be rewritten exactly, with its file and line;
- what was searched, what was found and not read, and what is not searched.

Writing the change:

- `--patch FILE` writes the unified diff when the certificate is proved.
- `--apply` writes the files. It is refused when the certificate is not proved, on a git tree with
  uncommitted changes, for a file git does not track or that is a link, and for a file changed since
  the plan.
- Nothing is written otherwise. `--json` adds the diff.
- Exit status 1 when the certificate is not proved or nothing was rewritten.

### sensitivity

`konstruct sensitivity [name]` shows where sensitive data is, where the column lineage takes it and
which transforms stop it (see [Sensitive data and erasure](../guide/sensitivity.md)). For each
sensitive column it gives:

- what marks it (a business term's `sensitivity`, a warehouse tag or a masking policy), or the marked
  columns it comes from;
- whether its model is marked to hold it, and the exposures that show it;
- the reads stopped by a sanitiser, or by an aggregate over groups the SQL requires to hold at least
  *k* distinct keys. A hashed column stays sensitive, as pseudonymised;
- the columns that only join or filter;
- tables that copy a masked column in clear, and relations whose lineage is not known.

With a table or column, it shows only what concerns it, with the path for one column. `--strict`
exits 1 when sensitive data reaches a built model or exposure not marked to hold it, or a table
copies a masked column in clear.

### erasure

`konstruct erasure <key>` shows where one person's data ends up, from a key column, an entity
(`customer`) or a table.

- It lists every relation holding the person's rows through copies, hashed copies, foreign keys,
  joins, copies of their personal data, and the rows the person owns.
- Each relation has the columns holding the key, its sensitive columns, and the action it needs:
  `delete`, `rebuild`, `full refresh`, or `none` for a view.
- It lists the exposures that show the data.
- `--levels N` sets the steps of owned rows (default 3).

### diff

`konstruct diff [--base REF]` shows what the working tree, or `--head REF`, changes compared with the
base. The default base is the merge base with main.

- Either side can be a date, such as `--base 2026-10-01` or `--base "2026-10-01 14:30"`, for the last
  commit on the current branch before it. A date alone means its start, in local time.
- It lists columns added, removed or changed with their expressions before and after, changed join
  and filter conditions, breaking changes, DAG changes, and dbt tests, sources and exposures added or
  removed in YAML.
- It gives the downstream impact of each, and a column-aware `dbt build --select` that rebuilds only
  what the change affects.

| Option | Effect |
|--------|--------|
| `--format markdown` | Output for a pull request comment |
| `--json` | Structured output, as `--format json` |
| `--fail-on-breaking` | For CI: exit 1 on a breaking change, or on a changed model something reads that the head no longer lets it read, or a new one it cannot read. A model unread at the base as well is named, not failed on |
| `--dialect NAME` | Build the graph in that dialect first, as `build --dialect` does (see below) |

Dialects:

- With `--dialect`, both sides are rendered for its adapter and read in it. That build writes
  `konstruct-out/graph.json`, whose `meta.dialect_source` is then `option`, as later commands read
  it.
- Without it, both sides are read as the graph was built: in its dialect. Each project without a
  profile is rendered for the adapter its build took from the repository's files at the head
  (`meta.dialect_inferred`). The base's files are not read for it again.

### review

`konstruct review [PULL_REQUEST] [--base REF]` shows what a change does to the meaning of the
business's numbers (see [Review what a change means](../guide/reviewing-changes.md#review-what-a-change-means)).
The change runs from the base (by default the merge base with main) to the working tree, read at
HEAD, or to `--head REF`.

It lists each metric or business term whose composed formula, rows, required filters, definition,
grain, columns, unit or currency changed, ranked by consequence:

- The numbers the project declares (a business term, a definition, a semantic-layer metric, or a
  number a dashboard reads) come first. Those Konstruct proposes from the SQL come after them,
  collapsed.
- Each has the change in plain English and as SQL, its approved definition and whether the change
  departs from it, the exposures that read it, and where its data effect would be measured.
- The column-level `diff` and its breaking changes come with it.
- It runs no SQL. `verify --effect --base REF` adds the data effect.

| Option | Effect |
|--------|--------|
| `--format text\|markdown\|json` | The output. Markdown is the pull request comment, one line when nothing changes meaning |
| `--json` | Structured output |
| `--json-file FILE` | Also write the JSON to a file |
| `--comment FILE` | Also write the comment the GitHub Action posts (see below) |
| `--vars YAML` | Build the graph with those dbt vars first, as `build --vars` does, and read both sides with them |
| `--dialect NAME` | Build in that dialect, as `build --dialect` does, for a pull request too |
| `--no-dbt`, `--no-warehouse` | Never run dbt, or connect to no warehouse, in that build, or in the build of a project with no graph yet |

- The comment is within 10,000 characters, cut at a line outside any fenced block. With
  `--gate FILE` (the gate's `--json-file`), the gate follows it when it failed or there is something
  to review. When the comment is cut, it links to `--summary-url URL`.
- For a local change, `--vars` and `--dialect` both write `konstruct-out/graph.json`, which later
  commands read.
- Without `--dialect`, both sides are read in the graph's dialect, and each project without a
  profile for the adapter the build took from the repository's files at the head.

**Review a public pull request on GitHub.** Give `https://github.com/OWNER/REPO/pull/N` or
`OWNER/REPO#N` (see [Review a public pull request](../guide/reviewing-changes.md#review-a-public-pull-request)).

- Konstruct reviews it in a temporary clone that holds only its dbt project's files. You need no
  clone of your own, and nothing from the repository runs.
- `--project-dir DIR` picks the dbt project.
- `--max-size MB` (default 500) bounds the clone, and `--timeout SECONDS` (default 600) the fetch and
  the review together.
- The head is built, and both sides of each changed model rendered, with the dbt packages its project
  names, unless `--no-packages` is given.
- A pull request is built without dbt and without a warehouse.

### gate

`konstruct gate [--base REF]` is the check a change must pass before it is proposed (see
[Check a change before you propose it](../guide/reviewing-changes.md#check-a-change-before-you-propose-it)). It brings the graph up to date with the working tree
and fails (exit 1) on:

- a removed column something still reads;
- an approved term whose meaning changes, in `definitions.yml` or through a column it names or one
  upstream of it;
- a changed column that computes a business idea differently from an existing one;
- a data law recorded in `laws.json` that held on all the data and no longer follows from the SQL;
- a changed column that a repository in `repositories` pins in its `konstruct.lock`;
- sensitive data the change moves into a model or exposure not marked to hold it, a masked column it
  copies in clear, or a sensitivity mark it takes away;
- the findings of the checks plugins add.

Each finding says how to fix it. The gate also says where the data laws it judged against came from.

| Option | Effect |
|--------|--------|
| `--no-update` | Use the graph as it is |
| `--no-dbt`, `--no-warehouse`, `--vars YAML` | As for `build`, for the update. The base is built with the same vars |
| `--measure-conflicts-only` | Fail on a measure conflict alone, and not on every pair `konstruct conflicts --all` lists |
| `--only-new` | Fail only on what the change brings (see below) |
| `--name-only-listed` | List a conflicting pair of columns that share only a name (JSON `name_only`) without failing on it (see below) |
| `--format text\|markdown\|json` | The output (`--json` for short) |
| `--json-file` | Also write the JSON to a file |

- With `--only-new`, a conflicting definition the base has as well is listed as not counted. It is
  the same when it is between the same two columns, with the same idea and differences. A model the
  change renames keeps its columns.
- With `--name-only-listed`, two sums or averages of amounts of one name still fail the gate. Bind
  each column to its own term in `definitions.yml` to tell two such numbers apart, or one term to say
  they are one.
- A pair both of whose columns the change alters is one finding.

### release-notes

`konstruct release-notes` lists the changes to formulas, filters and business terms in a range of
commits (see [History of formulas and metrics](../guide/release-notes.md)).

- Each changed column and relation has its formula or conditions before and after, in SQL and plain
  English, the commit, and what it affects downstream.
- It says whether the business terms were approved after the change.
- `--since REF` is a commit, tag or date (default the latest tag), and `--until REF` the end.
- `-n`, `--limit N`, `--format text|markdown|json` and `--json` shape the output.

### timeline

`konstruct timeline` shows how the business's meaning changed, commit by commit (see
[Follow the business model commit by commit](../guide/release-notes.md#follow-the-business-model-commit-by-commit)). For each commit it gives, in plain English:

- the entities, relationships, properties and metrics it added, removed, renamed or changed;
- a metric's composed formula, the rows it is computed over and its required filters, and trust;
- each definition's status, owner and approval date;
- the commit's author, co-authors and date;
- a release note for each metric change.

How it runs:

- Each commit's world is built from its own files, without running dbt or connecting to a warehouse,
  and kept in the user's cache.
- `--since REF` is a commit, tag or date (default the whole history), and `--until REF` the end.
- `--file PATH` (repeatable) reads only the commits that changed those files.
- `-n`, `--limit N` (default 50), `--format text|markdown|json` and `--json` shape the output.

### lock

`konstruct lock [name ...]` pins what each upstream column the project reads means, in
`konstruct.lock` (see [Pinning what you read](../guide/reviewing-changes.md#pinning-what-you-read)).

- Each pin holds the column's formula composed down to source columns, the row conditions on the
  way, its sources, its type and its business terms.
- The lockfile is written at the root the graph was built from. `lock` refuses when that directory is
  gone, as the temporary clone of a
  [repository built from GitHub](../guide/building.md#build-a-public-repository-from-github) is.
- Names limit it to those columns, relations, exposures or terms.
- A pinned column keeps its pin until `--update` accepts every change, or `--update COLUMN ...` the
  changes to those columns.
- `--check` compares the lockfile with the build instead, and exits 1 when a pinned column changed.
  It shows each change, who made it, and the commands to accept it or keep the locked meaning.
- `--no-history` reads no git history. `--format markdown` suits a pull request comment.
- `--no-write` and `--json` are also available.

### contract check

`konstruct contract check FILE` tests the claims of an ODCS data contract against the graph (see
[Data contracts](../guide/exporting.md#data-contracts)). The file holds one YAML document or several;
`-` reads standard input.

- It checks each column, its type, the keys, the columns that never hold a null, the relationships
  and the measures the contract claims.
- A claim is `contradicted` when the graph holds the opposite, and `unsupported` when nothing in it
  says so.
- Konstruct runs no quality rule, so each is listed.
- Exit status 1 when a claim is contradicted, or with `--strict` when any finding remains. `--json`
  gives structured output.

### verify

`konstruct verify` tests the column lineage against the data by perturbation (see
[Check the lineage against the data](../guide/verify.md)). It runs in a DuckDB file, a Postgres database,
or a sample of Snowflake, BigQuery, Databricks or Trino (`--warehouse snowflake`).

- It writes `VERIFY.md` and `verify.json`, and marks confirmed edges in the graph.
- On DuckDB and Postgres it also checks the ontology's keys and relationships over whole tables (see
  [Keys and relationships](../guide/verify.md#keys-and-relationships)). `--no-ontology` leaves that
  out.
- Options: `--seed`, `--rows`, `--model`, `--strict`.

`verify` has several modes, each chosen by an option:

| Mode | What it does | Its options | Guide |
|------|--------------|-------------|-------|
| `--mutate` | Mutation tests each dbt model's data and unit tests. Writes `MUTATION.md` and `mutation.json` | `--max-mutants N`, `--operators LIST`, `--no-suggest`, `--markdown FILE` | [Mutation testing](../guide/verify.md#mutation-testing) |
| `--why COLUMN --where col=value` | Lists the source rows behind one value, each with its share, and the related rows a filter or join left out | `-n`, `--limit N`, `--json` | [The rows behind a value](../guide/verify.md#the-rows-behind-a-value) |
| `--effect` | Runs each changed model as it was before and after each commit on the same data, and prints the release notes with the difference | `--since REF` (default the latest tag), `--until REF`, `--format text\|markdown\|json`, `--json-file FILE` | [The effect on today's data](../guide/release-notes.md#the-effect-on-todays-data) |
| `--effect --base REF` | Reviews the change from `REF` to the working tree as `review` does, and runs each change of meaning at both on the same data | `--warehouse`, `--seeds`, `--synthesise`, `--comment`, `--gate`, `--summary-url` | [The effect of a pull request](../guide/verify.md#the-effect-of-a-pull-request) |
| `--conflicts` | Runs both columns of each measure conflict on the same rows, and reports how they differ. Writes `conflict_data.json` | `--all`, `-n`, `--limit N` (default 50 pairs), `-m`, `--model`, `--rows N`, `--strict` | [Conflicts on the data](../guide/verify.md#conflicts-on-the-data) |
| `--laws` | Proposes the conservation, count and additivity laws each model's SQL implies, and checks them against the data. Writes `laws.json`, which the gate reads | `--propose`, `--tolerance X`, `--rows N`, `--strict` | [Data laws](../guide/verify.md#data-laws) |

Mode details:

- `--why` shows sensitive values, and the shares of a value computed from one masked.
- `--effect --base REF` runs on `--warehouse`, or with `--seeds` on a DuckDB made from the project's
  dbt seeds. With `--synthesise` it reads no data: it proves each column of each changed model
  unchanged, or finds the smallest source rows on which the base and the head differ (see
  [The smallest data that shows a change](../guide/verify.md#the-smallest-data-that-shows-a-change)).
  `--comment`, `--gate` and `--summary-url` work as `review` has them.
- `--conflicts` matches rows by a key both columns share. It reports the rows whose values differ and
  those only one side has, both totals, and up to five rows that differ most. It reads the seeds' CSV
  files for any dbt seed the warehouse lacks. `--all` runs every pair, and `--strict` exits 1 when a
  pair disagrees.
- `--laws --propose` only proposes the laws, reading no warehouse and writing nothing. `--rows N` is
  for the additivity probes, and `--strict` exits 1 on a broken law.

### whymoved

`konstruct whymoved METRIC --from PERIOD --to PERIOD` explains why a metric moved between two
periods, through its formula, the lineage and the code (see
[Why a metric moved](../guide/whymoved.md)).

- `METRIC` is a column.
- A period is a date (`2026-01-05`) or a range of days (`2026-01-05..2026-01-11`) on the column of
  the metric's model that dates its rows. Konstruct finds that column from the model's grain and the
  names of its columns, or `--time COLUMN` names it.
- The change is split exactly over the source rows, and searched for the fewest segments that explain
  most of it. Each segment is given its path and the facts of the data.
- `--base REF` compares the metric's definition at a commit with the one now, on today's data.
  `--from` then limits the rows to a period.
- It runs the model's SQL read-only, in the same sandbox as `verify`.

| Option | Effect |
|--------|--------|
| `--agg sum\|avg\|count` | The aggregate of a column computed row by row (default `sum`) |
| `--segments N` | The segments to find, 1 to 50 (default 5) |
| `--depth N` | The most source columns one segment fixes, 1 to 6 (default 3) |
| `--budget SECONDS` | The time the search may take, up to 600 (default 10) |
| `--rows N` | The most rows copied from each source (default 10000000) |
| `--warehouse WAREHOUSE` | As for `verify` |
| `--json` | Structured output |

### twin

`konstruct twin` writes a synthetic twin of the raw tables the project reads, in a new DuckDB file or
Parquet directory (see [Synthetic twins and simulated decisions](../guide/twin.md)). Keys are unique, foreign keys
resolved, and accepted values, ranges and date orders held, with no row copied.

| Option | Effect |
|--------|--------|
| `-t`, `--target relation.column=value` | Solve the twin so the project's own SQL makes that value of it, within `--tolerance` (default 0.005). Repeatable. Use `relation=value` for rows, and `avg()`, `count()` and `distinct()` |
| `-o`, `--out`, `--format duckdb\|parquet` | The output |
| `--rows N`, `--table-rows TABLE=N`, `--seed N`, `--start DATE`, `--days N` | Its size and period |
| `--run` | Build the models over it, run the dbt tests and check the data laws |
| `--like-warehouse [WAREHOUSE]` | Read only aggregates from the warehouse |
| `--epsilon E`, `--clip TABLE.COLUMN=MAX` | Add Laplace noise to those aggregates |
| `--force` | Replace an earlier twin |
| `--json` | Structured output |

- The report gives each target asked and achieved.
- Exit status 1 when a check fails or a target is missed.

### simulate

`konstruct simulate` runs a business decision through the project's own models, on synthetic twins
of the raw data. It reports every metric before and after, with the path the change took (see
[Simulate a decision](../guide/twin.md#simulate-a-decision)).

The decision is `INTERVENTION`, applied exactly or refused. Join several with `;`:

- `raw.orders.amount *= 1.05 where status = 'completed'`
- `drop 10% of raw.customers where segment = 'smb'`
- `raw.payments.payment_method: 'coupon' -> 'credit_card' for 30%`
- `shift raw.orders.order_date +7 days`
- `add 20% rows to raw.orders like status = 'completed'`

| Option | Effect |
|--------|--------|
| `--runs N` | Independent twins, which give each change an interval (default 5, at most 50) |
| `-m`, `--metric` | The numbers to report (`orders.amount`, `avg(orders.amount)`, `customers`) |
| `--twin PATH` | Use a twin made earlier |
| `-o`, `--out` | The simulation's own directory (default `konstruct-out/simulate`) |
| `-t`, `--target`, `--rows`, `--table-rows`, `--seed`, `--start`, `--days`, `--tolerance`, `--like-warehouse`, `--epsilon`, `--clip` | Shape a new twin, as `konstruct twin` does |
| `--json` | Structured output |

Exit status 1 on a lineage finding, and 2 when the intervention is refused.

### heal

`konstruct heal` rewrites the models, SQL files and Airflow SQL tasks that read a source table after
it changes shape, and proves the rewrite moves no number (see
[Heal after a source changes shape](../guide/heal.md)). Nothing in the project is changed.

`CHANGE` is one of these, joined by `;`:

- `rename raw.orders.amount to total`
- `raw.orders.amount = amount_cents / 100`
- `move raw.orders.email to raw.customers.email via customer_id`
- `recode raw.orders.status 'completed' -> 'done'`

The proof:

- The old project runs on `--runs N` (default 3, at most 20) synthetic twins of the old shape, and
  the healed project on the same twins in the new shape.
- Every output column of every relation must be identical, row for row.

| Option | Effect |
|--------|--------|
| `-o`, `--out` | The heal's own directory (default `konstruct-out/heal`), holding `heal.patch` and the receipt `heal.json` |
| `--patch FILE` | Also write the patch to a file |
| `--rows`, `--seed` | Shape the twins |
| `--json` | Structured output |

Exit status 0 when everything that reads the change is healed and proved, 1 when some could not be
healed, and 2 when the change is refused.

### ask

`konstruct ask <question>` answers a question about the data with Claude, with every number in the
answer computed by Konstruct (see [`konstruct ask`: questions answered by Claude](../guide/ask.md)).

- The model computes numbers only with queries Konstruct checks with `check-sql` and runs read-only.
  It writes each number as a reference to a result, which Konstruct renders.
- The answer guard refuses every other number, and every value a query states without reading it
  from the data. It sends the answer back for `--rounds N` rounds (default 3).
- It prints the answer, each number marked with its result, and a receipt: the SQL run, the
  definition, the check and the source columns of each result, the tokens used and an estimate of
  their cost.
- It writes `ask.json`.

| Option | Effect |
|--------|--------|
| `--no-receipt` | Leave out the receipt |
| `--json` | Structured output |
| `--warehouse TARGET` | The warehouse to query |
| `--model MODEL` | The model (default `claude-opus-5-5`) |
| `--effort low\|medium\|high\|xhigh\|max` | The effort (default `high`) |
| `--max-requests N`, `--max-tool-calls N`, `--max-tokens N`, `--timeout SECONDS` | Limits |
| `--no-fallback` | Use no fallback model |

- It needs `pip install 'konstruct[ai]'`, and `ANTHROPIC_API_KEY` or an `ant auth login` profile.
- Exit status 1 when the answer is not verified, and 2 when the SDK or credentials are missing.

### agent

`konstruct agent <task>` makes a change with Claude in a private copy of the project, and emits it
only when Konstruct has verified it (see [`konstruct agent`: changes made by Claude](../guide/agent.md)).

- The copy is built and gated against the project as it was.
- Every relation the change alters passes `check-sql`.
- Every governed metric not named with `--intend METRIC` (repeatable) is proved unchanged, by the
  formula identity test or on the data.
- A change that fails goes back to the model for `--rounds N` rounds.
- It edits only SQL, YAML files of models and definitions, and LookML.
- It prints the checks, the patch and a pull request description, and writes `agent.json` and, for a
  change that passed, `agent.patch`.

| Option | Effect |
|--------|--------|
| `--intend METRIC` | A governed metric the change may move. Repeatable |
| `--patch FILE` | Write the patch to a file |
| `--apply` | Write a change that passed to the working tree, uncommitted. Refused when a file it writes changed since the copy was taken |
| `--json` | Structured output |

It takes the model and limit options of `ask`. Exit status 1 when the change did not pass, and 2
when the SDK or credentials are missing.

### crew

`konstruct crew ask <question>` runs the crew, a team of Claude agents (Lead, Analyst, Engineer,
Steward and Auditor), on a question, and writes its briefing (see [`konstruct crew`: a team of Claude agents](../guide/crew.md)).

- Every number is computed by Konstruct, as in `ask`.
- The Auditor checks every claim: numbers by the answer guard, cited results by `check-sql`, names by
  the graph, then on its merits. A claim it cannot verify is struck.
- The crew's memory is compared with the graph first. A stale item is shown with its change, never
  as a fact.
- It prints the briefing and writes `briefing.md`, `briefing.html` and `crew.json` to
  `konstruct-out/crew/`, and, for a change that passed the gate, `change.patch` and `pr.md`.

| Option | Effect |
|--------|--------|
| `--max-requests N`, `--max-tool-calls N`, `--max-tokens N`, `--max-dollars USD`, `--timeout SECONDS` | The budget |
| `--max-files N`, `--max-delegations N`, `--rounds N` | Limits on the work |
| `--intend METRIC` | A governed metric a change the Engineer proposes may move, as for `agent`. Repeatable |
| `--replay FILE` | Send back the turns a crew.json recorded |
| `--warehouse TARGET`, `--json` | As for `ask` |

It takes the model options of `ask`. Exit status 1 when the run stopped before a briefing or a claim
of the briefing was struck, and 2 when the SDK or credentials are missing.

`konstruct crew watch` wakes the crew on what Konstruct detects since its last look:

- a new commit;
- a build that changes a column's composed formula, or a metric's formula or rows;
- a changed governed definition;
- a governed metric outside the band of its earlier values.

The Lead judges each event and briefs on those that matter. `--once`, `--interval SECONDS` (default
300), `--max-events N` (default 10), and the budget options of `crew ask` for each run.

`konstruct crew memory [text]` shows the crew's memory in `konstruct-out/memory/`, compared with the
graph. Each item is fresh, stale (with the exact change, and without its numbers), superseded or
dropped. `--status STATUS` (repeatable), `--limit N` and `--json` shape the output.

### prove

`konstruct prove METRIC [--where col=value] [--as-of DATE]` proves that a metric's number was computed
by its declared formula over specific rows (see [Prove a metric to an auditor](../guide/proofs.md)). It runs
the metric in the read-only sandbox and writes:

- `METRIC.kproof`: the result, the composed formula down to source columns and its digest, the
  lineage, a Merkle sum tree commitment to the contributing source rows (with their count), and the
  code commit;
- `METRIC.kdata`: the rows, which stay with you.

| Option | Effect |
|--------|--------|
| `--sign-key FILE` | Sign the proof with an ed25519 key you supply: hex, PKCS#8 PEM or 32 raw bytes. Konstruct never generates or stores one |
| `-o`, `--output FILE` | The proof file |
| `--rows N` | The most rows copied from any source (default 1000000) |
| `--warehouse` | The warehouse to run on |
| `--open REQUEST` | Answer an auditor's `.krequest` with the sampled rows and their Merkle paths, in a `.kopen` file |
| `--data FILE` | With `--open`, the `.kdata` file, if it is not beside the proof |
| `--json` | Structured output |

### audit

`konstruct audit PROOF` checks a proof without the warehouse:

- its structure and the digest of its formula, its identifier and its signature;
- that its shares, filters and result formula are what its composed formula and conditions derive;
- that the sum tree aggregates to the result.

| Option | Effect |
|--------|--------|
| `--public-key KEY` | The signer you expect: 64 hexadecimal digits or a PEM public key file. Never printed |
| `--code` | Read the repository and say whether the formula still matches the current code, derive it again and say what changed it. Without it, the audit reports `code_compared: false` |
| `--accept CATEGORIES` | Accept a share or filter that cannot be derived or evaluated, by category: a comma list of `share`, `filter`, `nested`, `having`, `window`, `limit`, `distinct`, `condition`. `--accept '*'` or `--accept-unchecked` accepts all of them |
| `--sample N [--seed HEX] [--method both\|leaves]` | Write a `.krequest` for N leaves and N points of the total amount, drawn from your seed (16 to 64 bytes) and the commitment |
| `--data DIR` | Check the `.kopen` the holder returned |
| `--json` | Structured output |

- Without `--accept`, a share or filter that cannot be derived or evaluated fails the audit. The audit
  names what it accepted. The result formula is never accepted.
- `--data` checks each opened row against the commitment, and recomputes its shares and filters. A
  request left unanswered fails.
- It prints what the sample is worth: the chance that N leaves miss k bad ones, the chance that N
  points miss an inflated share of the amount, and the mass beside the result.
- Exit status 1 when a check fails.

### assure

`konstruct assure run`, `confirm` and `verify` audit a company's financial statement lines, and let
anyone check the audit without the data (see [Audit financial statements](../guide/assure.md)). It is
not a statutory audit by a licensed firm.

**`run`** writes the audit:

- It maps each statement line to the company's governed definition with a crew of Claude agents, or by
  its names with `--no-model`, and proves it for `--period PERIOD` on the warehouse, read only.
- The default lines are revenue, trade receivables, deferred revenue, cash receipts and cost of sales.
  `--request FILE`, JSON or YAML, lists others under `lines`.
- It samples revenue by monetary unit for `--materiality AMOUNT`, `--confidence C` (default 0.95) and
  `--expected AMOUNT` (default 0), with the draw seeded from the commitment's root and `--seed HEX`.
- It tests the journal (`--journal FILE` sets the tests over the defaults), and reconciles cash
  receipts and receivables to each counterparty's confirmation: `--confirm LINE=RECEIPT`,
  `--confirm-state LINE=STATE` and `--counterparty-total LINE=AMOUNT`, each repeatable.
- It writes the audit to `-o DIR` (default `konstruct-out/assure/audit`). The committed rows are kept in
  `--private DIR` (default `<audit>-private`), never in the audit.
- `--sign-key FILE` signs the proofs and the audit. It also takes `--period-end DATE`, `--warehouse`,
  and the model and limit options of `ask`.
- Exit status 1 when the model's conversation fails, and 2 when an option, the request, a confirmation
  or the output directory is refused, or the SDK or credentials are missing (use `--no-model`).

**`confirm OFFER`** is the auditor's answer to a counterparty's offer, made with
`konstruct diligence match offer`:

- `--table RELATION`, `--key COLUMN` and `--amount COLUMN` name the ledger, its item and its amount.
- `--state FILE` (default `konstruct-handshake.state`) keeps the secret until `run` reads the receipt,
  and `run` erases it once the audit is written.
- `-o FILE` (default `answer.kh`), `--min-overlap N` (default 10), `--warehouse` and `--json`.
- The offer must ask for a sum. Exit status 2 when the ledger cannot be read or the offer is refused.

**`verify AUDIT`** checks an audit directory, or its `assure.json`, without the data:

- its structure, its id and its signature (`--public-key KEY`, 64 hexadecimal digits or a PEM file).
  An unsigned audit fails unless `--allow-unsigned` is given;
- each line's proof and its audit, the journal tests on every flagged line, the sample's size, draw,
  openings, vouching and projection, each reconciliation, and the opinion from these figures.
- `--seed HEX` fails the audit unless its sample was drawn with that seed. `--accept CATEGORIES` works
  as `audit` has it.

| Status | When |
|--------|------|
| 0 | Every check holds and `--public-key` pins the signer, or `--allow-unpinned` is given |
| 1 | A check fails |
| 2 | The directory holds no audit, `--seed` is not hexadecimal, or the files the audit names hold more than 256 MiB together |
| 3 | Every check holds, but no `--public-key` pins the signer |

### diligence

`konstruct diligence pack`, `open`, `verify` and `match` make a pack of a company's KPIs that a
counterparty checks without its data (see [Diligence packs](../guide/diligence.md)).

**`pack`** builds the pack:

- It maps each requested KPI to the company's governed definition with Claude, or by its names with
  `--no-model`, or reports it missing.
- The default KPIs are annual recurring revenue, net and gross revenue retention, logo churn, gross
  margin, revenue and revenue concentration. `--request FILE`, JSON or YAML listing `kpis`, asks for
  others.
- It computes each KPI for each of `--count N` periods (`--periods monthly|quarterly`, default 12
  months or 4 quarters) up to `--as-of DATE`, on the warehouse, read only.
- It proves each figure as `prove` does, and sets each definition against the standard one.
- It writes the pack to `-o DIR` (default `konstruct-out/diligence/pack`): `pack.json`, the proofs,
  `pack.md` and `pack.html`.
- The committed rows are kept in `--private DIR` (default `<pack>-private`), never in the pack.
- `--sign-key FILE` signs the proofs and the pack. It also takes `--warehouse`, and the model and
  limit options of `ask`.
- A summary the model writes passes the answer guard, so every number in it is one the pack computed.
- Exit status 2 when the SDK or credentials are missing (use `--no-model`).

**`open DIR`** answers the counterparty's `.krequest` files with the rows they ask for
(`--private DIR`).

**`verify PACK`** checks the pack without the data:

- its structure, its id and its signature (`--public-key KEY`, 64 hexadecimal digits or a PEM file).
  An unsigned pack fails unless `--allow-unsigned` is given;
- each figure against its proof, and each proof's audit;
- the deviations from the standard definitions, computed again from the proofs.
- It prints a first line that says how many requested KPIs are proved and which are not, then each
  KPI's verdict: verified, verified with deviation, failed or missing.
- `--sample N [--seed HEX] [--method both|leaves]` writes a request beside each proof, and
  `--data DIR` checks the company's answers. `--accept CATEGORIES` works as `audit` has it.
- Exit status 1 unless every KPI is proved.

**`match offer`, `answer` and `finish`** check the company's customers (such as its largest ten)
against the counterparty's own records by the private data handshake, with no customer list leaving
either side:

- `offer --column COLUMN`, with `--table`, `--file`, `--warehouse`, `--sum`, `--min-overlap N`
  (default 5) and `--pad N`;
- `answer OFFER --column COLUMN [--sum-column COLUMN]`;
- `finish FILE`: the company finishes with the answer (`-o` for the receipt), and the counterparty
  with the receipt (`--pack PACK` sets the total beside the pack's proven revenue).
- Each takes `--state FILE` and `--json`.

### receipts

`konstruct receipts issue <name> ...` records what an answer rests on (see
[Answer receipts](../guide/receipts.md)). For each column it names, directly or through a relation,
an exposure or a business term, it records:

- its formula composed down to source columns, and the conditions on its rows;
- its sources, type, bound terms and verification state;
- the build it answered from.

It prints a citation to put under the answer. `--question TEXT`, `--answer TEXT` and `--json` are
available.

- `konstruct receipts show ID` prints one receipt, without needing a graph.
- `konstruct receipts check [ID ...]` says whether what each receipt rests on still holds. It first
  brings a graph older than its inputs up to date; `--no-refresh` leaves it, and such receipts are
  then unchecked. `--no-history` reads no git history.
- `check` exits 1 when a receipt is stale, unchecked, tampered or unreadable.

### handshake

`konstruct handshake start`, `answer` and `finish` run a private data handshake between two
organisations, as three files that travel over any channel (see
[Private data handshake](../guide/handshake.md)). It tells how many customers they share, the total
of one side's metric over them, and whether their definitions agree, with no customer list leaving
either side.

| Step | What it does |
|------|--------------|
| `start --entity NAME --key COLUMN` | Writes an offer (`-o`, default `offer.kh`). `--sum METRIC` asks the other side to total a metric |
| `answer FILE` | Answers an offer |
| `finish FILE` | Reads an answer, or a receipt. With an answer, `-o FILE` writes a receipt that tells the other side the count and carries the encrypted total |

| Option | Effect |
|--------|--------|
| `--table`, `--column`, `--file` | The data, when it is not the ontology's. `--file` reads `.csv`, `.tsv` or `.parquet` |
| `--warehouse` | A DuckDB file or a `postgresql://` URL |
| `--normalise SPEC` | `email`, `email+plus`, `email+dots`, `phone:44`, `text` or `exact` |
| `--pad N` | Padding (default 1000) |
| `--min-overlap N` | The smallest overlap revealed (default 10) |
| `--valid-for 7d` | How long the offer is valid |
| `--scale N`, `--sum-column COLUMN`, `--no-sum` | When answering |
| `--state FILE` | The secret, mode 0600, deleted on finish |
| `--deadline SECONDS`, `--json` | |

Exit statuses:

- 2 for a wrong or out-of-range option, a missing column, a value that is not a number, and a single
  value over the sum's bound.
- 1 for a warehouse that cannot be reached, a missing table or file, a file or state that is refused,
  and a total over the bound.

### pledge

`konstruct pledge` tells two lenders to one borrower how many of their pledged assets are the same
(VINs, invoices, equipment serials or any identifier), and each its own amount advanced against them,
with neither showing the other its collateral schedule (see
[Collateral pledge check](../guide/pledge.md)).

| Step | What it does |
|------|--------------|
| `check SCHEDULE --key KIND` | Reads a schedule locally: its assets, the keys refused with the reason, the VINs with a wrong check digit and the keys two rows name |
| `offer SCHEDULE --key KIND --sign-key FILE` | Writes an offer (`-o`, default `offer.kp`) naming the public key of `--sign-key`, which must sign the receipt. With `--counterparty NAME` (repeated) and `--round DIR`, one offer for each lender |
| `answer OFFER SCHEDULE --key KIND` | Answers an offer (`-o`, default `answer.kp`) |
| `finish FILE` | Reads an answer, or a receipt. `--sign-key FILE` and `-o FILE` write the receipt signed with the key the offer named, or the receipt received countersigned; a receipt not signed by that key is refused. `--round DIR` finishes every answer of a round and summarises it |
| `verify RECEIPT` | Checks a receipt's form, id, commitments and signatures, and with `--starter-key KEY` and `--answerer-key KEY` the key each role signed with |

| Option | Effect |
|--------|--------|
| `--key KIND[=COLUMNS]` | `vin`, `invoice`, `invoice-number`, `invoice-amount`, `equipment` or `generic`, with its columns; repeat for several |
| `--advanced COLUMN`, `--scale N` | The amount advanced against each asset, and its decimal places (default 2) |
| `--kind KIND`, `--kind-column COLUMN` | The kind of asset: `vehicle`, `invoice`, `equipment` or `other` |
| `--borrower NAME`, `--facility NAME` | Written into the receipt |
| `--reveal-matches` | Given by both lenders, the lender that offered learns which of its own assets are shared |
| `--no-sum` | Ask for no amounts, or send none |
| `--pad N`, `--min-overlap N`, `--valid-for 7d` | Padding (default 100; an answer takes the offer's, from 100 to 10,000), the smallest count shown (default 1), how long the offer is valid |
| `--schedule FILE`, `--opening HEX` | With `verify`: check a schedule, read with the `--key`, `--advanced`, `--kind` or `--kind-column` and `--scale` it was used with, against its commitment in the receipt |
| `--state FILE` | The secret (default `konstruct-pledge.state`), mode 0600, deleted on finish |
| `--deadline SECONDS`, `--json` | |

Exit statuses:

- 0 when the step ran, `check` found no refused or repeated key and `verify` found every check holds.
- 1 when a file or state is refused, expired or for another check, a total is over the bound, `check`
  finds a refused or repeated key, or `verify` finds a check that fails.
- 2 for a wrong or out-of-range option, a missing column, an unknown kind of key and an amount that is
  not a number.

### attest

`konstruct attest` gathers a period's runs of `ask`, `crew` and `agent` into one ledger signed with
ed25519, from the run record each wrote to `konstruct-out/runs/` (see
[`konstruct attest`: a signed ledger of agent runs](../guide/attest.md)).

| Action | What it does |
|--------|--------------|
| `build --from DAY --to DAY` | Measures each run of the period: the numbers stated, traced and refused, the claims passed and struck, the definitions cited and the money at stake, with the totals and rates, every file left out with its code, and the runs resting on a definition changed since. With `--sign-key FILE` it signs and writes the ledger (`-o`, default `konstruct-out/attest/ledger.json`); without, it writes nothing |
| `verify FILE` | Checks a ledger's form, counts, totals, Merkle root, time of making, drift, id and signature, or a sample's draw and each run's measured part and path to the root. `--public-key KEY` pins the signer; `--receipts DIR` checks every run against its record, every file found and each file left out, and finds a record missing from the ledger; for a sample, `--seed TEXT` and `--ledger FILE` check the seed and the ledger it was drawn from |
| `sample LEDGER --size N --seed TEXT` | Draws `N` points of the money at stake (`--by value`, the default, which never draws a run with no stake) or `N` runs (`--by uniform`) from the root and a seed of 16 to 256 bytes the relying party chooses after it receives the ledger, and writes each run with its measured part and path (`-o`, default `konstruct-out/attest/sample.json`); `--full` adds each whole record |

| Option | Effect |
|--------|--------|
| `--receipts DIR` | A directory of run records, or one record (default `konstruct-out/runs/`); repeat for several |
| `--sign-key FILE` | With `build`: an ed25519 key (64 hexadecimal digits, PKCS#8 PEM or 32 raw bytes). Konstruct never generates or stores one |
| `--allow-unpinned` | With `verify`: exit 0 when every check holds but no key is pinned |
| `--deadline SECONDS`, `--json` | The most time reading the files may take (default 3600), and structured output |

Exit statuses:

- 0 when the ledger or sample was written, the build measured without a key, or `verify` found every
  check holds with the signer pinned.
- 1 when a check fails, a path named is a link, or a file cannot be read or written.
- 2 for a usage error: a day that is not one, a period that ends before it begins, a key that cannot
  be read, or no run records.
- 3 when `verify` finds every check holds but no `--public-key` pins the signer.

### serve

`konstruct serve [project]` serves the viewer and the [HTTP API](http-api.md) from a local server on
127.0.0.1:8000.

- It builds first. `--no-build` serves the graph as it is.
- Open viewers reload whenever a build replaces `graph.json`, keeping their selection.

| Option | Effect |
|--------|--------|
| `--watch` | Rebuild when the inputs change (see below) |
| `--open` | Open the browser |
| `--port` | The port. 0 takes any free port. A port in use is an error |
| `--host` | Another address. It needs a token, and a TLS proxy in front beyond a trusted network (see [Access](http-api.md#access)) |

`--watch` rebuilds when:

- a file the last build read changes or is deleted;
- a new file appears in dbt's resource paths or an installed package's macros;
- a file beside an input (in its folder, with its extension) that the build did not read appears or
  becomes an input, by the rule discovery found that input by, unless an `exclude` pattern discovery
  applied matches it.

Any other new file waits for the next build, and a moved project rebuilds at the next check.

### export

`konstruct export <format>` writes the graph as OpenLineage events, Mermaid, Graphviz DOT or CSV, or
the ontology as an Apache Ossie semantic model, OWL in Turtle, a Snowflake semantic view, Databricks
metric views or ODCS 3.2 data contracts (see [Exporting](../guide/exporting.md)).

| Option | Effect |
|--------|--------|
| `-s NAME` | The lineage of one table or column. Not for the ontology formats |
| `--columns` | Draw columns |
| `--namespace` | The OpenLineage namespace, or the OWL ontology's IRI |
| `-o FILE` | The output file |

A plugin the project enables can add formats.

### install

`konstruct install` installs the Konstruct skills and instructions for coding agents (see
[Coding agents and MCP](../guide/agents.md)).

| Option | Effect |
|--------|--------|
| `--agent claude\|cursor\|codex\|copilot\|gemini\|windsurf` | One or more agents. `both` is the default; `all` installs for every agent |
| `--target DIR` | Install in a repository, and not the home directory |
| `--mcp` | Register the MCP server in each agent's configuration |
| `--force` | Replace files and sections edited by hand |
| `--no-brief` | Leave out the business definitions brief from the last build, which a `--target` install writes |

An install in a repository refuses, writing nothing, a path a symbolic link would lead elsewhere, or
a file with another hard link.

### hook

`konstruct hook post-edit` is for a Claude Code PostToolUse hook. It reads the hook event on standard
input.

- When the edited file is SQL, dbt YAML, a definitions file or an Ossie model, in a repository with a
  Konstruct graph, it runs the gate on a copy of the graph built from files alone (no dbt, no
  warehouse).
- It prints the result as hook JSON.
- `--remind` only reminds the agent to run the gate.

### mcp

`konstruct mcp` runs the MCP server on stdio (see [MCP server](mcp.md)). `--no-prompts` offers the
tools and resources without the workflow prompts.

### plugins

`konstruct plugins` lists every installed plugin, by distribution (see
[Writing a Konstruct plugin](../guide/plugins.md)):

- its inputs, export formats, gate checks, ontology packs and MCP tools;
- the plugin API version each targets;
- whether each runs for the project, and why.

Then it lists Konstruct's own components. `--json` gives structured output.

## Every command and option

Generated from the command's own argument definitions.

```{eval-rst}
.. argparse::
   :module: konstruct.interfaces.cli
   :func: parser
   :prog: konstruct
```

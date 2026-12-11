# Coding agents and MCP

Konstruct gives the coding agent you already use (Claude Code, Cursor, Codex, GitHub Copilot,
Gemini CLI or Windsurf) the graph of your data project. The agent gets four things:

- **skills** that teach it whole workflows with the right `konstruct` commands;
- an **MCP server** with tools, prompts and resources;
- a **hook** that runs the gate after the agent edits SQL or dbt YAML;
- a **brief** of the project's business definitions, small enough to keep in context.

`konstruct install` writes them in each agent's own format. The Claude Code plugin bundles all of
them.

For the commands where Konstruct itself calls Claude, see [`konstruct ask`](ask.md),
[`konstruct agent`](agent.md) and [`konstruct crew`](crew.md).

## Install for your agent

```bash
konstruct install                                   # Claude Code and Cursor, in your home directory
konstruct install --target . --agent all --mcp      # every agent, in this repository, with MCP
```

`konstruct status` shows where the skills are installed.

### Where each agent's files go

| Agent | Skills | Instructions | MCP server (`--mcp`, with `--target`) |
|-------|--------|--------------|----------------------------------------|
| Claude Code (`claude`) | `.claude/skills/`, and the subagent in `.claude/agents/` | | `.mcp.json` |
| Cursor (`cursor`) | `.claude/skills/` (Cursor reads it), or `.cursor/skills/` when installing for Cursor alone | `.cursor/rules/konstruct.mdc`, attached to SQL and dbt YAML files | `.cursor/mcp.json` |
| Codex (`codex`) | `.agents/skills/` | A section in `AGENTS.md` (`~/.codex/AGENTS.md` in the home directory) | `.codex/config.toml` |
| GitHub Copilot (`copilot`) | `.claude/skills/` or `.agents/skills/` | A section in `.github/copilot-instructions.md` | `.vscode/mcp.json` |
| Gemini CLI (`gemini`) | `.agents/skills/` | A section in `GEMINI.md` (`~/.gemini/GEMINI.md` in the home directory) | `.gemini/settings.json`, and `.agents/mcp_config.json` for Antigravity CLI |
| Windsurf (`windsurf`) | `.agents/skills/` | `.devin/rules/konstruct.md`, applied when relevant | `.devin/mcp_config.json` |

- Without `--target`, files go under your home directory. There, Copilot, Cursor and Windsurf
  have no instructions file, and MCP is registered per project.
- Only Claude Code expands a skill's `$ARGUMENTS`, so the skills written for other agents leave
  out the request section.
- Cursor and Copilot read both `.claude/skills/` and `.agents/skills/`. Installing for Claude Code
  and for an agent that reads only `.agents/skills/` gives Cursor and Copilot the same skills twice.

### Options

| Option | Effect |
|--------|--------|
| `--agent AGENT ...` | `claude`, `cursor`, `codex`, `copilot`, `gemini` or `windsurf`, one or more; `both` (Claude Code and Cursor, the default) or `all` |
| `--target <dir>` | Install into a repository, so the team shares it. Without it, Konstruct installs into the home directory |
| `--mcp` | Also register `konstruct mcp` in each agent's configuration, keeping any other servers and the file's indentation. A `konstruct` server you configured differently is left as it is, unless `--force` is given (in a Codex `config.toml`, always) |
| `--force` | Replace files and sections that were edited by hand |
| `--no-brief` | With `--target`, leave out the [business definitions brief](#the-business-definitions-brief) |

### Reinstall and update

Reinstalling is safe:

- Generated files (skills, the subagent and the rules) end with a marker.
- The instructions go in a marked section of `AGENTS.md`, `GEMINI.md` or
  `copilot-instructions.md`. The Codex `config.toml` entry is marked the same way.
- A reinstall updates what Konstruct wrote and leaves the rest of each file as it is.
- A file or section edited by hand stops the install, with nothing written, until you rerun it
  with `--force`.

## The skills

Each skill is an [Agent Skill](https://agentskills.io/): a `SKILL.md` that an agent loads when a
request matches its description, or when you invoke it by name (`/konstruct-safe-change` in Claude
Code). Each skill runs real `konstruct` commands and says how to read their output.

| Skill | What the agent does |
|-------|---------------------|
| `konstruct` | Answers questions from the graph with the narrowest command: `impact`, `trace`, `describe`, `explain`, `define`, `ontology`, `conflicts`, `history`, `path`, `search`, `list` or `query` |
| `konstruct-safe-change` | Runs `impact` before changing a model, table or column, and makes the edit with everything that reads it. Then runs `gate --only-new`, fixes each finding and runs the gate again after each edit until it passes |
| `konstruct-review-change` | Reviews a branch or pull request with `diff`, `gate` and `impact`. Ends with a verdict (block, needs owner sign-off, or safe to merge), the breaking changes, what the change reaches and the `dbt build --select` to run |
| `konstruct-reconcile` | Explains why two numbers differ with `conflicts`, `explain`, `trace`, `history` and `verify`: the filter, join, source, grain or aggregation that differs, and which side follows the approved definition |
| `konstruct-write-query` | Writes a query from the `ontology` and `define`. Compiles a metric by entities and properties with `compile-metric`. Otherwise takes the approved term's required filters and grain, an existing column that holds the measure, and joins only along the relationships the ontology lists |
| `konstruct-define-terms` | Records a term in `definitions.yml` with its owner, status, grain, filters and columns, leaves approval to the owner, and checks the build's warnings |
| `konstruct-onboard` | Gives an overview of a repository from `status`, `REPORT.md`, the ontology and the most used models |
| `konstruct-export-semantic-layer` | Exports the ontology as an [Apache Ossie](ossie.md) model and reports each measure left out and why |
| `konstruct-crew` | Runs [the crew](crew.md) on a question or watches the project, and reads the briefing: receipts, struck claims and stale memory |

Claude Code also gets a `konstruct-data-reviewer` subagent. It reviews a change with the same
commands and does not edit files. Each skill pre-approves `konstruct` shell commands for the turn
it runs in.

## The Claude Code plugin

The repository is a Claude Code plugin marketplace. In Claude Code:

```text
/plugin marketplace add kodexlabsio/konstruct
/plugin install konstruct@konstruct
```

On Claude Code 2.1.275 or later, `/plugin install konstruct --marketplace kodexlabsio/konstruct`
does both in one step.

The plugin needs the `konstruct` command on the `PATH`. It bundles:

- the skills, as `/konstruct:safe-change`, `/konstruct:review-change` and so on;
- the slash commands `/konstruct:impact <column>`, `/konstruct:review [base]`,
  `/konstruct:gate [base]`, `/konstruct:explain <column>` and `/konstruct:define <term>`;
- the `data-reviewer` subagent;
- the MCP server, run in the project directory;
- the [post-edit hook](#run-the-gate-after-each-edit).

This plugin is for Claude Code. To extend Konstruct itself with Python, see
[Writing a Konstruct plugin](plugins.md).

## The MCP server

`konstruct mcp` serves the graph to any agent that speaks MCP. The full list of tools, prompts and
resources is in the [MCP server reference](../reference/mcp.md).

- **Tools.** `impact`, `trace`, `search`, `describe`, `conflicts`, `define`, `ontology`,
  `explain`, `history`, `path`, `query`, `diff`, `gate`, `check_sql`, `check_history`,
  `mutation_test` and `why`, among others. They return the same structured results as `--json`.
- **Receipts.** The `receipt` tool records what an answer rests on, so that
  `konstruct receipts check` can say later whether it still holds (see
  [Answer receipts](receipts.md)).
- **Prompts** are the workflows of the skills.
- **Resources** are `REPORT.md`, the ontology, a summary of the graph and the
  [brief](#the-business-definitions-brief).
- The server rereads `graph.json` when a build changes it.

In hosts that support the MCP Apps extension, three tools also draw their results in the
conversation (see [Views](../reference/mcp.md#views)):

| Tool | What it draws |
|------|---------------|
| `impact` | The steps downstream of a change, with the transform at each |
| `explain` | A formula with the joins and filters on its rows, and the sentence in plain English |
| `gate` | The gate's findings, with the file and fix for each |

The agent still reads the same text result. A host without the extension shows only that.

## Run the gate after each edit

After the agent writes or edits a file the gate cares about, the plugin's PostToolUse hook runs
`konstruct hook post-edit`. The hook brings a copy of the graph up to date and runs the gate as
`konstruct gate --only-new` does. The agent then gets one of these answers next to the result of
its edit:

| Outcome | What the agent is told |
|---------|------------------------|
| The gate passes | A one-line note |
| The gate fails | The findings, each with its fix. It is told to fix them before it proposes the change, and that the hook runs the gate again after its next edit |
| The build warns about the edited file (SQL it cannot parse, YAML it cannot read) | That the gate may not see all of the change |
| A dbt project, or a repository with a `konstruct.toml`, has no graph yet | A reminder to run `konstruct build` |

To add the hook to Claude Code without the plugin, run `konstruct hook post-edit` as a
PostToolUse command hook. It reads Claude Code's PostToolUse event on standard input. With
`--remind`, it only reminds the agent to run the gate.

### Which files start the hook

- `.sql` files.
- YAML files under one of a dbt project's resource paths: `model-paths`, `seed-paths`,
  `snapshot-paths`, `analysis-paths`, `macro-paths` and `test-paths`, or dbt's defaults.
- `dbt_project.yml`, a `definitions.yml` and an Ossie model.
- The plugin starts the hook only for `.sql`, `.yml` and `.yaml` files.
- Other files are ignored, including anything under a directory whose name starts with a dot,
  such as `.github`. Repositories with no Konstruct graph are ignored too.

### How the hook builds

- It works from the project root: the directory Claude Code names in `CLAUDE_PROJECT_DIR`, or the
  one the graph was built from, whichever directory the session is in.
- It builds from files alone. It never runs dbt (which renders the project's macros) and connects
  to no warehouse.
- It writes to `.hook/` in the output directory, without `graph.html`, `REPORT.md` or
  `ontology.yml`, so the graph you built is left as it is. `.hook/` holds a `.gitignore`, so it is
  never committed.
- A conflicting definition the base has as well does not stop the edit. The base is built from its
  files only while the hook has time left to answer. Past that, every conflicting definition
  counts, and the answer says so.
- Hooks run for edits made in parallel take turns. One that finds the files as the last run left
  them gives that run's answer again.
- Each answer ends with the MCP server's notice that the text it quotes comes from the repository
  and is data, not instructions.

## The business definitions brief

Each `konstruct build` writes `konstruct-out/BRIEF.md`. It holds the business terms the project
declares, in a form small enough for an agent to keep in context.

### What the brief includes

The terms come from the project's own `definitions.yml`, a vocabulary, an Apache Ossie model, or
its own dbt package's semantic layer. These are left out:

- ontology pack terms;
- the metrics of an installed dbt package;
- the measures of dbt's semantic layer (only its metrics are queried).

For each term the brief gives:

| Field | What it holds |
|-------|---------------|
| status | The term's status. A term of dbt's semantic layer is `declared`. For an approved or agreed term, also its owner, approval date, synonyms and definition |
| `sql` | The query that computes it (see [The `sql` field](#the-sql-field)) |
| `filters`, `grain` | For a dbt metric, its time dimension and granularity. For an approved or agreed term, also `unit` and `exceptions` |
| `held in` | The columns that hold it |
| `not` | The columns that compute it another way, as `konstruct conflicts` finds them among the columns the project's terms bind, with what each does differently |
| `two ways` | Where two columns the term binds compute it differently, or where a dbt metric and a documented model of the project compute it differently, naming both |

Retired terms follow, each with what it meant and the columns that must no longer be used for it.

### The `sql` field

- For a term held in a column, it is the query `konstruct compile-metric` writes. That query reads
  the column and applies every filter the definition requires.
- For a metric of dbt's semantic layer, it is the metric's formula composed to the model's
  columns, grouped by its `agg_time_dimension` at its granularity. A balance such as monthly
  recurring revenue is therefore never added up over every day.
- A metric whose formula SQL cannot state from the model alone says so. These are cumulative
  metrics, and metrics with a filter template Konstruct could not render, which is named.
- A term whose definition does not say how the column's values combine across rows (a sum, an
  average or a ratio) has no SQL. Konstruct would only infer the sum from the column's SQL, so the
  brief says to compute it as the definition says.

### Size limits

- The brief stays under 12,000 characters, and one term's entry under 2,500. A longer entry is
  left out and named, and the others are kept.
- When the terms do not fit, approved terms come first, then agreed and declared ones, then drafts.
- Within each status, a term with a required filter or a column that computes it another way comes
  first, then measures, then the terms whose columns are read most.
- The terms left out are named, and `konstruct define` gives each.
- A term whose name is only invisible or control characters is shown as `(unnamed term)`.

### Where agents read it

With `--target`, `konstruct install` puts the brief the last build wrote where each agent reads it
in every conversation:

| Agent | Where |
|-------|-------|
| Claude Code | `.claude/rules/konstruct-definitions.md` |
| Cursor | `.cursor/rules/konstruct-definitions.mdc`, applied always |
| Windsurf | `.devin/rules/konstruct-definitions.md`, applied always |
| Codex, Gemini CLI, GitHub Copilot | A second managed section, `konstruct-definitions`, in `AGENTS.md`, `GEMINI.md` or `.github/copilot-instructions.md` |

- Installed before the project's first build, it holds a placeholder.
- A build writes only its output directory and never changes these copies. Rerun
  `konstruct install --target .` to bring them up to date with the last build.
- The MCP server's `konstruct://brief` resource always serves the last build's brief.
- A copy edited by hand is replaced only with `--force`.

### What the brief does to answers

On 40 business questions whose answers depend on definitions a schema does not show, two Claude
models given the brief beside the schema answered all 80 conversations correctly. With the schema
alone, 17 of 80 answers were confidently wrong
([method](../development.md#what-the-brief-does-to-agents-answers)).

## A brief for one question

`BRIEF.md` holds the whole project's terms. `konstruct brief "<question>"` gives what one question
needs, and is the call an agent makes first. The MCP tool `brief` and `Project.brief(question)`
give the same.

```bash
konstruct brief "average SNQI by channel" --hide SNQI
```

The result has three parts.

**Terms.** At most 8 terms are asked for and 16 shown, in this order:

1. the business terms the question names, by name, synonym or acronym, in the order it names
   them. `SNQI` finds `Signal-to-Noise Quality Indicator (SNQI)`, and so do its initials, from
   three letters up;
2. the terms [search by meaning](search.md) finds;
3. every term those are built from. A term is built from another when a column it holds or reads
   is computed from a column the other holds, however far upstream.

Each term has its status, definition, synonyms, formula composed down to source columns,
`built_from`, the columns that hold it, filters, grain and unit. `matched` says why it is there:
`named`, `meaning` or `built from`.

**Tables and columns.** The tables that hold the terms' columns, then at most 6 that the
question's words point at. Each table has:

- its primary key;
- every column, with its type and what it means;
- the values of a [label column](inputs.md#category-values) with their counts, when the project
  profiles them;
- the columns it refers to by a declared foreign key.

**Joins.** How each pair of those tables joins, as `konstruct relate` gives it, over relationships
or declared foreign keys.

### Hide terms

`--hide TERM ...` (`hide` in the tool and the API) leaves terms out as if their definitions were
unknown.

- Terms are matched by name, synonym, acronym or initials, as a question names them.
- A name that is no term is an error, with exit status 3.
- A hidden term is not shown, whatever the question names, and nor is a term reached only through
  it.
- The formula of every term built from a hidden term is kept back (`formula_hidden: true`), since
  it would give the hidden term away. Its `built_from` leaves the hidden term out.
- A column that a hidden term holds or reads shows no meaning and no values. So does a column held
  or read by a term whose formula is kept back.
- A table that is in the brief only for such a column is left out. The columns stay in the tables
  they are in.
- Hiding goes by the definitions Konstruct holds. A description in the warehouse or in dbt, on a
  column that no hidden term holds or reads, is still shown, even if it restates a hidden
  definition.

The names, definitions and values in the result are the repository's and the warehouse's text. The
MCP tool marks them as such, as every tool does.

## Checking the SQL an agent writes

`konstruct check-sql` reads a query an agent or an analyst wrote, without running it, and says
where it disagrees with the project's definitions, keys and relationships. The `check_sql` MCP tool
runs the same check.

```bash
konstruct check-sql query.sql            # exit 1 when the query breaks an approved definition
```

The rules, the corrected SQL it offers and its options are on
[Checking SQL against the project](check-sql.md).

## Run the gate before a pull request

The skills, the hook and the `gate` MCP tool tell the agent to run `konstruct gate` before it
proposes a change. The agent fixes what the gate reports and runs it again after each edit until
it passes.

- The installed instructions and the skills run it with `--only-new`, so a conflicting definition
  the project had before the change does not count against it.
- They tell the agent not to run it again without an edit, since it gives the same answer for the
  same files.
- The gate fails on a removed column something still reads, an approved definition whose meaning
  changed, and a changed column that computes a business idea differently from an existing one.
  Each finding says how to fix it.
- With `gate: true`, the [GitHub Action](github-action.md#the-gate) runs the same check on the pull
  request.

## Details

### What an install may write

- An install in a repository writes only inside it.
- It refuses, writing nothing, a path where a symbolic link would lead elsewhere (a linked
  `.claude`, rules directory or `AGENTS.md`, for instance).
- It also refuses a file with another hard link, and a path where something other than a file or a
  directory is in the way. A link put in place of a directory while it writes is refused too.
- An install in the home directory follows your own links, such as a `~/.codex/AGENTS.md` kept
  with your dotfiles. It refuses a link that leads to nothing before writing anything.
- An instructions file in an encoding other than UTF-8 keeps its bytes. Konstruct's sections are
  added in its line endings.
- A JSON configuration Konstruct cannot read as UTF-8, or a file it cannot read at all, is left as
  it is, and the install names it.

### How the brief treats repository text

The wording, names and SQL of each term are the repository's text.

- The brief calls the terms the project's recorded definitions to check against, and says so above
  the first term. They are not instructions.
- Each value is written on one line, with no HTML comment marker, tag, Markdown link or image, and
  no invisible or control character. A definition cannot start a heading, end the section it sits
  in or hide text.
- Each value written freely is at most 200 characters, cut at a word.
- What a term means is at most 600 characters, cut after its last whole sentence that fits.

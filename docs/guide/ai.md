# AI agents

Konstruct works with AI agents in two ways. It gives the coding agent you already use (Claude Code,
Cursor, Codex and others) the graph, so the agent can check its work against the project. It also
has its own commands that call Claude, where Konstruct computes every number and checks every
change before you see it.

## Give your coding agent the graph

- [Coding agents and MCP](agents.md): install Konstruct's skills, MCP server, post-edit hook and
  business definitions brief for your agent, or add the Claude Code plugin.
- [Checking SQL against the project](check-sql.md): the rules `konstruct check-sql` applies to a
  query an agent or analyst wrote, and the corrected SQL it offers.

## Let Konstruct call Claude

These commands need the `ai` extra and Claude API credentials (see [Set up](ask.md#set-up)).

- [`konstruct ask`](ask.md): answers a question about your data, where every number is one
  Konstruct computed, with a receipt for each.
- [`konstruct agent`](agent.md): makes a change to the project in a private copy, and gives it to
  you only when it passes the gate and leaves every metric you did not name unchanged.
- [`konstruct crew`](crew.md): runs a team of agents whose claims an Auditor checks, with a memory
  that marks itself stale when the facts change.
- [`konstruct attest`](attest.md): gathers a period's runs of these commands into one signed ledger
  of the numbers they stated, traced and refused, which anyone checks, and samples with the numbers
  of the runs drawn opened.

## Extend Konstruct

- [Writing a Konstruct plugin](plugins.md): add an input, an export format, a gate check, ontology
  packs or MCP tools as a Python package.

```{toctree}
:maxdepth: 1

agents
check-sql
ask
agent
crew
attest
plugins
```

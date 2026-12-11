# Exploring the lineage

These pages cover building the graph and finding your way around it: in the browser, from the
command line, and in other tools. Start with [Getting started](../getting-started.md) if you have
not built a project yet.

- [Building a project](building.md): what `konstruct build` reads and writes, building a public
  repository from GitHub, and the findings a build ends with.
- [The graph viewer](viewer.md): `graph.html`, the offline page with every model, column, task and
  term, the lineage graph, the world map and the map of the whole project.
- [Explaining a column](explain.md): a column's formula composed down to source columns, with the
  joins and filters on the way, and the same formula in plain English.
- [Searching the graph](search.md): find nodes by name, or by meaning through synonyms, formulas and
  lineage.
- [Joins found in the data](joins.md): the joins a warehouse's values support, for a warehouse with
  few relationships in code.
- [Compiling metric queries](metric-queries.md): SQL for a metric asked for by entities and
  properties, joined only where it cannot repeat rows.
- [Exporting](exporting.md): the lineage and the ontology as OpenLineage, Mermaid, Graphviz, CSV,
  Apache Ossie, OWL, Snowflake semantic views, Databricks metric views and ODCS data contracts.

## Questions from the command line

Each command takes a table, or a column as `table.column`, and `--json` for a machine-readable
result.

| Command | Answers |
|---------|---------|
| `konstruct impact NAME` | Everything downstream: derived columns, the relations that read it, tests, dashboards, DAG tasks and business terms. `--depth 1` lists only what reads it directly |
| `konstruct trace NAME` | Everything upstream, each step marked `direct` (copied or renamed) or `transformed` |
| `konstruct path A B` | The shortest connection between two tables or columns |
| `konstruct explain COLUMN` | How a column is calculated (see [Explaining a column](explain.md)) |
| `konstruct describe NAME` | The columns, types, descriptions, tests and neighbours of one node |
| `konstruct search WORDS` | Nodes by name, or by meaning with `--meaning` (see [Searching the graph](search.md)) |
| `konstruct list [KIND ...]` | Every node of the given kinds |
| `konstruct query "QUESTION"` | Nodes ranked by the question's words, with their connections |

The [command line reference](../reference/cli.md) gives every option.

```{toctree}
:maxdepth: 1

building
viewer
explain
search
joins
metric-queries
exporting
```

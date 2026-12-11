# Performance

How long Konstruct takes to build, update and answer, measured on generated and example projects.
Every figure comes with the command that reproduces it, so you can measure it on your own machine.

## Summary

| Measurement | Result | Reproduce with |
|-------------|--------|----------------|
| Cold build of a generated 2,000-model project | 20.72 s | `uv run .kodex/scripts/benchmark.py 2000` |
| `--update` of that project after editing one model | 5.94 s | `uv run .kodex/scripts/benchmark.py 2000` |
| `impact` on that project, after the graph is loaded | 1.3 ms | `uv run .kodex/scripts/benchmark.py 2000` |
| From an empty directory to the first conflict on the data, on the bundled example | 6.60 s | [The first run](#the-first-run) |
| Cold build of the same 2,000 models as a dbt project, in CPU time | 36.25 s | `uv run .kodex/scripts/dbt_benchmark.py --work DIR --repeat 3` |
| Agent hook when the files are as its last run left them | 0.21 s | `uv run .kodex/scripts/dbt_benchmark.py --work DIR` |
| Reading the 29.7 MB `graph.json` of 2,000 models | 0.36 s | `uv run .kodex/scripts/benchmark.py 2000` |
| `whymoved` over 10,000,000 payments | 5.55 s | `uv run .kodex/scripts/whymoved_benchmark.py --work DIR 1000000 10000000` |
| `conflicts` over 400 tables with 399,000 conflicts | 12.66 s | `uv run .kodex/scripts/benchmark.py --tables 100 400` |
| `konstruct conform` of 2,000 metrics | 1.6 s | `uv run .kodex/scripts/benchmark.py 2000` |
| Reading 13.5 MB of dbt schema YAML | 0.21 s | `uv run .kodex/scripts/benchmark.py --yaml 2000` |
| `konstruct prove` over 1,000,000 payments, and its audit | 41.8 s, and under 0.01 s | `uv run .kodex/scripts/proof_benchmark.py 1000000 100` |
| `konstruct assure run` of 100,000 invoices and 358,574 journal lines, and its verify | 50.5 s, and 0.07 s | `uv run .kodex/scripts/assure_benchmark.py 1000 10000 100000` |
| A synthetic twin of 10,000,000 rows, no target | 6.3 s | `uv run .kodex/scripts/twin_benchmark.py 10000000` |
| Handshake answer for 1,000,000 identifiers per side, count only | 37.9 s | `KONSTRUCT_HANDSHAKE_THREADS=2 uv run .kodex/scripts/handshake_benchmark.py 100000 1000000` |
| Pledge check of two books of 70,000 vehicles, every step | 5.14 s | `uv run .kodex/scripts/pledge_benchmark.py 1000 10000 70000` |
| `konstruct attest build` of 100,000 run records, signed, and its verify without them | 9.50 s, and 1.49 s | `uv run .kodex/scripts/attest_benchmark.py 1000 10000 100000` |

Each section below says what was measured, on what machine, and how.

## Builds and queries on generated projects

The generated dbt projects (`.kodex/scripts/benchmark.py`) have models in layers, each joining two
earlier models through CTEs, 20 columns each, with a manifest, a catalog and Airflow DAGs.

- Measured on a four-core Intel Xeon cloud machine at 2.1 GHz with Python 3.12 and four worker
  processes, where SQL is parsed and printed by sqlglot's compiled build.
- A cold build parses every model and writes every output, `graph.html` included with every column's
  composed formula.
- `--update` reuses the analysis of anything unchanged. After an edit it recomputes only the formulas
  downstream of the change.
- Query times are medians over five runs on the deepest model.

| Models | Columns | Column edges | Cold build | `--update`, no change | `--update`, one model edited | impact | trace | explain | graph.html |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 100 | 2,200 | 2,540 | 1.32 s | 0.24 s | 0.17 s | 0.2 ms | 0.1 ms | 0.8 ms | 1.4 MB |
| 500 | 10,200 | 12,940 | 5.44 s | 1.33 s | 1.11 s | 0.4 ms | 0.1 ms | 1.0 ms | 6.7 MB |
| 1,000 | 20,200 | 25,940 | 9.61 s | 3.0 s | 2.58 s | 1.4 ms | 0.1 ms | 1.4 ms | 13.4 MB |
| 2,000 | 40,200 | 51,940 | 20.72 s | 7.85 s | 5.94 s | 1.3 ms | 0.1 ms | 1.3 ms | 27.1 MB |

Run `uv run .kodex/scripts/benchmark.py 300 3000` to measure other sizes on your machine.

### Worker processes

- A cold build analyses dbt models in worker processes, one per CPU up to eight, a level of the DAG
  at a time, with the same results as analysing them one by one.
- `KONSTRUCT_WORKERS` sets the number, and `KONSTRUCT_WORKERS=1` keeps the analysis in the build's
  own process.
- A model is analysed with its level when the dbt catalog or the warehouse lists every column of the
  models it reads, and those models' SQL gives them no other, whatever order the manifest lists the
  models in.
- The results are the same with any catalog. The work moves into the workers only as far as the
  catalog is as current as the compiled SQL (`dbt docs generate` after `dbt run`).
- The readers of a model whose catalog is out of date, and the models of a project without a
  catalog, are analysed once the models they read are. That happens in the build's own process
  unless at least 64 are ready at once, as in small projects and most `--update` builds.

### Composed formulas and the viewer

- Composing every column's formula, as `graph.html` and the exports do, takes 5.1 s of CPU time on
  the 2,000-model project, and 5.5 s in a database whose name needs quotes (`wh-1`), the least of
  three runs.
- Each formula is composed once and placed as text in the formulas that read it, renamed where it is
  read through another model, so the time grows with the project.
- In headless Chromium, the 1,000-model `graph.html` shows its overview in about a second and draws
  its full lineage graph in about 2.5 seconds. The 2,000-model page takes about 2.3 and 5.7 seconds.
  The benchmark measures both when Playwright's Chromium is installed.
- `uv run .kodex/scripts/map_benchmark.py --gpu` measures the map page on the same 2,000-model
  project: its layout, the time to its first frame, its frame time and the memory it holds.

### Plugins

- Only `build`, `export`, `gate`, `hook`, `mcp`, `status` and `plugins` (and a query command that
  builds a missing graph) read the installed distributions' entry points, once for each repository a
  build reads. Other commands spend no time on plugins.
- With 170 distributions installed, reading them takes about 40 ms, and building the registry from
  them (`Plugins.discover()`) about 85 ms.
- A plugin is imported only when its group is first used.
- `uv run .kodex/scripts/plugin_startup.py` measures it on your machine.

## The first run

From an empty directory to the first findings, on a copy of the bundled example as a repository holds
it (no `target/`, no warehouse). Measured on a four-core Intel Xeon cloud machine at 2.3 GHz with
Python 3.12 and dbt-core 1.12, the median of three runs in wall-clock time:

| Step | Time |
|---|---:|
| `konstruct trust` | 0.14 s |
| `konstruct build`, which runs `dbt docs generate` and ends with the findings | 5.78 s |
| `konstruct verify --conflicts`, from the seeds' CSV files | 0.51 s |
| From the empty directory to the conflict on the data | 6.60 s |

```bash
mkdir first && git ls-files examples/jaffle_shop | tar -cf - -T - | tar -xf - -C first
cd first/examples/jaffle_shop
time konstruct trust && time konstruct build && time konstruct verify --conflicts
```

The findings a build ends with read only the graph. On the 2,000-model project above they take about
1 s of CPU after a cold build of about 20 s, most of it comparing the conflicting pairs once
(`uv run pytest tests/test_scale.py -k findings -s`).

## A project dbt compiles

`.kodex/scripts/dbt_benchmark.py` measures Konstruct on the same 2,000 models written as a dbt
project.

- Each relation is a `ref` or a `source`, and each model's tag is in its config, with the Airflow DAGs
  of the first table.
- The project is compiled by dbt in DuckDB, so dbt writes the manifest, in its own order, and the
  catalog.
- Each command runs in a fresh process. Its CPU time is that of the process and its worker processes
  together, the median of three runs on a four-core Intel Xeon cloud machine at 2.3 GHz with Python
  3.12 and four worker processes (`uv run .kodex/scripts/dbt_benchmark.py --work DIR --repeat 3`).

| Command | CPU time |
|---|---:|
| `konstruct build --no-dbt --no-warehouse`, cold (13.8 s of it in the workers) | 36.25 s |
| the same with `--update`, nothing changed | 3.99 s |
| `konstruct trace m1999.c01` | 0.36 s |
| `konstruct impact m010.c01` | 0.39 s |
| `konstruct explain m1999.c01` | 0.44 s |
| `konstruct check-sql` of a sum over a join of two models | 0.74 s |
| `konstruct conflicts --no-build` | 3.15 s |
| `konstruct gate --no-dbt --no-warehouse` after an edit to one model | 5.06 s |
| the MCP `gate` tool after that edit, over a new copy of the graph | 4.05 s |

`--checkout` measures other checkouts of Konstruct on the same project, run by run in turn, to compare
two versions.

## The coding agent hook

`konstruct hook post-edit`, which the Claude Code plugin runs after an agent edits SQL or YAML, runs
`konstruct build --update` into a copy of the graph, from files alone, and then the gate. So it takes
about as long as an `--update` build of the project.

- An edit to a file the plugin does not watch starts no process.
- An edit to a YAML file outside the dbt project's resource paths starts no build.
- A hook first asks whether the files are as its last run left them: the commit, the content of every
  file git reports changed, the manifests, `laws.json` and the consumers' lockfiles, with the same
  Konstruct and the same plugins. If they are, it gives that run's answer again, which loads neither
  sqlglot, Jinja nor the MCP SDK.
- `.kodex/scripts/benchmark.py` reports the hook's time beside the other measurements.

Measured on the 2,000-model project dbt compiles, on a four-core Intel Xeon cloud machine at 2.3 GHz
with Python 3.12 that was running other work at the time. Each run is a fresh process, in CPU time
with its child processes, the median of five runs (`uv run .kodex/scripts/dbt_benchmark.py --work DIR`):

| Hook run | CPU time |
|---|---:|
| the files as its last run left them | 0.21 s |
| after an edit to one column of the last model | 3.91 s |

## Consumers' lockfiles in the gate

In a producer that lists its consumers in `repositories`, the gate checks only the pins on the
columns a change alters, and reads no lockfile when it alters none.

- With a consumer pinning every column of 2,000 SQL tables of six columns each (12,000 pins),
  checking every pin takes 10.1 s.
- The gate's check after a change to one table takes 2.0 s, most of it preparing to compose formulas.
- After a change that alters no column (documentation, say), it takes no measurable time.
- `uv run .kodex/scripts/benchmark_consumer_pins.py DIR 2000` measures it on your machine.

## Questions after the graph is loaded

On the 2,000-model project, after the graph is loaded:

| Question | Time |
|---|---:|
| `path` from a column of the 11th model to one of the last | 4.0 ms |
| `describe` of a model | 0.7 ms |

The questions of `konstruct.analysis.query` (`impact`, `trace`, `path`, `search`, `query`,
`describe`, `define`, `list` and the suggestions made for a name that matches nothing) are answered
by the native core over the graph's nodes and its edge index, so a walk makes no object for each step
it takes.

The table below is the median time of one question after the graph is loaded, on the jaffle_shop
example and on a generated graph of 50,000 columns in 2,500 models. Measured on a four-core Intel
Xeon cloud machine at 2.1 GHz with Python 3.12
(`uv run .kodex/scripts/query_benchmark.py --repeat 51 --reference REF`, which asks each question of
`konstruct/analysis/query.py` at the revision `REF` and of the current one by turns):

| Question | jaffle_shop before | after | 50,000 columns before | after |
|---|---:|---:|---:|---:|
| `impact` of a column | 0.21 ms | 0.08 ms | 8.5 ms | 1.5 ms |
| `impact` of a model that reaches 6,000 nodes | 0.42 ms | 0.17 ms | 129 ms | 43 ms |
| `trace` of a model | 0.16 ms | 0.06 ms | 1.4 ms | 0.4 ms |
| `query "what breaks if I change m0010"` | 0.40 ms | 0.22 ms | 127 ms | 44 ms |
| `describe` of a model | 0.62 ms | 0.51 ms | 0.18 ms | 0.06 ms |
| `define` of a term | 0.03 ms | 0.02 ms | 6.4 ms | 0.09 ms |
| `list` | 0.09 ms | 0.02 ms | 38 ms | 2.8 ms |
| suggestions for `custmers.amout` | 0.34 ms | 0.07 ms | 28 ms | 6.7 ms |

- `describe` on the example spends most of its time shortening SQL for display.
- `path` and `search` take the time they took before, since the walk and the ranking were already
  native. They take between 3 and 5 ms and between 5 and 7 ms on the 50,000 columns, and under 0.1 ms
  on the example.
- The index that walks and paths use comes with the graph as Konstruct reads it, so the first
  `impact` or `path` is as fast as the next.
- The first `search` or `query` builds the search index, about 70 ms on 2,000 models.
- Reading `graph.json` takes about 0.36 s at that size (see [Reading the graph](#reading-the-graph)),
  so a single CLI command still spends much of its time reading the graph. The MCP server, the Python
  API and `konstruct diff` and `conflicts`, which ask many questions of one graph, gain the most.

## Reading the graph

Every command reads `graph.json` first. Konstruct reads it in two passes:

1. The first pass finds where every token of the file starts, 64 bytes at a time, with the
   processor's vector instructions.
2. The second checks the JSON over those positions, and builds the index that walks and paths use
   straight from the file.

The nodes become Python objects at once. An edge becomes one only when something reads it, so a
command that asks one question makes only the edges its answer reaches. On the 2,000-model project,
whose `graph.json` is 29.7 MB (`uv run .kodex/scripts/benchmark.py 2000`):

| Step | Time |
|---|---:|
| Reading `graph.json` (`Graph.read`) | 0.36 s |
| The first impact after reading it | 0.7 ms |
| `konstruct impact m010.c01` in a fresh process | 440 ms of CPU time |
| `konstruct status` in a fresh process | 624 ms of CPU time |
| `konstruct search revenue` in a fresh process | 532 ms of CPU time |

- Making every edge a Python object, when a caller asks for all of them (`Graph.edges`, `to_dict`) or
  changes the graph, takes about 0.2 s more.
- `cargo bench --bench core` times the two passes without Python on a 45.5 MB `graph.json` of the
  same shape. Finding the tokens takes 35 ms, finding them and checking the JSON 70 ms, and the
  graph's shape and index from those another 65 ms.

## Writing the graph

A build writes `graph.json` once, and every command that changes the graph (`konstruct verify`,
`konstruct lock`) writes it again.

- Konstruct writes it straight from the graph, in one pass, with no intermediate copy of the data.
- Strings are escaped and integers turned into digits by routines written for each processor. Floats
  are the shortest digits that read back.
- The text is the one the graph has always been written as, byte for byte, whether the graph was
  built or read from `graph.json`.
- The file is put in place through a renamed temporary file, so a reader sees the old file or the new
  one. It is not synced to disk before the rename, so a crash of the machine (a crash of Konstruct is
  safe) can lose the new file.

`uv run .kodex/scripts/benchmark.py 2000` times both ways of writing the 30.1 MB `graph.json` of the
2,000-model project, in the second table:

- Writing the graph takes about 0.07 s.
- Converting it to plain data and encoding that, as it was written before, takes about 0.16 s.
- A build writes the file once, so it saves under 0.1 s of a cold build of 14 to 30 s. The viewer's
  data is still made from the graph's plain data, so a build gains no more than that.
- `tests/test_scale.py` writes the graph of a 2,000-model project with 15 columns per model (23 MB),
  and fails if that takes more than 0.6 s.

## JSON in and out

Beside `graph.json`, every build and command reads and writes JSON: the dbt manifest and catalogue,
the build's cache, the viewer's data, plugin data and every `--json` answer. The core reads it with
the reader of `graph.json` and writes it with the encoder of the graph's values
(`konstruct.core.jsonio`).

`uv run --with orjson==3.13.0 .kodex/scripts/json_benchmark.py --runs 21` builds the 2,000-model
project and times each case on its `graph.json` (38.5 MB) and dbt `manifest.json` (3.3 MB), one run of
each case in turn per round, beside orjson 3.13.0 and Python's `json`; the median of 21 rounds:

| File | Case | Konstruct | orjson 3.13.0 | `json` |
|---|---|---:|---:|---:|
| `graph.json` | Read (`loads`) | 176 ms | 233 ms | 251 ms |
| `graph.json` | Write (`dumps`) | 44 ms | 53 ms | 179 ms |
| `graph.json` | Write indented | 71 ms | 82 ms | |
| `graph.json` | Write with sorted keys | 52 ms | 53 ms | |
| `manifest.json` | Read (`loads`) | 13.4 ms | 12.3 ms | 21.2 ms |
| `manifest.json` | Write (`dumps`) | 4.2 ms | 5.1 ms | 19.8 ms |

- orjson's writes are timed as `jsonio` made them, bytes decoded to the `str` `jsonio.dumps`
  returns.
- `json.dumps` is timed with `ensure_ascii=False`, as Konstruct writes non-ASCII text as it is.

## Search by meaning

A build makes no index for search by meaning. The first search by meaning makes it, and saves it as
`vectors.bin` (see [Search by meaning](guide/search.md#search-by-meaning)). On the 2,000-model project:

| Step | Time |
|---|---:|
| Making the index, on a loaded graph with no `vectors.bin` | 4.6 s of CPU time, on up to eight threads |
| `konstruct search --meaning revenue` in a fresh process, reading `vectors.bin` | 1.9 s of CPU time, against 1.5 s for `konstruct search revenue` |
| Each search by meaning after the first in a process | 1.6 ms |

`vectors.bin` is 17.8 MB at that size. It holds the index and every node's blocks, so a process whose
graph is the one the file was made from reads them without computing them.

## Finding files

A build walks the repository once, on every CPU, and each input finds its files in that walk.

- The directories are read by a pool of threads, and put in name order afterwards, so the answer does
  not depend on which thread was first.
- Files are matched against suffixes, name patterns and `exclude` patterns as they are found.
- The record a build keeps of each file it read (size, times, device and inode), and of the folders
  beside it, is made in the same native code.
- On the 2,000-model project of `tests/test_scale.py` (four cores, a release build), the time spent
  finding files in an `--update` build fell from about 0.22 s to 0.016 s, the median of three builds,
  and the whole build from about 3.3 s to 2.8 s.
- On the 500-model project, discovery fell from about 55 ms to 6 ms.
- `.kodex/scripts/benchmark.py` prints the time to discover every input of each size it builds.
- The rest of an `--update` build is spent reading dbt's selectors for each Airflow task, building
  nodes and edges, writing graph.json, and the viewer's formulas.

## dbt manifests and Jinja

Konstruct reads `manifest.json` and `catalog.json`, and renders the Jinja of models dbt has not
compiled, in its native core, without making a Python object for any of the manifest. At 2,000
models:

| | Python reader and Jinja2 | Native core |
|---|---:|---:|
| Read the manifest and catalog into the graph | 0.60 s | 0.34 s |
| Render the Jinja of 2,000 models that dbt only parsed | 5.2 s | 0.03 s |
| Read that manifest and render it | 5.1 s | 0.07 s |
| `--update`, nothing changed | 6.4 s | 5.9 s |
| `--update`, one model edited | 5.8 s | 4.6 s |
| Agent hook, nothing changed | 6.0 s | 4.6 s |
| Agent hook, one model edited | 5.5 s | 4.2 s |

The renderer's output is the same text as Jinja2's on every model.
`uv run .kodex/scripts/benchmark.py 2000` measures the right column, and
`uv run .kodex/scripts/benchmark.py 2000 --oracles` the left, on the same machine.

## Proposing numbers

Whether a column is a number Konstruct proposes (an aggregate, a ratio of aggregates, a measure
column, a flag, or the largest or smallest of a measure) is read from one parse of its SQL, which
every test of it shares. A column records which of its relation's conditions shape it (`shaped_by`)
only when one does not.

On the 500-model project, on the same shared machine:

- `--update` with nothing changed takes 1.07 s, against 1.52 s with a parse for each test.
- After editing one model it takes 0.98 s, against 1.33 s.
- graph.html is 8.6 MB, against 8.8 MB.
- `uv run .kodex/scripts/benchmark.py 500` measures both.

## The world page

graph.html carries every metric of the world model, defined and proposed, for its
[The world map](guide/viewer.md#the-world-map). Each metric lists its columns by their ids, since the
page has every column's formula already.

On the map benchmark's 2,000-model project, of 25 columns a model, with an entity and a measure per
model as in [The ontology's questions](#the-ontologys-questions), the page draws 2,000 entities,
2,652 relationships and 4,000 metrics:

| | |
|---|---:|
| Listing the metrics for the page, during the build | 1.01 s |
| Size the metrics add to graph.html | 0.66 MiB |
| Laying out the entities | 132 ms |
| First frame, from opening the World page | 480 ms |
| First frame, from loading graph.html | 1.55 s |

The first frames are medians of five loads in headless Chromium, at 1600 by 1000.
`uv run .kodex/scripts/map_benchmark.py --world` measures them on your machine, and `--models` sets
the size.

## Comparing versions

`konstruct diff` and `konstruct release-notes` analyse each changed model's SQL before and after a
change. On the 2,000-model project, with a commit that changes 100 models:

| Command | Time |
|---|---:|
| `Project.diff` between the tag before the change and the change | 18.8 s |
| `Project.release_notes` since that tag | 19.3 s |

`uv run .kodex/scripts/history_benchmark.py` measures both on your machine, and `--models` and
`--changed` set the sizes.

## The timeline

`konstruct timeline` builds the project at each commit it reads. Measured on the 2,000-model
project, with a primary key on each model so each holds an entity, and four commits: the project, a
formula changed in one model, a key dropped from another, and a measure defined.

| Run | CPU time | Wall time |
|---|---:|---:|
| `Project.timeline`, the first run (four worlds built, nothing cached) | 30.9 s to 32.7 s | 38.0 s to 52.5 s |
| `Project.timeline` again, every world read from the cache | 2.3 s | 3.0 s to 3.7 s |

- CPU time counts Konstruct's process and the worker processes the builds start. The wall times were
  taken on a shared machine of four cores.
- The first commit the timeline builds analyses every model. Each commit after it is analysed only
  where its SQL differs.
- A property's formula is composed only where what it is computed from changed.
- `uv run .kodex/scripts/timeline_benchmark.py` measures both on your machine, and `--models` sets the
  size.

## Comparing worlds

`konstruct timeline` and `konstruct review` make the facts of a build's world (its entities,
relationships, properties and metrics, with a digest of each property column's composed formula) and
compare two of them. The digests and the comparison are done by the native core.

Measured on the 2,000-model project, with an entity and a measure in each model (30,150 columns,
2,000 entities and 4,000 metrics), against a world in which a tenth of the metrics changed, a tenth
were renamed, and some were added and removed. CPU time of the median of three runs, on a four-core
machine shared with other work:

| Run | Python | Core |
|---|---:|---:|
| The digest of every column's formula | 291 ms | 115 ms |
| `world_diff` of two worlds | 260 ms | 182 ms |
| `world_of` of the graph | 56.5 s | 54.5 s |
| `world_of` of the graph, no formula texts | 26.9 s | 28.4 s |

- `world_of` takes the same time as before: 56.5 s and 54.5 s are the same within the noise of a
  shared machine.
- Most of what `world_of` does is composing a formula's text and the conditions on a metric's rows
  (the explainer and the lineage pins), which is outside the core. Its time is that of the questions
  it asks.
- On `examples/jaffle_shop` (48 columns, 3 entities, 12 metrics) the digests take 0.1 ms,
  `world_diff` 0.1 ms and `world_of` 20 ms, as before.
- `uv run .kodex/scripts/world_facts_benchmark.py --models 2000 --old FILE` measures them on your
  machine, with `FILE` the module as an earlier commit has it. `--example` times
  `examples/jaffle_shop`.

## The pull request review

`konstruct review` builds the project at the base and at the head, as the timeline builds a commit,
and compares their worlds. `konstruct verify --effect --base REF --seeds` then builds, at both
sides, the measured model and every model on its way from the project's seeds.

Measured on the 2,000-model project, with the tables its first ten models read as seeds of 500 rows
each, and a change to the formula of a model three quarters of the way down. Each was run once with
no cache, as in CI, on a four-core Intel Xeon cloud machine shared with other work:

| Run | CPU time | Wall time |
|---|---:|---:|
| `Project.review` against the commit before | 24.5 s | 14.3 s |
| `Project.review_effect(seeds=True)`: the review again, and the data effect | 25.6 s | 15.8 s |

`uv run .kodex/scripts/review_benchmark.py` produced these, one run after the other in one process,
and measures both on your machine. `--models` and `--rows` set the size.

## A commit's files

Building the project as it was at a commit (the timeline, the gate's base) writes the commit's files
to a directory.

- Git is run for the listing and the blobs.
- The Rust core reads the listing, follows the commit's links, tells data files from Git LFS
  pointers, and works out what to write or remove against the tree written before.
- `uv run .kodex/scripts/snapshot_benchmark.py --ref v0.13.53` times it against the Python it
  replaced (`konstruct/engine/snapshot.py` at that tag, loaded from a temporary file), the best of
  three runs, with the answers and the files written checked equal first.
- The first two rows replace git with a table, so they time the listing and the deciding. The others
  run git on a repository of 20,000 files.

| Job | Python | Core | Speedup |
|---|---:|---:|---:|
| Updating a tree of 200,000 files to the next commit | 717 ms | 351 ms | 2.0x |
| Writing a new tree of 20,000 files | 1.03 s | 1.11 s | 0.9x |
| Updating a tree of 20,000 files, with git | 45 ms | 22 ms | 2.1x |
| Writing a new tree of 20,000 files, with git | 581 ms | 604 ms | 1.0x |

Writing a new tree is bound by the disk: the same files are created by the same calls in both, so
the time is the same. The rows that write files vary by up to a factor of three from run to run.

## Conflicts and the gate

`konstruct conflicts` compares every two columns that appear to be one idea.

- What it compares of each column (its formula composed down to source, the keys of the filters and
  joins on its route, what depends on it downstream, and the aggregate it applies last) is worked out
  once per column, so each pair costs one comparison of two formulas.
- Of each pair, only one whose two values are made of a source column in common is read further for
  its kind: the filters each side counts by, conjunct by conjunct, and its grain. So the pairs that
  share only a name, most of them, cost one comparison of two formulas.
- Each condition is parsed once. One of more than 50,000 characters (a generated list) is compared by
  its text alone.
- The gate's own rule reports only conflicts of a column the change alters. So `konstruct gate`, the
  MCP `gate` tool and the coding agent hook compare only the pairs with such a column, and their cost
  grows with the change, and not with the number of pairs.
- When a plugin's gate check runs, the gate finds every conflict, as the check is given them all.

The table is measured on a repository of SQL tables with the same five measures, each table reading
its own source, so that every two tables conflict on every measure
(`uv run .kodex/scripts/benchmark.py --tables 100 400`). The gate's checks are timed after an edit to
one measure of one table, given the diff. In CPU time:

| Tables | Conflicts | `conflicts` | Gate checks |
|---:|---:|---:|---:|
| 100 | 24,750 | 0.99 s | 0.17 s |
| 400 | 399,000 | 12.66 s | 0.44 s |

- On the 2,000-model project of the first table, `conflicts` over every candidate column takes 0.85 s
  of wall time after the graph is loaded (`uv run .kodex/scripts/benchmark.py 2000`).
- `konstruct conflicts` then shows what it found in `graph.html` and `explain.json`.
- The gate's copy of the graph, which the MCP `gate` tool and the coding agent hook bring up to date,
  holds no `graph.html`, `REPORT.md` or `ontology.yml`.

### The gate's base graph

When a sensitive term binds nothing, as a term bound to a column only the warehouse knows does in a
build from files alone, the gate builds the graph of the base to compare marks (see
[The gate](guide/sensitivity.md#the-gate)).

- It keeps that graph in the user's cache directory (`$XDG_CACHE_HOME/konstruct/base`, otherwise
  `~/.cache/konstruct/base`, `~/Library/Caches/konstruct/base` or `%LOCALAPPDATA%\konstruct\base`), by
  repository, commit and project, for the gates that follow on the same machine.
- In CI (`CI` or `GITHUB_ACTIONS` set), the gate keeps nothing and builds the base each time it needs
  it.

On the 2,000-model project with such a term, from files alone and with no change
(`uv run .kodex/scripts/gate_base_benchmark.py`):

| Step | Time |
|---|---:|
| Building the graph of the base | 15.2 s |
| The first gate on a base, which builds it | 23.4 s |
| Each gate after it on the same base, which reads the kept graph | 5.5 s |

These measurements are on a four-core Intel Xeon cloud machine at 2.3 GHz with Python 3.12.

## Checking semantic layers

`konstruct conform` is measured on a Snowflake semantic view with a table, a primary key, two
dimensions and a metric for each model of the generated projects (a `SUM` of one column per model,
each model reading the one before).

- The time covers reading the statement, composing every metric through the graph, and giving every
  verdict. The ontology is derived once and is not in the time.
- The gate rule is `platform-definition-differs` on the `conform.json` of two such views, whose
  metrics each conform to the other's. It reads both files and checks twice as many metrics again,
  deriving the ontology and the formulas afresh.
- The gate rule does this only when the recorded document lists a metric that conformed.

| Models | Metrics checked | `konstruct conform` | Gate rule (2 views) |
|---:|---:|---:|---:|
| 500 | 500 | 0.33 s | 1.1 s |
| 2,000 | 2,000 | 1.6 s | 4.6 s |

- These are medians of seven runs on 4 cores.
- `uv run .kodex/scripts/benchmark.py 2000` measures both with the rest.
- `uv run .kodex/scripts/profile_conform.py 2000` shows where the time of `konstruct conform` goes:
  reading each metric's expression and binding it to the graph, then the formulas, then the native
  judge.
- The conditions on the rows a metric reads are gathered only when something is held to them (a
  required filter, or another implementation of the same concept).
- What the code computes is written out only for the metrics that differ.

## The ontology's questions

The generated projects have no keys or measures. So the benchmark gives each model of the 2,000-model
project an entity, with a primary key on its first column under an enforced contract, and a measure,
a `SUM` around its third. The ontology then has 2,000 entities and 2,652 relationships, and `metric`
lists 4,000 proposals: a sum and an entity count for each model.

| Question | Time |
|---|---:|
| Deriving the ontology | 0.52 s |
| `metric`, every metric | 1.48 s |
| `metric` of one column | 499 ms |
| `entity` of one model's entity | 30.2 ms |
| `relate` across 11 relationships | 11.2 ms |
| `compile-metric` of one column's metric, by a property 11 relationships away | 328 ms |

- The times of `metric`, `entity`, `relate` and `compile-metric` do not include deriving the
  ontology.
- Most of the time of `compile-metric` is finding the metric, as `metric` of one column does.
- A `konstruct entity`, `metric`, `relate` or `compile-metric` command derives the ontology and then
  answers, so it takes both.
- The Python API and the MCP server keep the ontology they derive, and derive it again only when the
  graph changes: when `graph.json` is reread, a node or an edge is added, or `meta` changes, as
  `konstruct verify` changes it. Their first question, and the first after a change, takes both.
- A script that edits a node or an edge in place calls `graph.changed()`, as every query's index
  needs.
- A question about one metric reads the SQL only of columns the name could mean, and composes the
  formula of those it finds.
- `uv run .kodex/scripts/benchmark.py 2000` measures them with the rest, and `tests/test_scale.py`
  checks them on 300 models.

## Data contracts

On the 2,000-model project of [The ontology's questions](#the-ontologys-questions), `export odcs`
writes a contract for each of its 2,000 models. `contract check` reads those contracts back and tests
them against the graph, with the ontology already derived:

| Step | Time |
|---|---:|
| `export odcs`, every contract | 1.4 s |
| `contract check` of those contracts (2,000 contracts, no findings) | 2.0 s |

`uv run .kodex/scripts/benchmark.py 2000` prints both in its table of contracts.

## The definition atlas

`konstruct benchmark` reads the features of each metric's definition (a Python read of its SQL's
syntax tree). The native core matches, clusters and compares them against the atlas of 769 projects, 380 concepts and 3747 definitions (166 KiB, gzipped).

On `examples/jaffle_shop` (12 metrics), as the median of fifteen runs on a four-core machine that
other work shared:

| Run | Time |
|---|---:|
| The features of every metric | 11.1 ms |
| `atlas_benchmark` of its metrics, reading the atlas | 11.5 ms |
| `atlas_benchmark` of 1,000 metrics, reading the atlas | 203 ms |
| `atlas_benchmark` of 10,000 metrics, reading the atlas | 2.03 s |

`uv run .kodex/scripts/atlas_benchmark.py` produced these and measures them on your machine.

## Joins found in the data

`konstruct joins` reads the values of every column once, and sketches each in the core: the 2,048
smallest hashes of its distinct values. It then compares the pairs that pass the kind, key,
cardinality, range and probe tests.

`uv run python .kodex/scripts/joins_benchmark.py tpch tpcds jaffle` builds each dataset with no
declared keys, runs `Project.joins`, and scores the proposals against these foreign keys:

- those of the TPC specifications (single-column ones; composite keys are not counted);
- the two of jaffle_shop's seeds that its tests declare.

TPC-H and TPC-DS are DuckDB's `tpch` and `tpcds` extensions at scale factor 0.1, read in full
(`--rows 0`), on 4 shared cores.

| Dataset | Columns | Pairs of a kind that can join | Compared in full | Reading values | Search |
|---|---:|---:|---:|---:|---:|
| jaffle_shop seeds | 11 | 15 | 10 | 1 ms | 3 ms |
| TPC-H | 48 | 522 | 213 | 3.4 s | 12 ms |
| TPC-DS | 334 | 5,696 | 1,865 | 3.8 s | 19 ms |

Agreement with the declared foreign keys, with names scoring and from the data alone, at each lowest
confidence:

| Dataset (declared) | Confidence | With names: proposed, precision, recall | Data only: proposed, precision, recall |
|---|---|---:|---:|
| TPC-H (9) | high | 7, 1.00, 0.78 | 1, 1.00, 0.11 |
| TPC-H | medium | 10, 0.90, 1.00 | 9, 0.89, 0.89 |
| TPC-H | low | 41, 0.22, 1.00 | 41, 0.22, 1.00 |
| TPC-DS (103) | high | 13, 0.92, 0.12 | 0, none, 0.00 |
| TPC-DS | medium | 60, 0.65, 0.38 | 52, 0.62, 0.31 |
| TPC-DS | low | 871, 0.10, 0.84 | 871, 0.10, 0.84 |
| jaffle_shop seeds (2) | medium | 3, 0.33, 0.50 | 3, 0.33, 0.50 |
| jaffle_shop seeds | low | 9, 0.22, 1.00 | 9, 0.22, 1.00 |

- A proposal that is not a declared foreign key is often a true containment. These schemas number
  their keys from 1, so the key of one table holds every column of smaller integers, and `low` lists
  them all.
- The recall that `low` does not reach in TPC-DS comes from tables of a row or two at this scale (a
  column with one distinct value cannot be judged), and from keys much larger than the sketch that
  few distinct values refer to.

### Against exact intersection

The exact approach on the same columns reads the distinct values of every column into Python sets,
and intersects each unique column with every column of the same kind.

- Its intersections take 0.08 s on TPC-H (438 pairs) and 0.45 s on TPC-DS (4,590 pairs).
- The search over sketches takes 12 ms and 19 ms, and its pruning compares 213 and 1,865 pairs in
  full.
- Reading the values, which both approaches do, takes about 4 s here and dominates.
- A sketch holds at most 2,048 hashes whatever the column's size, where the sets hold every distinct
  value.
- Times are one run on a machine shared with other builds.

## Why a metric moved

`.kodex/scripts/whymoved_benchmark.py` measures `konstruct whymoved` on plain SQL (no dbt).

- The data is `raw.orders` and `raw.payments` of the sizes below, and `reporting.order_revenue`, one
  row per order with the money received for it, a left join and a `GROUP BY`.
- The metric is `order_revenue.revenue` from one week to the next, with five source columns as
  dimensions (400 cells).
- The gift card payments stop after the Tuesday, and the web coupon payments are halved in the second
  week.
- The time is the whole command in wall-clock time, the median of three runs, on a four-core cloud
  machine with Python 3.12. It covers copying each source into the sandbox (the orders for the two
  weeks alone, since their date is the metric's time column), profiling its columns, the query that
  sums the metric by cell and period, the split of the change, the search over the segments and each
  segment's path.
- The Rust core's part, the arithmetic and the search over the cells, is listed apart.
- For comparison, one slice, the sum by payment method for the two weeks, is a single DuckDB query on
  the warehouse. It answers none of what the decomposition does.

| Payments | Orders | `konstruct whymoved` | of it, the Rust core | One slice by method |
|---:|---:|---:|---:|---:|
| 1,000,000 | 500,000 | 0.79 s | 6.9 ms | 0.06 s |
| 10,000,000 | 5,000,000 | 5.55 s | 9.2 ms | 0.65 s |

- Both sizes find the gift card method first and the halved web coupon orders second, and the
  segments carry 90% and 97% of the movement of the cells.
- The time is in reading the sources and summing the rows, which grow with them. The cells, and with
  them the search, stay the same size.
- `uv run .kodex/scripts/whymoved_benchmark.py --work DIR 1000000 10000000` measures it on your
  machine.

## Query history and usage

The counts of `[usage]` (runs and distinct users per column) and the query texts of
`konstruct check-sql --history` are worked out in the Rust core.

- Rows are counted as they arrive, and each distinct query text is parsed once.
- Its columns are counted by number.
- `uv run .kodex/scripts/usage_benchmark.py --ref v0.13.52` times the core against the Python it
  replaced (`konstruct/inputs/usage.py` at that tag, loaded from a temporary file).
- The data is 500,000 history rows of 5,000 distinct texts and 800 users, with the parser a lookup so
  that the counting is what is timed.
- The best of five runs, and the answers are checked equal before they are timed.

| Job | Python | Core | Speedup |
|---|---:|---:|---:|
| Counting runs and users per column of 500,000 rows | 1.92 s | 0.46 s | 4.2x |
| Splitting 500,000 history rows into texts shown and runs withheld | 0.48 s | 0.50 s | 1.0x |
| Building the five queries the readers send, 20,000 times each | 0.13 s | 0.10 s | 1.3x |

- Splitting history rows takes the same time: almost all of it is building one `HistoryQuery` per row
  in Python, in both versions. A history holds at most `--limit` rows (5,000 by default).
- In a build the counting is dominated by sqlglot parsing each distinct BigQuery text, which is not
  part of these numbers.

## Seed files

The seeds that `konstruct verify --conflicts` and `--why` read from their CSV files are found, opened
and copied to a private directory in the Rust core.

- Each path is checked, and each directory on the way is opened without following a link.
- A file is copied in chunks, so a seed costs a buffer and not its size.
- `uv run .kodex/scripts/seedfiles_benchmark.py --ref v0.13.53` times the core against the Python it
  replaced (`konstruct/analysis/seedfiles.py` at that tag, loaded from a temporary file).
- The data is 3,000 seeds, and four CSV files of 64 MB each read into DuckDB.
- The best of five runs (the best of three, each in its own process, for loading), and the answers are
  checked equal before they are timed.

| Job | Python | Core | Speedup |
|---|---:|---:|---:|
| Finding 3,000 seeds in a graph | 33 ms | 13 ms | 2.6x |
| Reading one 64 MB seed file | 60 ms | 57 ms | 1.0x |
| Loading four 64 MB seeds into DuckDB | 0.96 s | 0.72 s | 1.3x |

- Reading one file whole takes the same time: it is the cost of the disk and of the `bytes` it
  returns, in both versions.
- Loading is mostly DuckDB parsing the CSV. The core saves the copy of each file through Python's
  memory, and the process peaks at about 350 MB where it peaked at about 405 MB.

## Terminal layout

The text every command prints (styled runs, display widths, tables, trees, wrapping and SQL
highlighting) is laid out in the Rust core, and `konstruct.interfaces.layout` names it.

- Widths follow Python's `unicodedata` of Python 3.12 (Unicode 15.0.0), from tables the core carries.
- `uv run .kodex/scripts/layout_benchmark.py --ref v0.13.53` times the core against the Python it
  replaced (`konstruct/interfaces/layout.py` at that tag, loaded from a temporary file) on 20,000
  rows.
- The best of five runs, and the outputs are checked equal before they are timed.

| Job | Python | Core | Speedup |
|---|---:|---:|---:|
| Building 20,000 lines of four runs | 46 ms | 29 ms | 1.6x |
| A plain table of 20,000 rows and 6 columns | 25 ms | 22 ms | 1.1x |
| The same, with half its cells as `(text, role)` pairs | 29 ms | 21 ms | 1.3x |
| A coloured table fitted to 120 columns | 343 ms | 133 ms | 2.6x |
| A tree of 5,000 nodes on a terminal | 68 ms | 24 ms | 2.8x |
| Highlighting 2,000 SQL statements | 529 ms | 327 ms | 1.6x |
| Wrapping 4,000 words to 200 columns | 2.3 s | 0.19 s | 12x |

- A plain table, the one written to a pipe, is barely faster for strings: most of its time is
  converting each cell between Python and the core.
- Reading `Text.parts` of a long text is slower than the list it was (about 0.2 times the speed),
  since each read builds the list again from the core's runs.
- Highlighting still calls Python for the statements that carry a formula.

## Loaders

- Recognising which loader landed each table checks a table only against the marks its own columns
  could satisfy.
- On 50,000 warehouse relations of twelve columns each, one in ten landed, detection takes about
  0.05 s of CPU, and the whole landing step about 1 s, most of it reading each relation's columns
  from the graph (`test_detection_over_fifty_thousand_relations_stays_fast` in
  `tests/test_loaders.py`).
- Finding loader configuration files reads each Python, YAML, JSON, Terraform and `.properties` file
  once, and parses only those whose name and text show a known format: about 0.2 s of CPU over 3,000
  files (`test_discovery_over_thousands_of_files_stays_cheap` in `tests/test_ingestion.py`).

## Airflow and Dagster files

Konstruct finds the files that declare Airflow DAGs or Dagster definitions by looking at the bytes of
every candidate file for the words that mark them. It reads each file it finds without importing it.

`uv run .kodex/scripts/orchestrator_benchmark.py` measures both on a generated repository of 2,000 DAG
files, 500 Dagster definition files and 5,000 other files (one in twenty mentions Airflow without
defining a DAG). Each step is the median of five runs; the script's arguments set the sizes.

| Step | Time |
|---|---:|
| Looking at the 7,500 files to see which hold DAGs or Dagster definitions | 0.05 s |
| Reading the 2,000 DAG files (12,000 tasks) | 0.28 s |
| Reading the 500 Dagster files (1,000 assets) | 0.013 s |

- Listing the files, which takes about 0.5 s and is done once for DAG files and once for Dagster
  files, is the largest part of finding them.
- The look at a file's bytes runs at about 20 GB/s on a megabyte of source
  (`cargo bench --bench core scan`).

## Data Factory and SSIS

Konstruct reads Data Factory, Synapse and Fabric pipelines as JSON, and SSIS packages as XML, without
running them. `uv run .kodex/scripts/microsoft_benchmark.py` generates:

- 500 pipelines, each with a Copy activity, a Mapping Data Flow of two sources, a derived column, a
  join and an aggregate, a stored procedure, a script and a ForEach, with their datasets (3,005
  files);
- 500 SSIS packages, each a data flow of a SQL command source, a derived column, a lookup, an
  aggregate and a destination, between two Execute SQL Tasks.

It gives the median of five runs. Reading is the plan of every file from its text. The build is
discovery, reading, and applying the plans to the graph (the lineage of every written column).

| Input | Reading | Per second | Build | Per second |
|---|---:|---:|---:|---:|
| 500 pipelines (3,000 activities) | 0.114 s | 4,400 | 1.71 s | 292 |
| 500 packages (1,500 tasks) | 0.094 s | 5,300 | 0.40 s | 1,250 |

## Alteryx and Informatica

Alteryx workflows and Informatica PowerCenter exports are read by the Rust core into SQL, which the
build analyses for columns, lineage and formulas as it does any SQL.

`uv run .kodex/scripts/flow_benchmark.py` generates:

- 500 workflows: the two bundled ones with their own table names, 3.4 MB of XML;
- 500 mappings in 10 exports, each with a source qualifier with a SQL override, an expression, a
  lookup, a filter, an aggregator and a target, 2.3 MB of XML.

It reports the median of five runs of the read and of three cold builds, on the four-core Intel Xeon
cloud machine at 2.3 GHz with Python 3.12.

| | Rust read alone | Whole cold build |
|---|---:|---:|
| 500 Alteryx workflows | 0.095 s (5,200 workflows/s) | 17.8 s (28 workflows/s) |
| 500 Informatica mappings | 0.089 s (5,600 mappings/s) | 4.7 s (107 mappings/s) |

The read is a small part of a build. Most of the time is the analysis of the SQL it produces, which
has one query for each tool or transformation.

### Bounds on the SQL a file makes

The SQL a file makes is bounded, whatever the file holds, and the same command reports it.

- Fields of one Formula tool that read each other are steps of their own, up to 64 steps. A chain
  deeper than that is read as opaque, with lineage to the fields it starts from.
- A Formula tool of 20 fields that each read the one before twice makes 2,242 bytes of SQL. Of 1,000
  fields that each read the one before, 48,122 bytes. Of 10,000 fields, 399,122 bytes (read in
  0.029 s).
- The whole build of the 1,000-field tool takes 1.31 s.
- A Formula tool of more than 10,000 fields is opaque.
- An Informatica transformation whose expressions pass 4 KiB is a step of its own. So a chain of
  8,000 Expression transformations that each read the one before eight times makes 6,767,506 bytes,
  read in 0.203 s.
- A port that would be over 8 KiB of SQL is cut, with a warning.
- A file that would make more than 32 MiB of SQL is refused.
- Reading a workflow costs in proportion to its tools: 8,000 tools in a chain are read in 0.039 s.

## Reading Terraform

The Terraform files of Airbyte and Fivetran resources are read by one reader in the Rust core.

- It turns blocks, arguments, strings, heredocs, lists and objects into values, and keeps what
  Terraform would evaluate (references, calls, conditionals, `for` expressions) as text.
- It builds the values with the interpreter's lock released, so files can be read from several
  threads.
- `uv run .kodex/scripts/hcl_benchmark.py` generates a Terraform tree in files of 100 resources: per
  pipeline, an Airbyte source, destination and connection with six streams, and a Fivetran connector
  and schema configuration, with heredocs, interpolation and expressions among them. It times reading
  every file in one thread.
- The table is the median CPU time of reading all the files, over five runs (three for the Python
  reader at 10,000 resources).
- `--old-hcl PATH` adds a `hcl.py` to time as well, here the Python reader on main at 6aa3f44:

```
git show 6aa3f44:konstruct/inputs/hcl.py > /tmp/old_hcl.py
uv run .kodex/scripts/hcl_benchmark.py --old-hcl /tmp/old_hcl.py
```

| Resources | Files | Size | Reader | Time | MB/s | Time, against the core |
|---:|---:|---:|---|---:|---:|---:|
| 200 | 2 | 0.13 MB | the core | 2.6 ms | 51 | 1.0x |
| 200 | 2 | 0.13 MB | Python reader | 105.6 ms | 1.3 | 40x |
| 10,000 | 100 | 6.77 MB | the core | 171 ms | 40 | 1.0x |
| 10,000 | 100 | 6.77 MB | Python reader | 5.15 s | 1.3 | 30x |

- A file is at most 2 MB in a build, so a file costs a few milliseconds.
- The core refuses blocks and expressions nested more than 1,000 levels deep, which a file reports as
  nested too deeply, and a text of more than 16 MiB.

## Reading YAML

Every YAML file Konstruct reads, a dbt project's schema files first among them, goes through one
reader in the Rust core.

- It reads YAML as PyYAML's safe loader did (YAML 1.1), and builds the Python values itself.
- It releases the interpreter's lock while it scans, so files can be read from several threads.
- `uv run .kodex/scripts/benchmark.py --yaml 2000` times the readers on the schema files of 2,000
  models of 20 columns each: descriptions, tests with arguments, tags, anchors and a merge key in
  every model, 40 files of 13.5 MB.
- Each reader is one thread. The time is the CPU time of reading all the files, the best of five runs
  (one for the readers in Python), on the bytes of the files already read.
- `--old-yamlio PATH` adds a `yamlio.py` to time as well, here the one on main at d08c73d, which read
  through PyYAML's pure Python loader:

```
git show d08c73d:konstruct/core/yamlio.py > /tmp/old_yamlio.py
uv run .kodex/scripts/benchmark.py --yaml 2000 --old-yamlio /tmp/old_yamlio.py
```

| Reader | CPU time | MB/s | Time, against the core |
|---|---:|---:|---:|
| `yamlio.load`, the core | 0.21 s | 63 | 1.0x |
| `yamlio.load` before the core | 18.7 s | 0.7 | 87x |
| PyYAML, `SafeLoader` | 16.9 s | 0.8 | 79x |
| PyYAML, `CSafeLoader` (libyaml) | 3.8 s | 3.5 | 18x |

`CSafeLoader` is the fastest reader of YAML for Python besides the core.

## Private data handshake

`.kodex/scripts/handshake_benchmark.py` runs the whole handshake through the native core on two
sides of the same number of email addresses, half of them shared. It checks that the count (and with
`--sum`, the total) is the overlap.

Measured on a four-core Intel Xeon cloud machine at 2.3 GHz with two worker threads
(`KONSTRUCT_HANDSHAKE_THREADS=2`), with a bucket of one so that no padding is added.

| Per side | Start | Answer | Finish | Offer | Answer file | SHA-256 sets, for comparison |
|---:|---:|---:|---:|---:|---:|---:|
| 100,000, count only | 2.5 s | 4.8 s | 2.6 s | 4.3 MB | 8.5 MB | 0.08 s |
| 1,000,000, count only | 20.2 s | 37.9 s | 20.1 s | 42.7 MB | 85.3 MB | 0.94 s |
| 100,000, with a sum | 2.0 s | 6.2 s | 2.5 s | 4.3 MB | 17.1 MB | 0.08 s |
| 1,000,000, with a sum | 20.1 s | 63.6 s | 27.4 s | 42.7 MB | 170.7 MB | 0.89 s |

- With a sum, the answerer reads the total from the receipt in about a second at either size.
- The last column is the time to intersect two sets of SHA-256 digests of the same addresses in
  Python, which is what a handshake would be if each side sent hashes. It is faster, and it is not
  private, because a digest can be tested against any guessed address.
- Blinding costs about 40 microseconds of a core for each identifier at each step, from a single run
  of each.

```bash
KONSTRUCT_HANDSHAKE_THREADS=2 uv run .kodex/scripts/handshake_benchmark.py 100000 1000000
KONSTRUCT_HANDSHAKE_THREADS=2 uv run .kodex/scripts/handshake_benchmark.py 100000 1000000 --sum
```

## Collateral pledge check

`.kodex/scripts/pledge_benchmark.py` runs `konstruct pledge` end to end, as the CLI does, on two
synthetic auto-loan books of the same number of vehicles, with 40% of the first book's VINs also in the
second. Each step reads its CSV file, and both lenders sign the receipt. The script checks the count,
the answerer's total and, with `--reveal-matches`, the starter's rows against a plain computation over
both books, and that no VIN is in a file sent.

Measured on a four-core Intel Xeon cloud machine at 2.3 GHz with the default threads (four), with a
bucket of 100 and the amounts advanced sent.

| Per lender | Shared | Offer | Answer | Finish | Countersign | Total | Offer file | Answer file |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1,000 | 400 | 0.23 s | 0.07 s | 0.02 s | 0.48 s | 0.80 s | 43 kB | 171 kB |
| 10,000 | 4,000 | 0.14 s | 0.37 s | 0.14 s | 0.47 s | 1.12 s | 427 kB | 1,707 kB |
| 70,000 | 28,000 | 0.88 s | 2.53 s | 1.02 s | 0.49 s | 4.92 s | 2,987 kB | 11,947 kB |
| 70,000, with consent to reveal matches | 28,000 | 1.08 s | 2.53 s | 1.04 s | 0.51 s | 5.16 s | 2,987 kB | 11,947 kB |

- The countersign step is mostly reading the total back from its encryption, which costs the same at
  every size.
- Verifying the receipt takes under a millisecond.

```bash
uv run .kodex/scripts/pledge_benchmark.py 1000 10000 70000
uv run .kodex/scripts/pledge_benchmark.py 1000 10000 70000 --reveal-matches
uv run .kodex/scripts/pledge_benchmark.py 1000 --demo
```

## Verifiable metrics

`uv run .kodex/scripts/proof_benchmark.py 1000000 100`:

- builds a plain SQL project with an Airflow DAG over a DuckDB file of 1,000,000 payments and 500,000
  orders;
- proves `revenue.total_revenue` (555,557 contributing input rows, each with the payment and order
  rows behind it);
- checks the proof, asks for a sample of 100 leaves and 100 points of the total amount, opens it and
  checks the openings.

One run on 4 shared cores of a 2.3 GHz Xeon:

| Step | Time |
|---|---:|
| `konstruct prove`, in all | 41.8 s |
| of which the read-only query for the rows | 13.6 s |
| of which encoding the rows in the canonical form | 12.3 s |
| of which checking each row against its share and filters, salting it and building the Merkle sum tree | 13.7 s |
| `konstruct audit PROOF` (structure, id, derivation, sum tree) | under 0.01 s |
| `konstruct prove --open` for 100 leaves and 100 points | 3.8 s |
| `konstruct audit --data` for those openings | 0.02 s |

- The proof file is 3.0 kB at any size.
- The data file the holder keeps, with every committed row and its salt, is 213 MB at this size.
- An audit reads only the proof, so it takes the same time at any size.
- Opening a sample reads the data file once. Checking it reads the opened rows and their paths, about
  20 hashes each.

## Diligence packs

`uv run .kodex/scripts/diligence_benchmark.py 1000 10000 100000` builds the subscription company of
the tests for 1,000, 10,000 and 100,000 customers: plain SQL files and an Airflow DAG over a DuckDB
file of 21 months of invoice lines, and a snapshot of each customer's recurring revenue now and twelve
months before.

- It packs the company with `--no-model`: the seven standard KPIs mapped, three months of each
  computed, proven and signed, 21 proofs in all.
- It verifies the pack without data, asks for a sample of 30 rows and 30 points of the amount of each
  proof, has the company open them, and verifies the answers.
- One run of each size on 4 shared cores of a 2.3 GHz Xeon.

| Customers | Invoice lines | Committed rows | `diligence pack` | of which proving | `verify` | `open` the sample | `verify --data` |
|---:|---:|---:|---:|---:|---:|---:|---:|
| 1,000 | 12,835 | 15,260 | 2.09 s | 1.90 s | 0.04 s | 0.12 s | 0.08 s |
| 10,000 | 128,196 | 150,424 | 8.97 s | 8.75 s | 0.03 s | 0.73 s | 0.09 s |
| 100,000 | 1,283,489 | 1,499,925 | 85.3 s | 84.8 s | 0.03 s | 7.09 s | 0.10 s |

- Packing is proving, and grows with the committed rows, as `konstruct prove` does.
- Mapping, binding the columns the deviations read, and writing the pack take under 0.3 s at every
  size.
- The pack is 225 kB at every size, so the counterparty's verify takes the same time at any size.
- The committed rows the company keeps are 4.8 MB, 46.6 MB and 467.7 MB.

## Assurance

`uv run .kodex/scripts/assure_benchmark.py 1000 10000 100000` builds the company of the tests for
1,000, 10,000 and 100,000 invoices: plain SQL files and an Airflow DAG over a DuckDB file of a
customer master, invoices, the journal, cash receipts, the receivables ledger and deferred revenue.

- The bank and the customers confirm cash receipts and receivables through the handshake.
- It runs `assure run --no-model` at a materiality of 1% of revenue, signed: five lines and two
  evidence populations proved, a sample of 300 items drawn and vouched, the journal tested and both
  lines reconciled.
- It verifies the audit without the data.
- One run of each size on 4 shared cores of a 2.3 GHz Xeon.

| Invoices | Journal lines | Rows in the five lines | `assure run` | of which proving | of which journal tests | of which sampling | of which reconciling | `assure verify` |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1,000 | 3,616 | 2,042 | 1.88 s | 0.67 s | 0.13 s | 0.03 s | 1.02 s | 0.05 s |
| 10,000 | 35,942 | 20,042 | 6.09 s | 3.63 s | 1.31 s | 0.10 s | 1.01 s | 0.06 s |
| 100,000 | 358,574 | 200,042 | 50.5 s | 36.8 s | 11.5 s | 0.79 s | 1.34 s | 0.07 s |

- The run is mostly proving, which grows with the committed rows, as `konstruct prove` does. The
  journal's lines are committed too.
- The journal tests read and open the committed journal once.
- Reconciling is mostly the handshake reading back the two matched totals, each a discrete
  logarithm, which costs the same at every size.
- The sample has the same size at every size, since materiality is a share of revenue. So the audit
  directory grows only with the flagged lines: 1.46 MB, 1.77 MB and 2.05 MB. The checker's verify
  takes the same time at any size.
- The committed rows the company keeps are 2.7 MB, 26.4 MB and 264.1 MB.
- The two confirmations, both sides of both handshakes, take 0.30 s, 0.84 s and 5.56 s.
- `cargo test assure::scale` checks that the sample's selection and projection and the journal tests
  are linear: ten times the items or lines take less than forty times as long.

## A synthetic twin

`konstruct twin` draws its tables in the Rust core, one thread for each column or slice of rows (at
most four), from a counter-based generator. So the same seed gives the same twin whatever the number
of threads.

`uv run .kodex/scripts/twin_benchmark.py 10000000`:

- makes a twin of 10,000,000 rows (a tenth customers, three tenths orders and six tenths order lines
  of the plain SQL and Airflow example) into DuckDB, first with no target, then with two targets: a
  sum over orders, and the customers counted;
- then draws tables of the same shapes with two generators anyone can write: a loop over rows with
  Python's `random` (run on a tenth of the rows), and numpy drawing whole columns, which the script
  also loads into DuckDB.

It is a release build on four shared cores. The phases are in the report's `seconds`:

| Phase | No target | Two targets |
|---|---:|---:|
| Calibrate (solver, with its pilot draws and SQL) | 0 | 4.6 s |
| Generate | 0.89 s | 0.57 s |
| Check keys, foreign keys and ranges | 0.64 s | 0.55 s |
| Write to DuckDB | 4.6 s | 2.6 s |
| Whole twin | 6.3 s | 9.5 s |

| Generator, 10,000,000 rows | Rows per second |
|---|---:|
| Konstruct, drawn | 11,200,000 |
| Konstruct, from the plan to the DuckDB file, checked | 1,590,000 |
| numpy, drawn (no key, foreign key or target enforced) | 30,600,000 |
| numpy, drawn and loaded into DuckDB | 11,900,000 |
| Python loop over rows with `random` | 1,110,000 |

- Konstruct is faster than a loop over rows, and slower than numpy drawing bare columns. It writes
  the twin through CSV into DuckDB and checks every key, foreign key and range, which numpy does not.
- The solver draws pilots of at most 40,000 rows, whatever the size of the twin or the parameters it
  tries, and scales what it measures. A twin of at most 2,000,000 rows that is still short of a
  target is measured once more on the whole twin.
- The two targets were reached within the default tolerance of 0.5%: 30,000,000 asked and 29,894,476
  achieved (0.35% under), and 1,000,000 customers (999,942 achieved).
- The times vary between runs on a shared machine.

## Simulating a decision

`uv run .kodex/scripts/simulate_benchmark.py 1000000` runs
`konstruct simulate "raw.orders.amount *= 1.05 where status = 'completed'" --runs 5` on the plain SQL
and Airflow example, with 1,000,000 rows in each table that refers to no other (2,000,000 orders). It
then makes the same change to one twin with the Rust core, and with an `UPDATE` in DuckDB over the
same decimal column. It is a release build on four shared cores.

| Rows in each table that refers to no other | Whole command, 5 runs, 31 metrics | Making the twin | Ten model runs and the metrics |
|---|---:|---:|---:|
| 100,000 | 5.1 s | 0.5 s | 4.6 s |
| 1,000,000 | 25.6 s | 2.0 s | 23.6 s |

- The time is the project's own models: each run loads two twins into DuckDB, builds every model over
  each and measures every metric, which is DuckDB's work on the project's SQL.
- The change to the data is 0.12 s on 2,000,000 orders, which includes copying the whole twin so that
  the baseline is kept.
- An `UPDATE` in DuckDB on the one table takes 0.03 s. It keeps no baseline, and takes no rows out of
  the tables that refer to them.
- The times vary between runs on a shared machine.

## Healing after a source changes shape

`uv run .kodex/scripts/heal_benchmark.py 500` heals `rename raw.orders.amount to total` with 3 twins
of 300 rows:

- first on the plain SQL fixture `tests/fixtures/heal_shop` (nine models, an Airflow SQL task and a
  raw schema);
- then on a generated project of 500 models in chains of 10, of which the first of each chain reads
  `raw.orders.amount`.

The time is the whole of `Project.heal`, which rewrites the files, draws the twins, runs both projects
over each and compares every output column of every relation, on a release build on four shared
cores.

| Project | Relations compared | Healed | Heal and proof |
|---|---:|---:|---:|
| `tests/fixtures/heal_shop` | 11 | 8 (1 refused for a `*` with `EXCLUDE`, 1 for a `*` over a table no warehouse listed) | 1.0 s |
| 500 generated models | 500 | 50, every one of the 500 identical | 24.2 s |

The rewrite takes 0.06 s and 0.30 s of these. The rest is the proof, which builds each relation in
both shapes on each twin.

## Redefining a term

`konstruct redefine` finds every implementation of a term, plans the text edits and proves them. The
proof builds the project twice in temporary copies, before and after the edits, so its time is two
builds of the project plus the comparison of every column's formula.

```
uv run .kodex/scripts/redefine_benchmark.py tests/fixtures/redefine_stack "active customers" --where "order_date >= current_date - 30"
uv run .kodex/scripts/redefine_benchmark.py examples/jaffle_shop "order amount" --formula "sum(amount) * 2"
```

| Project | Columns | Implementations rewritten | Cold build | Warm build | `redefine`, with its proof |
|---|---:|---:|---:|---:|---:|
| `tests/fixtures/redefine_stack` | 5 | 3 | 368 ms | 84 ms | 161 ms |
| `examples/jaffle_shop` | 48 | 1 | 538 ms | 138 ms | 211 ms |

`redefine` runs on the warm cache, so compare it with the warm build.

## Asking and changes by Claude

`uv run .kodex/scripts/ask_benchmark.py` times two things:

- the answer guard, on a generated answer of 39,422 words (257,125 characters, 1,714 sentences, each
  with one reference to a computed value, one number written by hand, a date and a year);
- the work Konstruct does in `konstruct ask` and `konstruct agent`, with the model's turns replayed
  from a recording, so the model takes no time, on the plain SQL fixture of the tests
  (`tests/fixtures/ask_shop`: CSV files and four SQL models, no dbt).

Medians of three runs, a release build on four shared cores of a 2.3 GHz Xeon:

| Step | Time | Throughput |
|---|---:|---:|
| `guard.check`: 1,714 references rendered, 1,714 numbers refused (no value, and no pair of one column, gives them, so none has a hint), 3,428 dates and years set aside, over 1,000 values | 53.2 ms | 740,541 words/s |
| `guard.trace`: 3,428 numbers, 1,714 traced to one of 1,000 values and 1,714 to none of them or of the pairs of one column among the first 256 | 41.8 ms | 942,088 words/s |
| `ask`, 3 requests, 3 tool calls (two queries checked and run read-only), one guard round, the receipt and `ask.json` | 0.36 s | |
| `agent`, 4 requests, 5 tool calls, two verifications (copies, builds, gate, `check_sql`, metrics before and after), the patch and `agent.json` | 2.50 s, of which verification 1.71 s | |

- The guard matches each number by a binary search over the values, each value once however many
  cells hold it.
- It also matches every difference, sum, ratio and relative change of two values of one column among
  the first 256, sorted once for the whole answer.
- It reads at most 100,000 values and a question of at most 4,000 characters, so its time grows with
  the length of the answer alone. An answer of a few hundred words is checked in well under a
  millisecond.
- Each real run's receipt gives the model's time beside Konstruct's, as `model` and `Konstruct` in
  seconds. `ask.json` and `agent.json` record both as `usage.model_seconds` and
  `usage.tool_seconds`.
- The times vary between runs on a shared machine.

## The crew

`uv run .kodex/scripts/crew_benchmark.py` measures the crew's memory and redaction, each at a size and
at ten times that size. It also measures one crew run with the model's turns replayed from a
recording, so the model takes no time, on the plain SQL fixture of the tests
(`tests/fixtures/crew_shop`: CSV files, four SQL files and an Airflow DAG). Best of three runs, a
release build on shared cores of a 2.3 GHz Xeon:

| Memory invalidation | Items | Pins | Stale | Keys visited | Pins visited | Time |
|---|---:|---:|---:|---:|---:|---:|
| | 2,000 | 16,000 | 1,600 | 2,000 | 16,000 | 10.7 ms |
| | 20,000 | 160,000 | 16,000 | 20,000 | 160,000 | 137.3 ms |
| ten times the items | | | | 10.00 | 10.00 | 12.77 |

| Redaction of hostile text | Bytes | Secrets redacted | Time |
|---|---:|---:|---:|
| | 356,000 | 3,999 | 5.2 ms |
| | 3,560,000 | 39,999 | 47.8 ms |
| ten times the text | | 10.00 | 9.12 |

| One crew run | Time |
|---|---:|
| Lead, Analyst and Auditor: 8 turns, 1 query checked and run read-only, 3 claims audited, the memory refreshed and written, the briefing and `crew.json` | 0.13 s |

- The store counts its own work. An invalidation visits each pinned key once and each pin once, so
  ten times the items is exactly ten times the work, however many items share a key.
- Its time grows a little faster than its work at the larger size, where most of it is spent handing
  the 16,000 stale items back to Python.
- The hostile text repeats a unit made to make a regular expression engine backtrack: an unclosed
  private key block, long runs of key-like characters, `password =` and `token:` with no value, and a
  URL with an empty password.
- The redaction runs in one pass of a linear-time engine.

## Attest ledgers

`uv run .kodex/scripts/attest_benchmark.py 1000 10000 100000` writes 1,000, 10,000 and 100,000
synthetic run records issued over one quarter, two in three of them asks and one in three crew runs,
each stating a few numbers. Then, through the Rust core as the CLI calls it, it:

- builds and signs the ledger over the records;
- verifies it without the records (form, counts, totals, root, time of making, drift, id and
  signature);
- verifies it with them, reading and measuring every record again;
- draws a sample of 100 points by money at stake and verifies it against its seed and ledger;
- checks the ledger's totals against a plain computation over the records it wrote.

One run of each size, a release build on 4 shared cores of a 2.3 GHz Xeon:

| Runs | Build and sign | Verify alone | Verify with records | Sample 100 and verify | Ledger |
|---:|---:|---:|---:|---:|---:|
| 1,000 | 0.08 s | 0.01 s | 0.08 s | 0.05 s | 0.5 MB |
| 10,000 | 0.84 s | 0.14 s | 1.04 s | 0.49 s | 4.7 MB |
| 100,000 | 9.50 s | 1.49 s | 10.35 s | 4.63 s | 46.7 MB |

- The build and the verify with records open and read one file per run, and parse each run's
  receipt to check that it gives the measured part its record seals.
- The verify alone reads one file, so its time grows with the ledger alone.
- A sample reads the ledger and every record, to find those of the runs drawn by digest, and opens in
  full only the records of the runs drawn. Its own verify reads only the sample file and the ledger
  given with `--ledger`.

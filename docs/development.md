# Development

This page is for people who change Konstruct. It covers setting up a working copy, running the
checks, finding the tests for a feature and how a change becomes a release. Further down it
describes the Rust core, the viewer, the agent toolkit, CI and the benchmarks.

[Contributing](contributing.md) says how to report a problem and when a pull request is ready.
[AGENTS.md](https://github.com/kodexlabsio/konstruct/blob/main/AGENTS.md) holds the repository's
rules, its full layout and its writing style; read it before your first change.

## Set up a working copy

### Prerequisites

| Tool | Needed for |
|------|------------|
| [uv](https://docs.astral.sh/uv/) | Everything. It installs Python 3.12 for the project and fetches maturin |
| A stable [Rust toolchain](https://rustup.rs/), 1.95 or newer | The Rust core, which `uv sync` compiles |
| Docker | The Postgres, Iceberg REST and BigQuery emulator integration tests |
| Node.js 24 (see `.nvmrc`) and [pnpm](https://pnpm.io/) | Only work on the graph viewer |
| [vhs](https://github.com/charmbracelet/vhs) | Only re-recording the demo GIFs |

### Install

1. Clone the repository:
   ```bash
   git clone git@github.com:kodexlabsio/konstruct.git
   cd konstruct
   ```
2. Install the dependencies and the git hooks:
   ```bash
   uv sync
   uv run pre-commit install
   ```

`uv sync` compiles the Rust core in release mode into `konstruct/_core.abi3.so` (`_core.pyd` on
Windows) in the source tree. uv rebuilds it the next time `uv sync` or `uv run` runs after a file
under `src/` changes.

The git hooks do the following:

- before each commit, run Ruff and mypy, and the viewer checks when `viewer/` changed;
- check the commit message;
- before each push, run the tests.

`make install` does all of this in one step, and also runs `pnpm install`.

## Find your way around

| Path | Contents |
|------|----------|
| `konstruct/` | The Python package, in subpackages by role: `core/`, `inputs/`, `engine/`, `semantics/`, `analysis/`, `outputs/`, `interfaces/` and `plugins/` (the plugin API and registry) |
| `Cargo.toml`, `src/`, `benches/` | The Rust core, built by maturin into `konstruct._core` |
| `viewer/` | The graph viewer's source: Svelte 5 and strict TypeScript, built with Vite |
| `package.json` and the other Node files at the root | The viewer's toolchain |
| `tests/` | The pytest suites, golden files, fixtures, the compatibility corpus and the fuzz targets |
| `docs/` | This documentation, in MyST Markdown for Sphinx |
| `paper/` | The paper in LaTeX, and `generate.py`, which measures every result it reports |
| `examples/jaffle_shop` | dbt Labs' jaffle_shop_duckdb (Apache-2.0, see its NOTICE) with an Airflow DAG and `definitions.yml` |
| `examples/plugin` | `konstruct-yaml-pipelines`, an example plugin: an input, a gate check, an ontology pack and an MCP tool |
| `claude-code-plugin/` | The Claude Code plugin, rendered from `konstruct/interfaces/toolkit/` |
| `.kodex/scripts/` | Project scripts: example preparation, test services, commit rules, releases, benchmarks, demo tapes |
| `action.yml` | The GitHub Action |

AGENTS.md has the full table, module by module.

## Run the checks

The root `Makefile` runs the checks by name; `make` alone lists its targets. A target that runs
several tools runs every one of them and fails if any failed, so one run reports every problem.

| Target | Runs |
|--------|------|
| `make install` | `uv sync`, `pnpm install` and `uv run pre-commit install` |
| `make build` | `uv sync` (which builds the Rust core), then `pnpm build` |
| `make format`, `make format-check` | Ruff, rustfmt and Prettier, writing or only checking |
| `make lint`, `make lint-fix` | Ruff, mypy, Clippy with `-D warnings` and `pnpm check`; `lint-fix` applies the fixes Ruff and Clippy can make |
| `make test` | `uv run pytest`, `cargo test` and `pnpm test` |
| `make check` | `format-check`, `lint` and `test` |
| `make docs` | `sphinx-build -W` for this documentation (warnings are errors, as in CI) |
| `make paper` | `paper/generate.py` and `latexmk` |
| `make bench` | `.kodex/scripts/benchmark.py 500` and `cargo bench --bench core` |

Before you finish a change, run:

- the tests, `uv run ruff check`, `uv run ruff format --check` and `uv run mypy` (strict);
- for a viewer change, `pnpm check` and `pnpm test`, then `pnpm build`;
- for a Rust change, `cargo fmt --check`, `cargo clippy --all-targets --all-features -- -D warnings`
  and `cargo test`;
- for a change to the build, SQL analysis or formulas, `uv run .kodex/scripts/benchmark.py 500`
  before and after.

`make check` runs everything but the benchmark.

## Run the tests

```bash
uv run playwright install chromium              # once, for the browser tests
uv run pytest                                   # the service tests skip without services
eval "$(.kodex/scripts/services.sh up)"         # start them in Docker and export their addresses
uv run pytest --cov                             # everything, with branch coverage (fails under 90%)
uv run pytest -n auto -m "not timing" --cov     # the same on every core, as CI runs it
uv run pytest -n 0 -m timing                    # the timing tests, on their own
.kodex/scripts/services.sh down
```

The dev dependencies include dbt-core and dbt-duckdb, so the dbt and end-to-end tests build a copy
of the example project with real dbt. `uv run .kodex/scripts/prepare_example.py` builds the
example's warehouse.

### Environment variables for the tests

| Variable | Effect |
|----------|--------|
| `KONSTRUCT_UPDATE_GOLDEN=1` | Rewrites the golden files and interface snapshots in place of comparing them |
| `KONSTRUCT_REQUIRE_SERVICES=1` | Fails a test whose service or browser is missing (CI sets it); without it the test skips |
| `HYPOTHESIS_PROFILE=ci` | Runs more generated examples, as CI does |
| `KONSTRUCT_BROWSER_CHANNEL=chrome` | Runs the browser and map tests in an installed Google Chrome |
| `KONSTRUCT_BROWSER_EXECUTABLE` | Runs them in the Chromium binary at this path, in place of the one Playwright downloads |
| `KONSTRUCT_REALWORLD=1` | Runs `test_realworld` on dbt Labs' jaffle-shop (needs network) |
| `KONSTRUCT_TEST_TRINO_HOST` | Runs `test_trino` against a Trino server |
| `KONSTRUCT_YAML_EXAMPLES=100000` | Generates more documents for the YAML differential test |

`services.sh up` prints `KONSTRUCT_TEST_PG_DSN`, `KONSTRUCT_TEST_ICEBERG_URI` and
`KONSTRUCT_TEST_BIGQUERY_ENDPOINT`, which point the tests at its containers.

### Update golden files and interface snapshots

`tests/golden/` holds the exact text of the CLI output and REPORT.md, and `tests/golden/interfaces/`
holds a snapshot of every interface users build on. After a deliberate change, regenerate them and
review the diff:

```bash
KONSTRUCT_UPDATE_GOLDEN=1 uv run pytest tests/test_golden.py tests/test_interfaces.py
```

The interface snapshot fails on a removed or changed entry, and on a new one until it is
regenerated. A deliberate removal is committed with both `!` after the type and a
`BREAKING CHANGE:` footer. These rules decide what counts as breaking:

- A JSON field breaks when it is removed, emptied to only `null`, or given a type it did not hold.
  `null` aside: `str` widened to `null|str` passes, and so does a field showing fewer of its types.
- An entry that accepts more is not a break: a required option, positional, MCP argument, Python
  parameter or Action input made optional, or an MCP argument or Python parameter that takes more
  types.
- A list the projects no longer fill, or a field they fill only with `null`, fails as missing
  coverage unless `EMPTY` or `UNFILLED` lists it with a reason. The commit check counts the fields
  gone with it as removed.
- The command line records each positional's type and how many values it takes, and the default of
  every option that takes a value, `None` included.

The HTTP API's OpenAPI document is a golden file too. After changing an operation in
`src/serve/api.rs`, run
`KONSTRUCT_UPDATE_GOLDEN=1 uv run pytest tests/test_serve.py -k openapi` and review the diff of
`docs/reference/openapi.json`.

### Add a release to the compatibility corpus

`tests/compat/` holds the graphs each release built and the `--json` answers it gave. After a
release is tagged, the next batch adds it:

```bash
uv run python .kodex/scripts/compat_snapshot.py --ref vX.Y.Z
```

- The script builds the corpus projects with that release, from a git worktree with its own
  environment, and records it in `tests/compat/releases.json`.
- Its outputs go to `tests/compat/vX.Y.Z/`. A release whose outputs match the newest release's,
  apart from the version, shares that folder.
- `prepare_release.py` refuses to prepare the next release, and its `--check` refuses a pull
  request that prepares one, until the tagged release is in the corpus. The release workflow's own
  release from above main is exempt.
- When `test_compat` finds an older release's answer changed, fix the regression, or list the
  deliberate change in `tests/compat/allowed.yml` with its reason.

### Fuzz the readers of untrusted input

`tests/fuzz_targets/` holds Atheris (coverage-guided) harnesses; pytest does not collect them. Each
reader must report what it cannot read and never raise. Run one on Linux (atheris has wheels for
Linux only):

```bash
uv run --with atheris==3.1.0 python tests/fuzz_targets/fuzz_sql.py -max_total_time=60
```

| Harness | Reader |
|---------|--------|
| `fuzz_sql.py` | The SQL analysis, in each dialect |
| `fuzz_python.py` | The Airflow, Dagster and PySpark readers |
| `fuzz_yaml.py` | Definitions and Ossie files |
| `fuzz_ingestion.py` | Every loader configuration reader, and the dlt schemas read from the warehouse |
| `fuzz_jinja.py` | The dbt Jinja renderer |
| `fuzz_manifest.py` | The dbt manifest and catalogue reader |
| `fuzz_datafile.py` | The Parquet footers and CSV headers of the data files a project ships |
| `fuzz_json.py` | The JSON reader and encoder (`konstruct.core.jsonio`): any bytes read or refused, and what is read written and read back the same |

The Fuzz workflow runs each harness for two minutes on a pull request that changes its readers,
the core modules or the Rust core, and for twenty minutes weekly. Fix a crash with a test for the
input, as in `test_sql` and `test_build`.

## The test table

Each row names a suite, where it lives and what it checks. The tests themselves hold the full list
of cases.

### Graph model and files

| Kind | Where | What it checks |
|------|-------|----------------|
| Unit | `test_graph`, `test_sql`, `test_dbt`, `test_airflow`, `test_report`, `test_skill` and the other module tests | Each module, including lineage through CTEs, joins, aliases, `SELECT *`, unions and window functions |
| JSON and writing graph.json | `test_jsonio`, `tests/fixtures/jsonio/` | `jsonio.dumps` and `loads` against the text and values orjson gave for a fixed corpus (JSON's own types at random, non-string keys, floats, strings with every escape, 64-bit integer limits, dates, times with offsets, UUIDs, enums, dataclasses, subclasses, `default`, the nesting limits and what is refused) and against Python's `json`; deep nesting on a small thread stack; JSON Lines; the written graph against the text of its plain data (`to_dict`); files written whole, with the file name and errno in their errors |
| Native graph classes | `test_model_compat` | `Node`, `Edge`, `Step` and `Graph` behave as the dataclasses and class they replaced: fields, `asdict`, `replace`, pattern matching, weak references, subclasses (including ones that override `add_node`, `add_edge` or `to_dict`), copies and pickles, old pickles (protocol 2 or later), and the stub's parameters against the live methods |
| Reading graph.json | `test_graph_read` | `Graph.read` against the standard library's `json` read into `Graph.from_dict`, for every graph in the compatibility corpus, the example, generated projects of 100 and 2,000 models, a hand-edited graph and generated documents; values no Konstruct writes; edges made when first read, shared safely between threads; old pickles (protocols 0 and 1 fail loudly); integers outside 64 bits; newer formats, documents that are not graphs, and invalid JSON or UTF-8 reported with line and column |
| Interfaces | `test_interfaces`, `test_formats`, `tests/golden/interfaces/` | A snapshot of the command line and its exit statuses, every `--json` document and `graph.json` with their format versions, the MCP tools' inputs, the Python API, the `konstruct.toml` keys, the Action's inputs and outputs and the CSV columns; a newer `graph.json` refused with an upgrade message and reported by `status`. See [Update golden files and interface snapshots](#update-golden-files-and-interface-snapshots) |
| Compatibility | `test_compat`, `tests/compat/` | The graphs and `--json` answers of every release tagged from v0.11.13 to the newest in `releases.json`, for the example and an orchestration project: this code reads each graph, answers every recorded command through the CLI and the MCP server with the same exit status and answer (new fields and `allowed.yml` aside), renders the report and viewer, and reviews a change with `diff`. CI fetches the tags to check that every release is present |
| Paper | `test_paper` | The paper names every command, MCP tool and export format, types no number outside a sentence that cites its source, uses only macros `paper/generate.py` writes, and has no dashes |

### Build, discovery and scale

| Kind | Where | What it checks |
|------|-------|----------------|
| Integration | `test_warehouse`, `test_build`, `test_cloud_warehouses` | DuckDB, Postgres and Iceberg (SQL and REST catalogues) for real; Snowflake against fakesnow, BigQuery against its emulator and Databricks against a stub; builds with and without dbt; `--update` noticing every way an input changes (edited, even to the same size with the time put back, deleted, renamed, saved atomically, chmodded, or a new file a discovery rule picks up), reading each changed file once, and ignoring files it did not read, files an exclude pattern matches and FIFOs; graphs from before builds recorded what they read |
| Discovery | `test_discover`, `src/discover/` (`cargo test`) | The walk against `os.walk` and `pathlib`'s glob, with hidden and skipped directories and links; exclude patterns; patterns against `fnmatch.fnmatchcase`; file identity against `os.stat`; folder digests; a wide tree read by several threads, or by one when the system refuses threads, giving the same answer; names that are not text; directories in `[x] paths` |
| Repositories | `test_repositories` | Several repositories in one graph: lineage, terms and options across them; a relation one builds and another reads as one node, whatever the order; a shorter name linked only when unambiguous; a relation two repositories build as a warning |
| Plugins | `test_plugins` | The example plugin installed from its entry points: its input, gate check, pack and MCP tool, in process and in a fresh CLI process; plugins off until enabled, `--no-plugins` and `KONSTRUCT_NO_PLUGINS`; components that raise, return the wrong thing, fail to import, target another API version or clash by name, each reported and the build going on; hostile fragments refused and every command still working; reserved names checked against every name the package and viewer read; cache values the same in a cold build and an update |
| Scale | `test_scale` | A generated 300-model project's full build and `--update` times; formula fingerprints over a lineage of 2,000 models with a mart of 5,000 columns, and over a lineage of 4,000 models that each add two CASEs; the findings on 2,000 models |
| Real world | `test_realworld` | dbt Labs' jaffle-shop at a pinned commit (needs network; `KONSTRUCT_REALWORLD=1`) |

### SQL, lineage and formulas

| Kind | Where | What it checks |
|------|-------|----------------|
| Property-based | `test_properties` | With Hypothesis: impact and trace are inverse, lineage matches generated CTE chains in seven dialects, Airflow dependencies match generated DAGs, and no text crashes the SQL analysis |
| Formulas | `test_explain` | `explain` on dbt and Airflow SQL; composed formulas evaluated on the data against the final model, row for row; the viewer's formula cache |
| Amounts | `test_measures` | Which formulas are amounts (through `COALESCE`, `ROUND`, `CAST`, `FILTER` and windows) and which are not (dates, flags, labels, ranks, JSON fields, constants), read from the syntax tree |
| Formula identity | `test_identity` | Rewrites that are the same, the same only without NULLs, and different, with the kind of witness; random formulas and every witness checked in DuckDB on random tables with NULLs and empty tables; reordered sums, `not_null` columns (also through outer joins), volatile functions, scalar subqueries, conditions, windows, a fresh key per comparison, lineage cycles and unreadable expressions |
| Lineage against data | `test_verify` | `verify` confirms true lineage and catches removed edges, false edges and dropped filters; a differential property test runs generated queries on generated data and requires the static lineage to agree with execution |
| Files read by path | `test_files`, `test_sql`, `src/datafile/` (`cargo test`) | `read_parquet`, `read_csv`, `read_json` and Spark path reads as `file` relations; Parquet footer and CSV header columns read only from regular files git tracks, reached without a link, a drive or `.git`; damaged and hostile footers and headers; `check-sql` on the columns a read lists |
| Lineage lockfile | `test_lock` | `konstruct.lock` on real git repositories: pins, the format, harmless rewrites (a Hypothesis test), each kind of meaningful change with who made it, filters moved across joins and windows confirmed in DuckDB, a producer checking its consumers, `konstruct lock` with `--check` and `--update`, the `lock_check` MCP tool, and the gate's use of pins |
| Data laws | `test_laws` | Laws proposed only where the SQL keeps a total and confirmed per day on DuckDB and Postgres; a planted fan-out join; each law kind both ways; no false law on jaffle_shop; `verify --laws`, `laws.json`, the `laws` MCP tool, and the gate naming the model that breaks a law and judging only the steps a change touches |

### Inputs

| Kind | Where | What it checks |
|------|-------|----------------|
| dbt semantic layer | `test_metricflow` | MetricFlow metrics and measures as business terms: composed formulas for simple, ratio and derived metrics, filters from `Dimension` and `TimeDimension` templates, conflicts with models, `check-sql` against a metric, and `definitions.yml` or Ossie terms winning; bounds on depth, chains and cycles; filters that call `var`, `env_var`, `run_query`, `adapter` or a macro refused |
| dbt packages | `test_packages` | Packages fetched without dbt, from bare repositories over `file://` and a directory of dbt Hub JSON: version ranges, lock file pins, transitive packages, git refs and subdirectories, local packages, the cache, only macros and package files fetched, `dispatch` order, fetching only when trusted, and `--no-packages` |
| Seed files | `test_seedfiles` | Seed paths read as written, never as patterns; links out of the project, to `.git/config` or through a linked folder refused, as are paths that leave the project and files too large; dbt's `delimiter` and `column_types` honoured |
| Dagster | `test_dagster` | The Dagster parser, assets and op jobs joining dbt and warehouse lineage, sensors ordering work, and parity with Dagster's own asset and job graphs (needs Dagster; see the CI job) |
| Airflow parity | `test_airflow_parity` | The static Airflow parser against Airflow's own DagBag (needs Airflow; see the file for the command) |
| PySpark | `test_spark`, `src/spark/` (`cargo test spark::`) | DataFrame code read as queries, notebooks, Delta Live Tables and asset bundles; the SQL passed to `spark.sql`; names bound across branches, loops, functions and `match`; temporary views; column names without regard to case; writes by position and Delta merges as table-level lineage; bounds on text and queries; which files are jobs and which objects are sessions; `[spark] paths` and `dialect` |
| Looker | `test_looker` | LookML views: tables, the columns each field reads (through other fields, dimension groups, measure filters and cycles), refinements, `extends`, derived tables, Liquid table names, impact reaching only the views that read a column, and `[looker] paths` |
| Power BI | `test_powerbi` | TMDL tables, columns, measures and calculated columns in every layout; warehouse tables from M navigation, shared expressions, native queries, Direct Lake and incremental refresh; DAX references (a chain of 400 measures resolved in time); exposures fed column by column; warnings for what cannot be resolved; `--update`, `[powerbi] paths`, `status` and `init` |
| Alteryx | `test_alteryx` | The bundled workflows and macro built and queried through `trace`, `impact` and `explain`; formulas against hand-written ones; macros expanded; the opaque Python tool's warning; no connection secret in any output; hostile files refused. The Rust tests in `src/alteryx/` cover each tool, the expression translator and the limits |
| Informatica | `test_informatica` | The bundled export built and queried through the mapplet, router, lookup and aggregator; workflow link conditions; the source qualifier override; the document type `pmrep` writes; hostile files refused. The Rust tests in `src/informatica/` cover each transformation and the limits |
| Usage | `test_usage` | The SQL sent to Snowflake, BigQuery and Databricks, BigQuery query text parsing, usage on columns in the report and `describe`, the daily cache, off by default, and missing permissions as a warning, against stub drivers in each vendor's row shapes |
| Databricks | `test_databricks_live` | The connector against a Databricks workspace with Unity Catalog; runs when workspace credentials are set (see the file) |
| Trino | `test_trino` | The connector against a stub client (comments, `row` fields, views, password and JWT authentication, `konstruct.toml` and dbt profiles) and, in the Trino job, against a Trino server's memory catalogue (`KONSTRUCT_TEST_TRINO_HOST`) |
| Loaders | `test_loaders` | Which tool landed a table, for every mark, with lookalike application tables matching nothing; detection over 50,000 relations; sync tasks per schema; Airbyte raw tables; Fivetran Platform Connector lineage read from DuckDB, Snowflake and BigQuery, and `[fivetran] lineage` |
| Loader configuration | `test_ingestion` | dlt, Meltano, Singer, Airbyte, Terraform (Airbyte and Fivetran resources), Debezium and its sinks, Kafka Connect `.properties`, Estuary, Sling, Lakeflow Connect and DMS files; dlt schemas in the warehouse and `[dlt] lineage`; truncated, deeply nested and wrong-shaped files as problems that do not stop the build; `[ingestion] paths` and `exclude`; a column traced to its source system |
| HCL reading | `test_hcl`, `src/hcl/` (`cargo test`) | The core's Terraform reader against the Python reader it replaced, over 800 recorded texts in `tests/golden/hcl_corpus.json`; nesting past 1,000 levels and text past 16 MiB refused; the `Block` and `Ref` records; reading from several threads |
| YAML reading | `test_yamlio`, `test_yaml_core`, `test_yaml_differential`, `src/yaml/` (`cargo test`) | Every YAML file read through one function that raises only `yaml.YAMLError`; the limits on alias depth and expansion; the core's reader against PyYAML's pure Python safe loader over every YAML file in the repository, the YAML 1.1 type examples and Hypothesis documents, with the same value, type and refusal at the same mark |
| Glossary | `test_glossary`, `src/glossary/` (`cargo test glossary`) | JSON Lines, YAML and CSV glossaries giving the same terms; definitions winning over glossary terms; `uses` as edges and `built_from`; unknown terms, self use and cycles as warnings; hostile files costing bounded work |
| Vocabularies | `test_vocabulary` | SKOS concepts and OWL classes as terms, merged into `definitions.yml` with the project's wording winning; the concept hierarchy; missing or cyclic broader terms; bad files and a missing rdflib |

### Semantics

| Kind | Where | What it checks |
|------|-------|----------------|
| Definitions | `test_definitions` | The `definitions.yml` format and its errors; terms in the build, `define`, `describe`, search, query and impact; warnings for missing columns and filters; `diff` on definitions |
| Ontology | `test_ontology` | Entities and keys from unique tests, primary keys, identifier fields and grains; measures and formulas; relationships, cardinality and `tested`; every rule; output independent of graph order; the CLI and the example |
| Ossie | `test_ossie` | Both Ossie shapes as a build input, with warnings, composite keys, relationships and data types; an export validated against the Ossie schema, including a metric read and written back |
| Ossie portability | `test_ossie_conformance` | Ossie's M0 to M3 portability ladder (`compliance/portability`): every element of the qualified fixtures is PORTABLE and comes back as authored; the bare fixtures' metrics are DROPPED_DIAGNOSED |
| Ontology packs | `test_registry` | Every pack loads and its match blocks pick out only its own source; binding by tables, columns, schema names and loaders; contention and tie rules; real landings (Airbyte, Fivetran, Shopify, GA4); history and report tables kept out of entities and measures; a project's own terms winning; `[ontologies] packs`; licences covering every source |
| Definition atlas | `test_atlas`, `test_atlas_sources`, `src/atlas/` | The features read from a definition, a project's metrics against a hand-made atlas (variant, share, added filters, no common definition below 40%), damaged or oversized atlas files, the figures the docs state and the licences of every source; the example against the shipped atlas |
| Search by meaning | `test_semantic` | Renamed columns found through abbreviations, lineage, formulas and synonyms; exact names first; `similar`; the index made once and reused; on the example, revenue in other words finding the revenue measures, unrelated questions finding nothing, and copies never matched by formula |
| Conflicts | `test_conflicts` | Definitions that differ by one filter; the ways one number is computed twice, each a measure conflict with its explanation; columns that share only a name never a conflict; grain pairs; formulas the same unless NULL, with and without `not_null` tests and outer joins; ranking and grouping; witnesses in text, Markdown and JSON |
| Conflicts on the data | `test_conflict_data`, `test_findings` | Two conflicting columns run on the same rows against a hand computation on generated data; missing keys, sources and row limits; the warehouse file left unchanged; seeds read from their CSV files only; the findings with and without a warehouse, definitions, a lockfile and earlier verify runs |

### Change review and proofs

| Kind | Where | What it checks |
|------|-------|----------------|
| Change review | `test_diff` | `diff` on real git repositories: formatting and CTE renames are not changes, removed columns still read downstream are breaking; conditions, DAGs, two commits, every output format and dbt Jinja rendering |
| Gate | `test_gate` | `gate` on real git repositories: a safe change passes; a breaking change, a new meaning for an approved term and a new conflicting column fail with their file and fix; an untouched conflict does not; the exit status, JSON and Markdown |
| Pull request review | `test_review`, `test_action`, `test_pull_request` | `review` and `verify --effect --base`: a planted filter removal leading the comment with its data effect checked against hand-computed totals (`tests/golden/review_planted.md`), and a quiet change as one line (`review_quiet.md`). `test_action` runs the Action's steps with `konstruct` and `gh` stood in for. `test_pull_request` reviews a pull request by URL from a bare repository over `file://`, finding the base however it merged, with size and time limits and plain errors |
| Repository build | `test_github` | `build` of a repository by URL from a bare repository over `file://`: the default branch, a branch, a tag or a full commit in a shallow clone holding only the dbt project's directory; outputs in `konstruct-out/OWNER-REPO`; the build never trusted; size and time limits; plain errors for what cannot be fetched |
| Verifiable metrics | `test_proofs` | `konstruct prove` and `audit`: the honest flow, two-party sampling and openings, and every kind of tampering failing with its own message; signing and key formats with no secret echoed; the sampling bounds; forged trees in `src/proof/forgers.rs` |
| ODCS data contracts | `test_odcs` | Exported contracts validated against the vendored ODCS 3.2.0 JSON Schema (`tests/fixtures/odcs/`, Apache-2.0); each verified statement traced to a dbt test or verify result; `konstruct contract check` finding each planted false claim and passing true ones; the MCP tool and exit statuses |

### Outputs and interfaces

| Kind | Where | What it checks |
|------|-------|----------------|
| End to end | `test_build`, `test_cli`, `test_query`, `test_mcp` | The example built with real dbt, every CLI command, the Python API, and the MCP server in process and over stdio |
| Golden files | `test_golden`, `tests/golden/` | The exact text of the CLI output and REPORT.md |
| Terminal output | `test_terminal` | Colour and its off switches (`NO_COLOR`, `--no-color`, `TERM=dumb`), plain text in pipes, tables and trees fitted to the window, SQL highlighting, the build spinner, errors and grouped help |
| Export | `test_export` | OpenLineage events validated against the OpenLineage JSON schemas; Mermaid, DOT and CSV |
| Browser | `test_browser` | graph.html in Chromium: pages, columns, formulas, SQL, routes and old deep links, selectors, keyboard navigation, search, export, themes, languages and right-to-left layout, WCAG 2.2 AA with axe-core in both themes and at 200% zoom, the Content-Security-Policy, live reload, hostile text and a 1,200-model graph. Any network request fails the test |
| World map | `test_browser`, `viewer/tests/world.test.ts` | The world page on jaffle_shop: entities with trust and metrics, cardinalities, the keyboard, proposed metrics never shown as approved, WCAG 2.2 AA, and a 400-entity ontology; in Vitest, the layout of 2,000 entities without overlaps and the metrics of an older page |
| Map | `test_map`, `viewer/tests/map.test.ts` | The map page in Chromium with WebGPU on SwiftShader: deterministic pixels, search, the keyboard and tab order, filters, WCAG 2.2 AA, the CSP, the message without WebGPU and device limits; in Vitest, placement, buffer packing, the camera, picking, the distance field and text setting |
| Server | `test_serve`, `tests/serve.rs` (`cargo test`) | `konstruct serve` on the example: every route against its OpenAPI schema and the Python API, paging, problem details, ETags, encodings, headers, Host checks, tokens, live reload with `--watch` (a refused reload keeps the served graph), shutdown on Ctrl-C, and the served viewer in Chromium; in Rust, routing, limits, slow clients and the answer cache |
| Agent toolkit | `test_toolkit`, `test_skill`, `test_hook`, `test_mcp` | Every skill, command and instruction text in the house style, naming only real commands and options; quoted output checked against a real build of the example; the plugin current with the package; `install` for each agent, keeping the user's text; the hook on a breaking edit, never running dbt or opening a warehouse connection; MCP prompts and resources with no absolute path |

### Rust core

| Kind | Where | What it checks |
|------|-------|----------------|
| Rust core | `src/`, `tests/properties.rs` (`cargo test`) | Walks, neighbours, paths and relation names against brute-force scans on generated graphs; search ranking; topic routing in linear time; FNV-1a against its published vectors; every assembly routine (word boundaries, substring search, the JSON scan, string escaping, integer digits, the int8 inner product, the Airflow and Dagster scan) against a byte-by-byte reference over every byte value, length and alignment, and on every supported architecture; HNSW recall against brute force |
| Formula identity in the Rust core | `src/identity/`, `tests/identity.rs` (`cargo test`) | Montgomery multiplication against 128-bit arithmetic on every architecture; BLAKE2b against its authors' 256 keyed vectors (`tests/fixtures/blake2b-kat.txt`) and unkeyed cases; identities, NULLs, aggregates and witnesses; verdicts on random formulas against their symbolic expansion |

### Benchmarks

| Kind | Where | What it checks |
|------|-------|----------------|
| Agent benchmark | `test_agent_benchmark` | The harness on a miniature Spider 2.0-DBT tree with a scripted agent: the arms, the same prompt, scoring, timeouts, refusing an output directory with instructions above it, and resuming |
| Answer benchmark | `test_answer_benchmark` | The question set's fingerprint, every reference answer and trap on the example's warehouse, the rubric, what each arm sees, the read-only warehouse with its memory limit, stub agents, resuming, the dry run, and the paper's numbers only when its flag is set |
| Survey | `test_survey` | The public-project survey on local git repositories: sandboxed builds, projects that are not dbt or do not clone, pinning, the timeout, the aggregate summary naming no project, and resuming |

## Write commit messages

Commits follow [Conventional Commits](https://www.conventionalcommits.org/). commitizen and
`.kodex/scripts/check_commit_message.py` check every message, in the `commit-msg` hook and in CI.

- The scope is one of: `airflow`, `alteryx`, `dagster`, `dbt`, `definitions`, `iceberg`,
  `informatica`, `sql`, `warehouse`, `build`, `graph`, `html`, `lineage`, `query`, `report`,
  `viewer`, `cli`, `mcp`, `plugins`, `skill`, `examples`, `readme`, `tests`, `ci`, `config`,
  `deps`, `deps-dev` and `release`.
- The subject is in sentence case, with no full stop.
- Lines are at most 100 characters.
- There is no AI attribution and no business or fundraising terms.

The check also reads the interface snapshots in `tests/golden/interfaces/`:

- A commit that removes or changes an interface, or adds a required argument to one, must carry
  both `!` after the type and a `BREAKING CHANGE:` footer. A renamed snapshot counts as removed and
  added.
- On a pull request it checks each commit, then the range as a whole from its merge base, unless a
  commit in it carries both marks.
- As the hook, it compares the staged snapshots with `HEAD`, so a local commit is refused as CI
  would refuse it.
- Merge commits are refused: "merge commits are not checked; rebase instead".

## How releases happen

`main` is protected and nothing pushes to it. A release is a tag and a GitHub release.

1. Changes accumulate on a branch as separate commits. The pull request's title is plain words; a
   Conventional Commits title would be counted as a commit.
2. The batch's last commit, after rebasing on `main`, runs
   `uv run python .kodex/scripts/prepare_release.py`. It reads every releasable commit since the
   last tag and sets the next version in `pyproject.toml`, `uv.lock` and `konstruct/__init__.py`,
   with a new section at the top of `CHANGELOG.md`.
3. The batch merges by rebase, about once an hour, so each commit stays on `main`.
4. Create Release runs after Build and Test passes on the push to `main`, and tags the prepared
   version.

Versioning rules:

- While the version is 0.x, a release is a patch. A breaking change (`feat!:` or a
  `BREAKING CHANGE:` footer) gives the next minor.
- `prepare_release.py` and the workflow both refuse 1.0.
- The Release preparation job checks on every pull request that a prepared release still matches
  `main`.

What Create Release does:

- It tags a tested commit whose version has no tag. When `main` instead has releasable commits
  since the last tag that no batch prepared (a Dependabot fix, for example), it writes the next
  version on a commit above `main` and tags that.
- It pushes only tags, after the build succeeds, and finishes a release left half done.
- It moves the `v0` tag, or re-points it when it lags.
- It publishes a GitHub release with the changelog section, the sdist, a CycloneDX SBOM
  (`uv export --format cyclonedx1.5`) and the Sigstore bundle of a build provenance attestation for
  both (`actions/attest-build-provenance`, also recorded with GitHub artifact attestations).
- It builds the wheels from the tag and attaches them with an attestation of their own.
- Run by hand from the Actions tab, it only finishes or tags a prepared version.

Publishing to PyPI is a separate job. It stays off until the `PUBLISH_TO_PYPI` repository variable
is `true` and a `pypi` environment with trusted publishing exists.

After a release is tagged, add it to the compatibility corpus in the next batch (see
[Add a release to the compatibility corpus](#add-a-release-to-the-compatibility-corpus)).

## The Rust core

Konstruct is one package of Python and Rust, built by [maturin](https://www.maturin.rs/) with
[PyO3](https://pyo3.rs/). The crate at the repository root (`Cargo.toml`, `src/`) is the engine: the
graph model and its files, the walks and searches over it, and whatever else is measurably faster
compiled or must run in bounded time on any input. The Python package is the API's surface and the
build's inputs.

- Python reaches the crate through the extension module `konstruct._core`.
- `konstruct/_core.pyi` describes it to mypy; `tests/test_interfaces.py` reads it for the types of
  `Graph`, `Node` and `Edge`.
- Each part exists once: what moved to Rust was removed from Python.

### Main modules

AGENTS.md lists every module of the crate. These are the ones most changes touch:

| File | Contents |
|------|----------|
| `src/graph.rs` | The graph's edges in compressed sparse row form: impact and trace walks, the neighbours `describe` lists, and shortest paths (`konstruct.core.graph`) |
| `src/model/` | The graph model: `Graph`, `Node`, `Edge` and `Step` (re-exported by `konstruct.core.graph`). A file's nodes become Python objects at once and each edge when first read (`file.rs`); `write.rs` writes `graph.json` |
| `src/json/` | The JSON reader `Graph.read` and `konstruct.core.jsonio` use: a scan for where each token starts, in assembly for each architecture (`src/json/<arch>.asm`), then the grammar over those positions into a tape (`tape.rs`) |
| `src/load/` | The shape of a `graph.json` on the tape, and the index walks use |
| `src/write/` | `graph.json` written: strings escaped and integers turned into digits in assembly (`src/write/<arch>.asm`, `src/write/digits/`), floats as the shortest digits that read back, and files put on disk whole through a renamed temporary file (`files.rs`). `encode.rs` writes Python values as JSON text, the values a node or edge holds and every other JSON document (`konstruct.core.jsonio`), which `src/json/python.rs` reads back into Python |
| `src/names.rs` | Relations by every name they answer to (`Graph.resolve`) |
| `src/search.rs` | Ranked word search (`search`, `query` and the hints for names that match nothing) |
| `src/discover/` | The walk of a repository's files on every CPU, in the order `os.walk` gives, with name, pattern and exclude matching as `fnmatch` reads them, and the identity of each file a build reads and the digest of each folder beside it |
| `src/datafile/` | The columns of a Parquet or CSV file a project ships, for a table function that reads it by a literal path: matched from the repository root without following a link or entering `.git`, then the Parquet footer's schema or the CSV file's first record, named as DuckDB names them |
| `src/words/`, `src/substring/` | Word boundaries, and whether a search word occurs in a label, in assembly for each architecture |
| `src/scan/` | Whether a Python file mentions Airflow or Dagster (`looks_like_dag_file`, `looks_like_dagster_file` and discovery's parallel `scan_python_files`), in assembly for each architecture |
| `src/pysyntax/` | Python source read as a syntax tree and never run: Ruff's parser (pinned, see AGENTS.md), nodes in `ast.walk` order (`walk.rs`), constants as Python holds them (`value.rs`, `text.rs`), docstrings and lines (`nodes.rs`), and threads with large stacks for deeply nested files |
| `src/airflow/`, `src/dagster/` | The Airflow and Dagster readers; the records Python receives are in each one's `python.rs` |
| `src/fnv/` | FNV-1a 64, the hasher of the indexes' maps, in assembly for x86_64, aarch64, riscv64, powerpc64le, s390x and loongarch64 |
| `src/identity/` | Whether two formulas compute the same thing: formulas as a straight-line program evaluated at random points modulo three random primes, with counterexamples. Montgomery multiplication (`field/`) and BLAKE2b compression (`blake2b/`) are in assembly |
| `src/glossary/` | Business glossaries (JSON Lines, YAML and CSV) read as definitions, bounded in size; the `uses` graph, with unknown names, self use and cycles (an iterative Tarjan) as problems |
| `src/yaml/` | The one YAML reader, as PyYAML's safe loader reads YAML 1.1: bytes (`reader.rs`), scanner and parser rule for rule (`scanner.rs`, `parser.rs`), implicit tags (`resolve.rs`), nodes and safety limits (`compose.rs`) and Python values (`python.rs`) |
| `src/vector/` | Search by meaning: words and concepts (`text.rs`), formula tokens (`formula.rs`), node blocks (`embed.rs`), a deterministic HNSW graph (`hnsw.rs`), the saved index (`store.rs`), fusion with word search (`fuse.rs`) and the int8 inner product in assembly (`dot/`) |
| `src/serve/` | The server: hyper on tokio (`mod.rs`), the HTTP API's route table from which routing and the OpenAPI document are both made (`api.rs`), and the served graph, checked before it replaces the current one (`store.rs`) |
| `src/python.rs` | The PyO3 bindings, built with the `python` feature |
| `tests/properties.rs`, `tests/identity.rs` | Property tests against brute-force walks, paths and name scans, and of the formula identity test against symbolic expansion |

### How the graph keeps its indexes

- The graph builds each index the first time a query needs it.
- It keeps the index until the graph changes through `add_node`, `add_edge` or `remove_edge`.
  Code that edits a node or an edge in place calls `Graph.changed()`.
- Text is folded to lower case in Python before it reaches Rust, so matching folds case exactly as
  `str.lower` does.

### Build, test and measure the crate

```bash
cargo fmt
cargo clippy --all-targets --all-features -- -D warnings
cargo test                   # unit and property tests, without Python
cargo bench --bench core     # the indexes on a generated project of 2,000 models
uv build                     # the sdist and a wheel for this machine
```

CI runs the other architectures' tests under qemu-user, each in a Debian container with that
architecture's cross compiler. To run one locally, for example riscv64, install `qemu-user`,
`gcc-riscv64-linux-gnu` and `libc6-dev-riscv64-cross`, then:

```bash
rustup target add riscv64gc-unknown-linux-gnu
CARGO_TARGET_RISCV64GC_UNKNOWN_LINUX_GNU_LINKER=riscv64-linux-gnu-gcc \
CARGO_TARGET_RISCV64GC_UNKNOWN_LINUX_GNU_RUNNER="qemu-riscv64 -L /usr/riscv64-linux-gnu" \
cargo test --target riscv64gc-unknown-linux-gnu
```

### Add a function to the core

1. Write it in the crate, with its tests.
2. Export it in `src/python.rs`.
3. Describe it in `konstruct/_core.pyi`.
4. Delete the Python it replaces.
5. Measure with `.kodex/scripts/benchmark.py` and `cargo bench --bench core`, before and after.

## The graph viewer

graph.html is a Svelte 5 and TypeScript app in `viewer/`. Vite builds it into one self-contained
file, `konstruct/outputs/viewer.html`, with its script, styles and fonts inlined (the font licences
are `licenses/manrope.txt` and `licenses/jetbrains-mono.txt`).

- The built file is committed, so installing Konstruct needs no Node.js. Never edit it by hand.
- Konstruct fills its two data placeholders when it writes graph.html: the graph, and the
  formulas, SQL, ontology and conflicts the pages show beside it.
- The pure logic (selectors, routes, search, layout, message formatting) is in `viewer/src/lib/`,
  with Vitest tests in `viewer/tests/`.
- The message catalogues are in `viewer/src/locales/`; [Contributing](contributing.md) says how to
  add or improve a translation.
- `package.json`, the lock file and the toolchain configuration (`tsconfig.json`, `vite.config.ts`,
  `svelte.config.js`, `.prettierrc`) are at the repository root, and every `pnpm` command runs
  there.

```bash
pnpm install
mkdir -p viewer/dev && cp examples/jaffle_shop/konstruct-out/graph.json viewer/dev/   # data for the dev server
pnpm dev                     # http://localhost:5173/viewer.html, reloading as you edit
pnpm check                   # svelte-check (strict TypeScript)
pnpm test                    # Vitest: selectors, routes, search, layout, catalogues and the graph model
pnpm build                   # writes konstruct/outputs/viewer.html; commit it with the source
```

The pre-commit hooks check formatting and types and rebuild the page when `viewer/` changes. A CI
job fails if the committed build does not match the source.

## The agent toolkit

The skills, slash commands, subagent and instructions are Markdown files in
`konstruct/interfaces/toolkit/`, package data that ships in the wheel.

- A reference to another skill is written `[[name]]`. It renders as `konstruct-name` when
  installed and as `/konstruct:name` in the plugin.
- `konstruct install` renders the files for each agent.
- The Claude Code plugin in `claude-code-plugin/` (listed by `.claude-plugin/marketplace.json`) is
  built from the same files.

```bash
uv run .kodex/scripts/build_plugin.py        # after changing a toolkit file; commit claude-code-plugin/ with it
uv run .kodex/scripts/build_plugin.py --check
claude plugin validate .                      # the marketplace and the plugin, with Claude Code installed
```

`test_toolkit` fails while the plugin is out of date, when a text names a command or option that
does not exist, and when a skill quotes output that a build of the example does not print.

## The HTTP API and the server

The HTTP API's operations are listed once, in `src/serve/api.rs`, which routes requests and writes
the OpenAPI document. Regenerate `docs/reference/openapi.json` after changing an operation (see
[Update golden files and interface snapshots](#update-golden-files-and-interface-snapshots)).

`uv run .kodex/scripts/benchmark_serve.py` measures the server: start-up, latency and throughput
under load (with the load client in `.kodex/scripts/load.rs`, built with `rustc`), a
Python-backed answer cold and cached, and memory.

## Other scripts

| Command | What it does |
|---------|--------------|
| `uv run .kodex/scripts/prepare_example.py` | Builds the example warehouse |
| `uv run python paper/generate.py`, then `latexmk -pdf konstruct.tex` in `paper/` | Measures every result of Konstruct the paper quotes and builds the PDF. Needs TeX Live with `latexmk`, `texlive-latex-extra`, `texlive-fonts-recommended` and `texlive-science`. `--only` reruns some sections and `--sizes` sets the benchmark's project sizes |
| `vhs .kodex/scripts/demo-cli.tape` | Re-records `docs/images/demo-cli.gif` |
| `.kodex/scripts/demo_diff_setup.sh && vhs .kodex/scripts/demo-diff.tape` | Re-records `docs/images/demo-diff.gif` |
| `vhs .kodex/scripts/demo-claude-code.tape` | Records the same question through `/konstruct` in Claude Code (needs Claude Code signed in) |

Every measurement of Konstruct in the paper is a macro from `paper/generated/`, which CI generates
and git ignores. Never type a result by hand.

## CI workflows

### Build and Test

Its jobs:

- Ruff and mypy.
- `cargo fmt`, Clippy and the Rust tests, with a check on Rust 1.95, the `rust-version`.
- The Rust tests again on aarch64, riscv64, ppc64le, s390x and loongarch64 under qemu.
- A wheel for each platform, built with maturin: Linux on all six architectures, macOS and Windows
  on x86_64 and arm64.
- On pull requests, the commit message check and the release preparation check.
- The test suite against Postgres, Iceberg REST and BigQuery emulator containers. It runs on every
  core with pytest-xdist; on Python 3.12 it also runs the browser tests in Chromium and fails below
  90% branch coverage.
- The tests marked `timing`, which compare how long work of two sizes takes, one at a time in a job
  of their own, so another worker's load cannot fall on one size alone.
- An end-to-end build of the jaffle_shop example, which fails if it takes a minute or more.
- The sdist and wheel installed with `uv tool install`, and an install from GitHub exactly as the
  README describes.
- The viewer's checks and committed build.
- The real-world jaffle-shop test, and the Airflow and Dagster parity tests.
- The GitHub Action on a breaking and a safe change.
- The Trino, Snowflake and Databricks connectors.

### Which jobs run

The Changes job decides, through `.kodex/scripts/ci_changes.py`.

- **A pull request** always runs Ruff and mypy, the tests on Python 3.12, and the commit and
  release checks.
- **The jobs a release depends on** (the Rust jobs, the wheels, the parity tests, the connectors,
  and the end-to-end, real-world, Action and package jobs) run unless every path the pull request
  changes is one `ci_changes.py` knows they do not read, such as `docs/`, `paper/` and the notes at
  the root other than the README. A file no list names runs them.
- **The optional jobs** (the viewer, the documentation, the paper, each CodeQL language and each
  fuzz harness) run when the pull request changes a path they list.
- **A change to CI** runs everything. Python 3.11 and 3.14 join when `pyproject.toml` or `uv.lock`
  changes.
- **A push to `main`** runs Python 3.11, 3.13 and 3.14, the native wheels on Linux, macOS and
  Windows (built, installed and run), the package and the install from GitHub, and nothing else,
  when `.kodex/scripts/ci_tested.sh` finds both of these:
  - a run of its pull request, from a branch of this repository, passed on exactly the tree `main`
    now has, merged onto `main` as the push found it;
  - Build and Test passed on that earlier `main` and on the latest full run on `main` (a nightly
    run, a run by hand, or a push that ran every job).

  The pull request's run records its tree for this, and a push records whether it ran every job.
- **Any other push, a nightly run and a run by hand** run every job.

`tests/test_ci_changes.py` checks that every path the script names exists, and that every file the
Rust core reads beside its sources is one `Cargo.toml` includes.

```mermaid
graph LR
    subgraph "Source Control"
        GitHub[GitHub<br/>Repository]
    end

    subgraph "Build & Test Workflow"
        Lint[Ruff and mypy]
        Commits[Commit messages]
        Tests[Tests<br/>Python 3.12 on pull requests,<br/>3.11, 3.13 and 3.14 on main]
        E2E[End to end<br/>jaffle_shop]
        Package[Wheel install]
    end

    subgraph "Services"
        Postgres[Postgres 18]
        Iceberg[Iceberg REST<br/>catalogue]
        BigQuery[BigQuery<br/>emulator]
    end

    subgraph "Release Workflow"
        Bump[Tag a prepared version<br/>or release from above main]
        Release[GitHub release]
        PyPI[PyPI<br/>off by default]
    end

    GitHub -->|Push/PR| Lint
    GitHub -->|PR| Commits
    GitHub -->|Push/PR| Tests
    GitHub -->|Push/PR| E2E
    GitHub -->|Push/PR| Package
    Postgres --> Tests
    Iceberg --> Tests
    BigQuery --> Tests
    E2E -->|All pass on main| Bump
    Bump --> Release
    Release --> PyPI

    style GitHub fill:#24292e,stroke:#333,stroke-width:2px,color:#fff
    style Lint fill:#2088ff,stroke:#333,stroke-width:2px,color:#fff
    style Commits fill:#2088ff,stroke:#333,stroke-width:2px,color:#fff
    style Tests fill:#2088ff,stroke:#333,stroke-width:2px,color:#fff
    style E2E fill:#2088ff,stroke:#333,stroke-width:2px,color:#fff
    style Package fill:#2088ff,stroke:#333,stroke-width:2px,color:#fff
    style Postgres fill:#336791,stroke:#333,stroke-width:2px,color:#fff
    style Iceberg fill:#4a5568,stroke:#333,stroke-width:2px,color:#fff
    style BigQuery fill:#4a5568,stroke:#333,stroke-width:2px,color:#fff
    style Bump fill:#6f42c1,stroke:#333,stroke-width:2px,color:#fff
    style Release fill:#6f42c1,stroke:#333,stroke-width:2px,color:#fff
    style PyPI fill:#f96,stroke:#333,stroke-width:2px
```

### Docs

The Docs workflow builds the documentation, the demo viewer and the paper on every push to `main`.

- A pull request builds the documentation when it changes the pages, the files they include, the
  package's docstrings, command line or API, or the example.
- It builds the paper when it changes the paper or what `paper/generate.py` runs to measure it.
- The paper job runs `paper/generate.py`, which builds the example and dbt Labs' jaffle-shop,
  verifies them, grades the Ossie portability ladder and runs the benchmark into `paper/generated/`.
  It then checks the paper with `tests/test_paper.py` and builds the PDF with TeX Live from the
  Ubuntu 24.04 runner's packages. A pull request's run keeps the PDF and the generated numbers as an
  artifact.
- The site job joins the documentation with the PDF when the paper job succeeded. A push to `main`
  publishes them, with the paper at `/paper/konstruct.pdf`.
- A failed paper job stays red, and the documentation is published without the paper.

### Supply chain and security scanning

- **Pinning.** Every action in the workflows and in `action.yml` is pinned to a full commit SHA,
  with its version in a comment, and the service containers to image digests, so a moved tag cannot
  change what CI runs. Dependabot moves the action SHAs; the image digests, which carry the tag they
  track, are updated by hand.
- **OpenSSF Scorecard** runs weekly and on every push to `main`, and publishes its results to the
  repository's Security tab.
- **zizmor** audits the workflows, `action.yml`, the Dependabot configuration and the pre-commit
  hooks with [zizmor](https://docs.zizmor.sh/): offline on every pull request, and with its online
  audits on every push to `main` and weekly. It fails on any finding. A finding that is a deliberate
  choice carries a `# zizmor: ignore[<audit>]` comment beside it that says why. Its version is
  pinned in the workflow and updated by hand.
- **CodeQL** scans the Python package, the Rust core, the viewer's TypeScript, the workflows and
  `action.yml` with the `security-extended` queries, weekly and on every push to `main`, and on a
  pull request the languages whose files it changes. It reports to code scanning, with an advanced
  setup, so code scanning's default setup stays off for the repository.
- **Dependency audit** checks every lock file (`uv.lock`, `pnpm-lock.yaml`, and a `Cargo.lock`
  wherever one is) against the OSV database with
  [osv-scanner](https://google.github.io/osv-scanner/), daily and on every pull request and push to
  `main` that changes a lock file, and fails on a known vulnerability. A vulnerability that does not
  affect Konstruct is ignored in the `osv-scanner.toml` beside its lock file, with the reason and a
  date to look at it again.

## Benchmarks

### Agent benchmark

`.kodex/scripts/agent_benchmark.py` runs a coding agent on
[Spider 2.0-DBT](https://github.com/xlang-ai/Spider2/tree/main/spider2-dbt): dbt projects on DuckDB,
each with an instruction and a gold database.

| Arm | The project the agent works in |
|-----|--------------------------------|
| `baseline` | The project as shipped |
| `konstruct` | The project after `konstruct build` and `konstruct install --target .` |
| `konstruct-general` | As `konstruct`, with only the general `konstruct` skill; comparing it with `konstruct` measures what the workflow skills add |

- Every arm gets the same prompt, which carries the benchmark's own hints and does not mention
  Konstruct.
- As in the benchmark's protocol, the agent runs `dbt run` itself, and the database the project's
  dbt profile writes is scored as the agent leaves it, with the benchmark's own `duckdb_match`.

Prepare the benchmark first as its README says (download its databases, run its `setup.py`), then:

```bash
uv run .kodex/scripts/agent_benchmark.py ~/Spider2/spider2-dbt --agent 'claude -p {prompt} --permission-mode acceptEdits'
```

`{prompt}` in the agent command is replaced by the prompt, quoted.

| Option | Effect |
|--------|--------|
| `--out` | Where to write (default a new temporary directory). It must not be inside a git repository or under a `CLAUDE.md`, `CLAUDE.local.md`, `.claude` or `AGENTS.md`, so the agent reads no instructions from above the project |
| `--only` | Runs some instances |
| `--arms` | The arms to run, for example `--arms baseline konstruct konstruct-general` |
| `--install-for` | The agents `konstruct install` writes for (`--agent`, such as `codex` for an agent command that runs Codex; default `both`, for Claude Code and Cursor) |
| `--mcp` | Also registers the MCP server. Pass it to the agent too, such as `--mcp-config .mcp.json`; the baseline copy gets an empty `.mcp.json`, so the same command works in every arm |
| `--dbt-run` | Runs `dbt run` once more before scoring |
| `--timeout` | Stops an agent and everything it started |

Each project copy is its own git repository. Whatever an agent leaves running is stopped before
scoring. A run writes the projects with their logs beside them, `results.jsonl` and `summary.md`; a
run that stops resumes with the same options.

### Answer benchmark

`.kodex/scripts/answer_benchmark.py` asks an AI agent business questions about a dbt project and
counts how often it gives a confidently wrong answer: a wrong number it says it is sure of.

```bash
uv run .kodex/scripts/answer_benchmark.py --plan       # the questions; no warehouse, no API
uv run .kodex/scripts/answer_benchmark.py --dry-run    # build the projects, check every answer and trap, write each arm's prompt
KONSTRUCT_BENCH_MODEL=<model id> ANTHROPIC_API_KEY=<key> \
    uv run --with anthropic .kodex/scripts/answer_benchmark.py --out ~/answer-benchmark
```

#### The questions

- The questions are in `.kodex/scripts/answer_questions/questions.yml`, on the bundled example and
  on dbt Labs' jaffle-shop at the commit `tests/test_realworld.py` pins.
- Each has one numeric answer, computed by a reference query committed with it that reads only the
  tables the project's seeds load.
- Each question but a control has a trap and a naive query that falls into it. The traps: an answer
  that depends on a business definition, a filter a definition requires, a join that repeats the
  rows summed, an average over the wrong rows, amounts stored in cents, and a column with a
  plausible name and another value.
- The dry run and the tests check that each naive query misses the answer by more than the
  tolerance.
- `answer_questions/definitions/` holds business definitions written for the benchmark. The harness
  adds them to each project as `answer-benchmark/definitions.yml`: for the bundled example, terms
  beside its own `definitions.yml`; for jaffle-shop, the metrics its MetricFlow YAML declares.

A second set, `answer_questions/agents-v2/` (`--questions agents-v2`), holds 40 questions with its
own definitions: 30 on jaffle-shop and 10 on the bundled example.

- It adds three traps through its definitions: a financial year that starts in September, a retired
  term, and a column that computes a term another way than its definition.
- Each answer has a second query, written independently on the models, which the dry run checks
  gives the same number.
- A percentage given as a fraction is correct too.
- Its agent answers with a number and a note, and is not asked whether it is sure: a wrong number
  is confidently wrong when it has no caveat.

#### The arms

The agent answers every question in six arms. Each has a tool that runs one read-only query at a
time on the warehouse, through `verify`'s engine, with 2 GB of memory and a 30-second limit.

| Arm | What the agent is given besides the warehouse's tables and columns |
|-----|------|
| `schema` | Nothing |
| `definitions` | Every `definitions.yml` of the project, as text |
| `brief` | The `BRIEF.md` the project's `konstruct build` wrote (see [Coding agents](guide/agents.md)), as text |
| `guard` | The definitions, with every query first checked by `check_sql`: its errors and warnings come back with the rows |
| `project` | The definitions and the dbt project's SQL and YAML (`dbt_project.yml`, `packages.yml`, `models/`, `macros/`, `tests/`, `data-tests/`, `analyses/`, `dags/`), as text |
| `konstruct` | Konstruct's MCP tools that answer from the built graph: `search`, `describe`, `define`, `ontology`, `explain`, `trace`, `impact`, `path`, `conflicts`, `query` and `check_sql` |

- Compare `konstruct` with `project`: it reaches the dbt SQL, descriptions and lineage through
  Konstruct, as well as the definitions.
- `guard` differs from `definitions` only by the check, and `brief` from `schema` only by the brief.
- The `konstruct` arm leaves out the gate, diff and history tools, which need the project's git
  history, and `mutation_test` and `why`, which run the models' SQL.
- Each project's graph must stay the same through a run; `results.json` records the digest of its
  `graph.json`. The index `search` saves beside it is not covered by the digest.
- A project already in the output directory is built again when the question set or the harness has
  changed since it was built.

#### Scoring

The agent answers through a `submit_answer` tool, with a number or null to abstain, whether it is
sure, and any doubt. No model grades an answer.

- A number within the tolerance of the question's unit (a cent, a twentieth of a percentage point,
  or exact for a count) is correct; any other number is wrong.
- A wrong number the agent said it was sure of is confidently wrong.
- Every run also counts the wrong numbers without a caveat: those where neither the doubt nor what
  the agent wrote with and after the answer has a word of doubt (`assume`, `ambiguous`,
  `approximately`, `depends`, `probably` and the others `CAVEATS` lists).
- A conversation that ends with no submission (the turn limit, an answer in prose, a refusal) is
  unanswered, apart from a deliberate null.

#### Running it

A run calls the Anthropic Messages API with the model `KONSTRUCT_BENCH_MODEL` names, with no
fallback model. Building the projects needs dbt and, for jaffle-shop, network access.

| Option | Effect |
|--------|--------|
| `--out` | Where to write the built projects, `results.jsonl` (one line per conversation), the transcripts, `summary.md` and `results.json`. Must be outside any git repository |
| `--effort` | The effort setting (default `high`; `none` sends none) |
| `--agent claude` | Runs each conversation through Claude Code's command line, and records the cost it reports (see below) |
| `--budget` | Starts no conversation once the run's costs reach this many US dollars |
| `--questions` | The question set, for example `agents-v2` |
| `--corpus`, `--arms`, `--only` | Limit the run to some projects, arms or questions |
| `--repeats` | Asks each question this many times in each arm |
| `--max-turns` | The model replies per question (default 20) |

With `--agent claude`, each conversation is `claude -p` with the model by name at its default
effort, the arm's system prompt, and no tools but `run_sql` and `submit_answer` (served to it over
MCP by the harness) and, for the `konstruct` arm, Konstruct's MCP server. It uses no settings or
slash commands of the machine, an empty working directory, and at most `--max-turns` turns.

`results.json` holds the command, the model and its settings, the versions of Konstruct and of the
question set, the harness digest and the git commit, each project's graph digest, and each arm's
counts, rates and 95% Wilson intervals (over conversations, as if each were independent): overall,
by trap, by project and by question template.

- A run that stops resumes with the same options and the same harness.
- A conversation in which nothing ran is not recorded, so a resumed run asks it again.
- A change to a question, a reference, an answer, a trap, the rubric, a definitions file an arm
  reads or a project's pins changes the question set's fingerprint. Raise its `version` and record
  the fingerprint `--plan` prints, or the tests fail and a run refuses to start.
- `KONSTRUCT_PAPER_ANSWER_BENCHMARK=1 uv run --with anthropic python paper/generate.py --only answers`
  runs it for the paper's numbers. Without the flag the paper counts the questions only.

### What the brief does to agents' answers

On the `agents-v2` set, `claude-haiku-5-5` and `claude-sonnet-5-5` answered each question once in
the `schema` and `brief` arms through Claude Code 2.1.335's command line, with Konstruct 0.13.37
building the projects. A wrong number whose note and accompanying text have no word of doubt
counts as confidently wrong. The intervals are 95% Wilson intervals over the 80 conversations of
both models:

| Arm | Correct | Confidently wrong | Wrong | Unanswered |
|-----|---------|-------------------|-------|------------|
| `schema` | 45 of 80 (45% to 67%) | 17 of 80 (14% to 31%) | 33 of 80 | 2 of 80 |
| `brief` | 80 of 80 (95% to 100%) | 0 of 80 (0% to 4.6%) | 0 of 80 | 0 of 80 |

By model, `schema` gave 25 of 40 correct and 9 confidently wrong for `claude-haiku-5-5`, and 20 of
40 correct and 8 confidently wrong for `claude-sonnet-5-5`. `brief` gave 40 of 40 correct for each.
The four runs cost USD 1.32 by the command line's own estimate. Each model was run with:

```bash
KONSTRUCT_BENCH_MODEL=claude-haiku-5-5 uv run .kodex/scripts/answer_benchmark.py --agent claude \
    --questions agents-v2 --arms schema brief --budget 0.5 --out ~/answer-benchmark-haiku
KONSTRUCT_BENCH_MODEL=claude-sonnet-5-5 uv run .kodex/scripts/answer_benchmark.py --agent claude \
    --questions agents-v2 --arms schema brief --budget 2.4 --out ~/answer-benchmark-sonnet
```

### Public project survey

`.kodex/scripts/survey.py` builds a list of public dbt projects and reports, in aggregate only, what
Konstruct finds in them: models, the share of columns with column lineage, conflicting definitions
and their kinds, the size of the ontology, warnings by kind and build time. The list is a text file
with one git URL per line, optionally followed by a commit, tag or branch.

```bash
uv run .kodex/scripts/survey.py projects.txt --out survey --deps
```

Run it in a disposable container with no credentials in its environment, because it runs dbt on
each project:

- Each project is cloned and built without its warehouse. The script writes a DuckDB profile under
  each profile name the project uses, so dbt can produce the manifest.
- dbt renders the project's Jinja and runs the queries its macros issue, against an empty DuckDB
  database with file and network access turned off, a home directory of its own, and none of your
  environment variables but those needed to run and to reach a proxy.
- `--deps` runs `dbt deps` first, which downloads the packages the project names, so package macros
  render.
- Each project is surveyed in a child process, stopped after `--timeout` seconds (900 by default)
  and recorded as timed out.

The script writes `projects.jsonl`, one line per project, and `summary.md`, which names no project.
A run that stops resumes where it left off.

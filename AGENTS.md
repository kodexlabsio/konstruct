# Konstruct

An ontology of a business derived from its data stack (dbt, SQL, Airflow, Dagster, Spark, Looker and
Power BI), with the column-level lineage beneath it checked against the warehouse and each change
checked before it merges, by Kodex Labs, MIT licensed. Konstruct reads a data repository and its
warehouse and builds a graph (`konstruct-out/graph.json`, `REPORT.md`, `graph.html` and
`ontology.yml`) that people and coding agents query from a CLI, a Python API, an MCP server, a GitHub
Action and a single offline HTML page.

- `README.md` is the overview; the full documentation is in `docs/` (Sphinx, published to
  https://kodexlabsio.github.io/konstruct/).
- `../kodexlabs.io/DESIGN.md` is the design system the viewer and the docs theme follow.

## Layout

| Path | Contents |
|------|----------|
| `konstruct/` | The Python package, in subpackages by role (a bare `src/` cannot work, see below). The public API is `konstruct.Project` and the names `konstruct/__init__.py` exports |
| `konstruct/core/` | `graph.py` (the names of the graph model, `Graph`, `Node`, `Edge` and `Step`, which the Rust core implements), `sql.py` (sqlglot column lineage, canonical expressions), `jsonio.py` (JSON in and out through the core's reader and encoder, see the `src/` row, files written whole by the core), `yamlio.py` (every YAML read, through the core's reader in `src/yaml/`), `files.py` (the names of `laws.json` and `konstruct.lock`, apart from the modules that load sqlglot to read them) |
| `konstruct/inputs/` | `dbt.py`, `dbt_commit.py` (a dbt manifest as a commit's files are), `dialect.py` (the SQL dialect a build reads SQL in and where it came from, and the one a dbt profile names), `jinja.py`, `airflow.py` and `dagster.py` (the names of the readers and the renderer in the Rust core, see the `src/` row), `spark.py` (the names of the Spark reader in the Rust core, see the `src/` row), `bundle.py` (Databricks asset bundles), `looker.py`, `powerbi.py`, `loaders.py`, `ingestion.py`, `hcl.py` (the names of the Terraform reader in the Rust core, see the `src/` row), `adf.py` and `ssis.py` (the names of the readers of Data Factory, Synapse and Fabric pipelines and of SSIS packages in the Rust core, see the `src/` row), `alteryx.py` and `informatica.py` (the plugin inputs for Alteryx workflows and PowerCenter exports, over the readers in the Rust core, see the `src/` row), `warehouse.py`, `usage.py` (the names of the query-history counts and texts in the Rust core, see the `src/` row, and the drivers that run their SQL) |
| `konstruct/engine/` | `build.py` (discovery, the build and its cache), `config.py`, `watch.py` (which inputs changed since the build), `worker.py` (parallel SQL analysis), `pipelines.py` (a plan from `src/adf/` or `src/ssis/` applied to the graph: dags, tasks, tables, column lineage and formulas), `snapshot.py` (a commit's files from git's objects, and the user's private cache; the reading of git's listing and the choice of what to write are in the Rust core, see the `src/` row) |
| `konstruct/semantics/` | `definitions.py`, `glossary.py` (glossary files, read by the Rust core in `src/glossary/`), `vocabulary.py`, `ontology.py`, `world.py`, `world_facts.py` (the records of the world as facts two builds are compared by, `World` and `WorldChange`, over the core in `src/facts/`), `ossie.py`, `registry.py` and `ontologies/` (the ontology packs) |
| `konstruct/analysis/` | Questions over the graph: `query.py` (the result classes and their text; the questions are answered by the Rust core, see the `src/` row), `semantic.py` (search by meaning), `explain.py`, `identity.py`, `conflicts.py`, `diff.py`, `gate.py`, `verify.py`, `laws.py` (data laws), `history.py`, `timeline.py` (the world at each commit), `lock.py` (the lineage lockfile), `seedfiles.py` (the names of the dbt seed reader in the Rust core, see the `src/` row), `handshake.py` (a private data handshake: the rows, the entity and metric through the ontology, the files and what each step reveals; the protocol is in the Rust core, see the `src/` row), `proofs.py` (the queries that make a proof and the files it is written to, over the core in `src/proof/`), `atlas.py` (the features read from a metric's definition for the definition atlas, and the names of its benchmark in the Rust core, see the `src/` row), `answers.py` (the queries an answer may cite: checked with `check_sql`, run read-only in verify's sandbox and kept as results by id, and `verify_answer`), `guard.py` (the names of the answer guard in the Rust core, see the `src/` row), `memory.py` (the crew's business memory: the facts an item is pinned to and their digests now, over the store in the Rust core, see the `src/` row), `attest.py` (the run records ask, crew and agent write, the definitions' digests now, and the ledger, its verification and sample written and described, over the core in `src/attest/`) |
| `konstruct/outputs/` | `report.py`, `html.py`, `export.py`, `briefing.py` (the crew's briefing as Markdown and as one offline page in the views' style), `viewer.html`, the built graph viewer, and `views/`, the MCP App views. Both are generated by `pnpm build`; never edit them by hand |
| `konstruct/interfaces/` | `cli.py`, `project.py` (the Python API), `mcp_server.py`, `untrusted.py` (the notice the MCP server and the hook mark repository text with, and `private`, which hides the project's and the home directory's paths, without the MCP SDK), `claude.py` (the conversation with Claude: the Messages API through the optional Anthropic SDK, a manual tool loop with every tool input checked against its schema, the bounds, the usage and its cost, and `Replay`, the recorded client of the tests), `ask.py` (`konstruct ask`: the tools, the guard's rounds and the receipt), `agent.py` (`konstruct agent`: the copy, `edit_file` and the checks a change must pass), `crew.py` (`konstruct crew`: the roles, the runner every agent computes with, the claims and the Auditor, the run, its outputs and the watch), `crew_bus.py` (the crew's typed messages, the bus, the shared budget and each agent's tool loop over `claude.Conversation`), `skill.py`, `console.py`, `status.py`, `layout.py` (the names of the terminal layout in the Rust core, see the `src/` row), `github.py` (a public repository on GitHub fetched into a temporary partial clone, bounded in size and time, for `build`), `pull_request.py` (a pull request fetched the same way for `review`) |
| `Cargo.toml`, `src/`, `benches/` | The Rust core, built by maturin as `konstruct._core`: the graph model (`src/model/`: `Graph`, `Node`, `Edge`, `Step`), reading graph.json and every other JSON document (`src/json/`, `src/load/`) and writing them, Python values as JSON text in one encoder (`src/write/encode.rs`, behind `konstruct.core.jsonio`), with files put on disk whole (`src/write/`), graph walks and paths, the questions asked of a graph (`src/model/graph/query.rs`: impact, trace, path, search, describe, define, list and the free-text query, filling the result classes of `konstruct.analysis.query`; `src/difflib.rs`, Python's `SequenceMatcher` and `get_close_matches` for the names a typo may have meant), relation names, the walk of a repository's files and the record of what a build read (`src/discover/`), the columns of the Parquet and CSV files a project ships and its queries read by path (`src/datafile/`), ranked search, Kafka Connect topic routing in linear time (`src/route.rs`), search by meaning (`src/vector/`), the shortest chain of joins over declared foreign keys (`src/keypath/`), the formula identity test (`src/identity/`), the world's facts that two builds are compared by (`src/facts/`: the digest of each column's composed formula, the facts of a graph's world, the keys of metrics that share a name, and the comparison of two worlds), the conformance check of platform semantic layers (`src/conform/`: the readers of Snowflake semantic view statements and of Snowflake and Databricks YAML, and the verdicts), business glossaries read as definitions and their graph of `uses` (`src/glossary/`), the one YAML reader (`src/yaml/`: PyYAML's scanner, parser and safe constructors, YAML 1.1, behind `konstruct.core.yamlio`) and the readers of Airflow DAG files (`src/airflow/`) and Dagster definitions (`src/dagster/`), which share Python's syntax tree (`src/pysyntax/`), ODCS data contracts written and checked (`src/odcs/`), the renderer of dbt's Jinja (`src/jinja/`), the definition atlas (`src/atlas/`: a metric's name as a concept, the variants the public projects define it as, and how a definition differs from the most common one, behind `konstruct.analysis.atlas`), the SQL, the counts per column and the query texts of warehouse query history (`src/usage/`, behind `konstruct.inputs.usage`), the dbt seed files a project names, checked, opened without following a link, copied in chunks and read into DuckDB (`src/seedfiles/`, behind `konstruct.analysis.seedfiles`), the proofs of metrics, their Merkle sum tree, canonical row encoding, openings, sampling and audit (`src/proof/`, behind `konstruct.analysis.proofs`), the Spark reader (`src/spark/`: PySpark files, Databricks notebooks and `.ipynb`, and Delta Live Tables, with each DataFrame followed as the query that makes it and each write one SQL statement, behind `konstruct.inputs.spark`), the readers of Azure Data Factory, Synapse and Fabric pipelines (`src/adf/`: the JSON of pipelines, datasets, linked services, data flows and triggers, ARM templates and Fabric items, dynamic content evaluated over literal defaults, the Mapping Data Flow script and its expressions) and of SSIS packages (`src/ssis/`: `.dtsx`, `.dtproj` and `.conmgr` as XML, data flows followed by lineage id, behind `konstruct.inputs.adf` and `konstruct.inputs.ssis`), which both give the plan (`src/plan/`: pipelines, tasks and the tables they write, with a column's reads and formula) that `konstruct.engine.pipelines` applies, and the reader of HCL, Terraform's configuration language, for resource arguments (`src/hcl/`: its tokens, its parser and the `Block` and `Ref` records, behind `konstruct.inputs.hcl`), the crew's memory (`src/memory/`: a content-addressed store of items pinned to facts by digest, the index of their keys and the invalidation against the facts now, visiting each key and each pin once, saved under a lock over what another run saved, behind `konstruct.analysis.memory`), the redaction of secrets in what the crew writes and sends, in one pass (`src/crew/`), the ledger of agent runs (`src/attest/`: each run measured from its sealed record, read without following a link, a Merkle sum tree over the runs carrying their totals, the canonical ledger signed with ed25519, its checks, and samples drawn by value or uniformly with each run's path, behind `konstruct.analysis.attest`), the answer guard (`src/guard/`: the numbers of a text, read after Unicode compatibility normalisation, the references a model writes in their place, rendered, and each number written by hand refused, or traced to a computed value, behind `konstruct.analysis.guard`), what an answer may rest on (`src/answers/`: the files a query may load, `read_file` may read and `konstruct agent` may edit, and which columns of a result are constants its query states rather than values read from the data, behind `konstruct.analysis.answers`), a decision stated as a change to a twin's raw columns, read, applied exactly and compared across runs (`src/simulate/`: the grammar, the change made on the drawn columns with the rows that refer to them, and the interval of each metric's change, behind `konstruct.analysis.simulate`), a source table's change of shape stated, the SQL that reads it rewritten and the rewrite proved on twins (`src/heal/`: the grammar, the rewrite of a statement by its tokens and scopes over the reader of `src/redefine/sql.rs`, and the transform of a twin to the new shape, behind `konstruct.analysis.heal`), styled text, display widths, tables, trees, wrapping and SQL highlighting for the terminal (`src/layout/`, behind `konstruct.interfaces.layout`, its width tables written by `.kodex/scripts/generate_layout_tables.py`), what a commit's files are and which to write, from git's listing: links followed within the commit, data files told from Git LFS pointers, and what a tree written before needs done (`src/snapshot/`, behind `konstruct.engine.snapshot`, which runs git and writes the files), the private data handshake between two organisations (`src/handshake/`, behind `konstruct.analysis.handshake`: identifiers normalised, hashed to ristretto255 and blinded by a secret scalar for private set intersection, additive ElGamal for a sum over the overlap, the offer, answer and receipt files read with caps and every point checked, the 0600 state file), Alteryx workflows, apps and macros (`src/alteryx/`) and Informatica PowerCenter exports (`src/informatica/`) read as XML and compiled to one SQL statement per table written, which the build analyses as it does any SQL (their tools' and transformations' expression translators; the SQL quoting, the expression parser and the dialect sniffing they share are in `src/flowsql/`, and the bounded XML reader, with its limits on size, nodes and depth and no document type declaration, in `src/xmlin.rs`), with assembly for each architecture beside the module that declares it: the JSON scan (`src/json/`), JSON string escaping (`src/write/`) and integer digits (`src/write/digits/`), FNV-1a (`src/fnv/`), word boundaries (`src/words/`), substring search (`src/substring/`), the scan for the words that mark Airflow and Dagster files (`src/scan/`), the int8 inner product (`src/vector/dot/`), and Montgomery multiplication and BLAKE2b compression (in `src/identity/`). `cargo bench --bench core` times it |
| `viewer/` | The viewer's source: Svelte 5 and strict TypeScript, built with Vite and pnpm |
| `package.json`, `pnpm-lock.yaml`, `tsconfig.json`, `vite.config.ts`, `svelte.config.js`, `.prettierrc` | The viewer's Node toolchain, at the root like `Cargo.toml` and `pyproject.toml` |
| `docs/` | Sphinx documentation in MyST Markdown, Read the Docs theme |
| `paper/` | The paper in LaTeX: `konstruct.tex`, `sections/`, `references.bib`, and `generated/` (not committed), which `generate.py` writes by running the experiments the paper reports |
| `tests/` | pytest suites, golden files in `tests/golden/` (the interface snapshots in `tests/golden/interfaces/`), fixtures in `tests/fixtures/`, the compatibility corpus in `tests/compat/`, and the Atheris fuzz targets in `tests/fuzz_targets/` (run by the Fuzz workflow; pytest does not collect them) |
| `examples/jaffle_shop` | dbt Labs' jaffle_shop_duckdb (Apache-2.0) with a DAG and `definitions.yml` |
| `.kodex/scripts/` | Project scripts: commit rules, services, benchmark, agent benchmark, compatibility snapshots, demo tapes, viewer build check |
| `claude-code-plugin/` | The Claude Code plugin, rendered from `konstruct/interfaces/toolkit/` by `.kodex/scripts/build_plugin.py` and listed in `.claude-plugin/marketplace.json` (`konstruct/plugins/` is Konstruct's own plugin system) |
| `licenses/` | The licence texts the sdist and wheel carry, each named for what it covers: `konstruct.txt` (a link to `LICENSE`), `ontology-packs-apache-2.0.txt` and `ontology-packs.txt` (written by `generate_packs.py`), `manrope.txt`, `jetbrains-mono.txt`, `odcs-schema-apache-2.0.txt` (the ODCS JSON Schema the tests validate against), `atlas-sources.txt`, `atlas-sources-licences.txt`, `atlas-sources-apache-2.0.txt` and `atlas-sources-notices.txt` (the public projects the definition atlas is read from, and their licences, written by `.kodex/scripts/build_atlas.py`) |
| `action.yml` | The GitHub Action |

## Commands

The root `Makefile` runs these by name (`make` lists its targets): `install`, `build`, `format`,
`format-check`, `lint`, `lint-fix`, `test`, `docs`, `paper`, `bench`, and `check` (format-check,
lint and test). A target that runs several tools runs them all and fails if any failed.

- `uv sync` then `uv run pre-commit install`: set up.
- `uv run pytest`: the tests. `eval "$(.kodex/scripts/services.sh up)"` first for Postgres,
  Iceberg REST and the BigQuery emulator; `uv run pytest --cov` must stay at or above 90%.
- `uv run ruff check`, `uv run ruff format`, `uv run mypy`: lint, format and type check (strict).
- `KONSTRUCT_UPDATE_GOLDEN=1 uv run pytest tests/test_golden.py tests/test_interfaces.py`:
  regenerate the golden CLI output, REPORT.md and the interface snapshots, then review the diff.
- `uv run python .kodex/scripts/compat_snapshot.py --ref vX.Y.Z`: add a tagged release to the
  compatibility corpus, in the batch after it is released.
- `pnpm install && pnpm check && pnpm test && pnpm build`, at the repository root, where
  `package.json` is: the viewer. Commit the rebuilt `konstruct/outputs/viewer.html` with the
  source; CI fails if they differ.
- `uv run --group docs sphinx-build -W -b html docs docs/_build/html`: the documentation. Warnings
  are errors, as in CI.
- `uv run .kodex/scripts/benchmark.py 500`: before and after changes to the build, SQL analysis
  or formulas.
- `cargo fmt --check`, `cargo clippy --all-targets --all-features -- -D warnings` and
  `cargo test`, at the repository root: the Rust core. CI also checks it with Rust 1.95, its
  `rust-version`. `uv sync` and `uv run` rebuild the extension after a change under
  `src/`, so the Python tests run against it.
- `uv run python paper/generate.py`, then `cd paper && latexmk -pdf konstruct.tex`: the paper.
  Every measurement of Konstruct in it is a macro from `paper/generated/`, which CI generates and
  git ignores; never type a result by hand. `tests/test_paper.py` fails on a number outside a
  sentence that cites its source, and on a command, MCP tool or export format the paper misses.

Run the tests, ruff, mypy and, for viewer changes, `pnpm check` and `pnpm test`, and for Rust
changes `cargo fmt --check`, Clippy with `-D warnings` and `cargo test`, before finishing a
change; `make check` runs all of them.

## Rules

- **A Rust engine with assembly beneath it, behind a Python surface.** The engine is written in
  Rust, with assembly for the high-throughput paths (scanning, parsing, hashing and numeric
  kernels). Python is the surface only: `konstruct.Project`, the names `konstruct/__init__.py`
  exports, the CLI, the MCP server and the plugin API keep their signatures and behaviour while
  the work beneath them moves to Rust. New engine code is written in Rust, or in C where a
  measurement shows C is the fastest choice for that component. Konstruct aims to be the fastest
  tool of its kind, so a claim of speed comes with a benchmark against the other tools. A Python
  module moves whole: its replacement passes the module's existing tests, and its Python is then
  deleted.
- **One implementation per component, never a fallback.** Code written in Rust or assembly has no
  Python, Rust or other twin: when a component moves to Rust its Python version is deleted, and an
  assembly routine has no Rust version. Konstruct supports every modern architecture (x86_64,
  aarch64, riscv64, ppc64le, s390x and loongarch64), each with its own assembly, and fails to
  build anywhere else rather than falling back.
- **Never import or execute user code.** DAG and Dagster files are read as syntax trees by the
  Rust core, with `ruff_python_parser` (`src/pysyntax/`), which only builds the tree and never
  evaluates, imports or reaches the file system; dbt Jinja is rendered in a sandbox. Only
  `konstruct verify` runs a model's SQL, and never commits anything to the warehouse.
- **Never break users.** graph.json, the `--json` output, the MCP tools, the CLI's commands,
  options and exit statuses, the Python API and the `konstruct.toml` keys are interfaces. Add to
  them freely; a removal, a rename or a change of meaning is a breaking change, marked with both
  `!` after the type and a `BREAKING CHANGE:` footer. A JSON document's `format_version` changes
  only then, and readers accept every earlier format. `tests/test_interfaces.py` and the corpus in
  `tests/compat/` check this, and the commit check refuses an unmarked removal.
- **Good taste.** Prefer the data structure that makes a special case disappear to the code that
  handles it, and deleting code to adding it.
- **Numbers before claims.** A claim about performance comes with a measurement that anyone can
  repeat, committed with the change (`.kodex/scripts/benchmark.py`, `tests/test_scale.py`, or the
  numbers in `docs/performance.md` with the command that produced them).
- **Every claim about lineage is tested.** A lineage fix comes with a small failing case (usually
  in `tests/test_sql.py`). Changes to what Konstruct claims should hold under `konstruct verify`.
- **The README and the docs say what a user would notice**: a new command, option, input,
  limitation or number. The detailed reference is in `docs/`; keep the README an overview.
- **No peripheral information in the README or docs.** Describe what Konstruct does and how to use
  it. Do not write how a feature was tested or what it has not been tested against (stubs,
  emulators, "not yet run against a real ..."), when a fact was checked, notes about how the work
  was done, or caveats that do not change what a reader does. Test details belong in the tests
  and, for contributors, the test table on the development page.
- **The name** is Konstruct in prose, page headings and UI, and `konstruct` where it is typed: the
  command, package, file names (`konstruct.toml`, `konstruct-out/`), URLs, environment variables
  (`KONSTRUCT_*`), the `--version` output and the `konstruct:` prefix on progress messages.
- **No business material in the repository.** Do not write business, market, fundraising or pricing
  material into this repository, its pull requests or its commit messages. The commit-message
  check rejects the common words.
- **Do not publish** to PyPI, or post anywhere outside this repository, without Dom's go-ahead.
- **Do not name any Kodex Labs client** in code, docs, tests, examples or commit messages, and
  keep Kodex Labs delivery material (engagement plans, pricing, evaluation harnesses, client
  publishers) out of this repository.

## Commits and Releases

- Conventional Commits with the scopes in `.kodex/scripts/check_commit_message.py`, sentence-case
  subjects, lines of at most 100 characters and no AI attribution of any kind. Hooks check this.
- Commits are signed through 1Password. If signing fails with "failed to fill whole buffer",
  1Password is locked: ask for it to be unlocked. Never bypass signing.
- main is protected: changes arrive through pull requests, and nothing pushes to main. Changes
  accumulate on a branch as separate commits and merge in batches, about once an hour, by rebase,
  so each commit stays on main. The batch's last commit runs `.kodex/scripts/prepare_release.py`
  (after rebasing on main), which sets the next version and changelog from every releasable commit
  since the last tag; once it is merged and CI passes, `.github/workflows/release.yml` tags and
  publishes that version. A batch's pull request title is plain words, not a Conventional Commits
  header: CI counts a header title as a commit, as a squash merge would make it one.
  Releasable changes merged without it are released by the workflow from a commit above main.
  While the version is 0.x a release is a patch; only a breaking change (`feat!:` or a
  `BREAKING CHANGE:` footer) gives the next minor. Do not write a body line that starts with
  "BREAKING CHANGE" unless the change is breaking, and never move the version to 1.0: the owner
  decides that.

## Writing Style

- British English (organisation, behaviour, licence as a noun).
- A neutral, technical tone; concise and precise. No emojis anywhere, no em dashes or en dashes.
- The README's opening (the tagline, the first paragraphs and the sections before Why Konstruct)
  and the GitHub description may sell: a category, the problem, why Konstruct is different.
  Claims about Konstruct must be checkable against the code, the tests or the evidence table. A
  third-party figure links its primary source, gives its year, says when it is a vendor survey or
  a prediction, keeps the source's meaning, and is never presented as a Konstruct result or
  saving. No business or funding material, as above. The documentation stays neutral and
  technical.
- `MANIFESTO.md` may state beliefs and commitments; every factual claim and every commitment in it
  must be true of the code and checkable. The paper stays neutral and technical, and its
  third-party figures follow the rules above.
- Comments explain why, not what. Docstrings describe intent and appear in the API reference.

## Formatting

- Python: ruff, single quotes (docstrings double), lines of 110, four-space indents.
- Viewer: Prettier with the kodexlabs.io settings (`.prettierrc`): single quotes, trailing
  commas, lines of 110, four-space indents (two for JSON and YAML), organised imports.

## Dependencies and Pins

Check each when updating packages, and remove it once it is no longer needed.

- **PyYAML**: no longer reads anything (the core's reader, `src/yaml/`, reads every YAML file, as PyYAML's
  safe loader did). It stays for the exception classes callers catch (`yaml.YAMLError` and
  `yaml.MarkedYAMLError`, which `yamlio` raises from what the core returns) and for the writers that
  emit YAML (`yaml.safe_dump`), and `tests/test_yaml_differential.py` reads with it to check the core.
- **sqlglot `<31`**: a major release changes AST shapes and lineage; raise the bound deliberately,
  with the golden files and `.kodex/scripts/benchmark.py` before and after.
- **mcp `<3`**: the protocol SDK's majors change the server API; raise it with `tests/test_mcp.py`.
- **TypeScript 6** in `package.json`: svelte-check supports `<7`.
- **fakesnow** is not a dev dependency: it pins an old sqlglot. The Snowflake test runs in its own
  CI job with `uv run --with fakesnow --with "snowflake-connector-python<5"`.
- **pnpm 12 lock file** is several YAML documents, so `check-yaml` runs with
  `--allow-multiple-documents`.
- **Dependabot viewer updates** can change the built page; rebuild and commit it before merging.
- **The package layout** is `konstruct/` at the root, with subpackages, built by maturin with
  `python-source = "."` and the extension at `konstruct._core` from the crate at the repository root.
- **PyO3 0.30**: every 0.x minor is a breaking release that changes the binding API; raise it
  deliberately, with `cargo test` and the full suite.
- **roxmltree `0.21`** (a direct dependency, MIT or Apache-2.0, with only memchr beneath it, already in the tree): `src/ssis/` reads `.dtsx` and `.conmgr` files and `Project.params` with it, as a tree without a stack of its own, and `src/xmlin.rs` parses the XML of Alteryx workflows and Informatica PowerCenter exports into a tree that is read and never run. Both parse with `allow_dtd: false`, so a document type declaration (and with it every entity, internal or external) is refused before it is read and no entity is declared, expanded or fetched, and with a size cap and a node limit (`src/xmlin.rs` refuses a file above 128 MiB, 4,000,000 nodes or 128 levels of nesting), so a hostile file costs a bounded amount; roxmltree has no resolver for external entities. Its `ParsingOptions` change between 0.x releases: raise it deliberately, with `cargo test ssis::`, `cargo test xmlin::`, `cargo test alteryx::`, `cargo test informatica::` and `tests/test_microsoft.py`.
- **ruff_python_parser `=0.0.10`** (with `ruff_python_ast` and `ruff_text_size` at the same
  version): the Python parser of the Airflow and Dagster readers. It is MIT licensed, from the Ruff
  project, and reads the syntax of Python 3.7 to 3.15 (match, PEP 695 and 696 type parameters,
  nested f-strings, t-strings, `except` without parentheses). It depends on `stacker`, which
  brings `psm` and `cc`: `psm` assembles a few lines for its target with a C compiler, so a job
  that builds the crate for another architecture needs that architecture's cross compiler (the
  qemu job installs `gcc-<triplet>`, and the wheel jobs build in cross containers). The parser
  grows its stack on the heap, so a file nested deeply costs memory, not a crash; `src/pysyntax/`
  refuses what would cost too much. Its API changes in every 0.0.x release, and 0.0.11 and later
  need a newer Rust than 1.95, our `rust-version`: raise it deliberately, with the Rust tests,
  `tests/test_airflow.py`, `tests/test_dagster.py` and `.kodex/scripts/orchestrator_benchmark.py`
  before and after, and move `rust-version` with it.
- **stacker `0.1`** (a direct dependency, already in the tree through ruff_python_parser, with `psm`): `src/stack.rs` asks it for room before the renderer of dbt's Jinja (`src/jinja/`) descends into an expression, a block, a macro or a value, and before the reader of HCL (`src/hcl/`) descends into a block, an expression or an interpolation, so a text that nests deeply continues on heap-allocated stack segments instead of overflowing a small thread stack. How deep a template may nest is bounded by counters (`src/jinja/parse.rs`, `src/jinja/eval.rs`) and how deep HCL may, by `MAX_DEPTH` in `src/hcl/mod.rs`, so what it costs in memory is bounded too. Remove it with the parser pin if both are ever dropped.
- **jinja2** is a dev dependency only: `tests/jinja_oracle.py` is the Jinja2 renderer Konstruct used before the Rust one, and `tests/test_jinja.py` renders every model of its projects with both and compares them. The package no longer imports it. Remove it, the oracle and the differential tests once the recorded corpus in `tests/golden/jinja_corpus.json` is enough.
- **libc `0.2`** (a direct dependency on Unix targets, already in the tree through tokio and stacker): `src/seedfiles/` opens a seed file with `openat` and `O_NOFOLLOW` one directory at a time, which std cannot, and the flags differ by platform. Remove it if std ever opens relative to a descriptor.
- **ed25519-dalek `3`** (a direct dependency with `default-features = false` and `zeroize`, BSD-3-Clause, on `curve25519-dalek` 5.1, which carries the fix for RUSTSEC-2026-0620 that 4.1.3 lacks, so no ignore entry in `osv-scanner.toml`): `src/proof/sign.rs` verifies and makes the signature of a proof, `verify_strict` over the proof's identifier, with a key the user supplies; Konstruct generates and stores none. Its public key parsing and `verify_strict` are what a signature's meaning rests on, so raise it deliberately, with `cargo test proof::` and `tests/test_proofs.py`.
- **curve25519-dalek `5`** (a direct dependency, with `precomputed-tables`, `alloc` and `zeroize` and no other default feature; it brings `subtle`, `zeroize`, `fiat-crypto`, `cfg-if` and `curve25519-dalek-derive`) and **getrandom `0.4`** (already in the tree): `src/handshake/` does its arithmetic on ristretto255, hashing identifiers to the group with SHA-512 and the Elligator map (`RistrettoPoint::from_uniform_bytes`), encoding in batches (`double_and_compress_batch`, so every blinding scalar is halved first) and drawing every secret from the operating system through getrandom. A major release changes the point and scalar API and the encodings the handshake files hold: raise it deliberately, with `cargo test` and `tests/test_handshake.py`, and never change the encoding without a new `format_version`. The crate is built with `opt-level = 3` in the dev profile (`Cargo.toml`) so the tests of the group do not take minutes.
- **anthropic `>=2.19,<3`** (the `ai` extra, and a dev dependency for the tests): the official SDK `konstruct ask`, `konstruct agent` and `konstruct crew` reach the Claude API through, in `konstruct/interfaces/claude.py` only, imported when a command builds the client, so Konstruct installs and runs without it and the commands exit 2 with the install hint. It is optional because it is needed only by the commands that call a model, and it brings its own HTTP stack. The loop uses its beta Messages streaming (`client.beta.messages.stream`, the server-side fallback beta, adaptive thinking and `output_config`), its error classes and the `to_dict` of its models, all of which a major release may change: raise it deliberately, with `tests/test_ask.py`, `tests/test_agent.py`, `tests/test_crew.py` and one run of `.kodex/scripts/agent_smoke.py` with credentials.
- **unicode-normalization `0.1`** (a direct dependency, already in the tree through the ruff parser): `src/guard/scan.rs` reads an answer as NFKC writes it, so fullwidth, superscript and other compatibility digits are read as the digits they are and cannot pass the guard as text. A release that changes the Unicode version it normalises by can change what the guard reads: raise it with `cargo test guard::` and `tests/test_ask.py`.
- **orjson is overridden out** (`override-dependencies` in `[tool.uv]`, with a marker that never holds): Konstruct reads and writes JSON in its core, and orjson 3.13.0 carries PYSEC-2026-4403 to 4406 with no fixed release. trino still lists it and reads JSON with the standard library without it; the entry stays in uv.lock, so `osv-scanner.toml` ignores the four advisories until 2027-05-01. Remove the override and the ignores once orjson has a fixed release or trino drops it.
- **maturin `>=1.16,<2`** in `[build-system]`: the build backend; a major can change how
  `[tool.maturin]` is read and what the wheel holds. Raise it with `uv build` and the wheels job.

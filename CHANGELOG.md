## v0.13.67 (2026-12-11)

### Fix

- **deps**: Take the updates the open Dependabot pull requests carry

## v0.13.66 (2026-12-11)

### Feat

- **cli**: Sign a ledger of agent runs with konstruct attest

### Fix

- **deps**: Keep orjson out of every install
- **deps**: Read and write JSON in the core and drop orjson

## v0.13.65 (2026-12-11)

### Feat

- **cli**: Add konstruct pledge, a collateral check between two lenders

### Fix

- **cli**: Refuse handshake labels that could reorder or hide text

## v0.13.64 (2026-12-11)

### Feat

- **cli**: Add konstruct assure, an audit anyone can check without the data

### Fix

- **cli**: Name every journal setting and the covered lines in an assure opinion
- **cli**: Refuse a forged audit file in konstruct assure verify

## v0.13.63 (2026-12-11)

### Feat

- **cli**: Add konstruct diligence, a KPI pack a counterparty checks without the data

### Fix

- **cli**: Keep the simulate help from opening emphasis in the CLI reference
- **skill**: Say when konstruct crew ask exits 1 and 2
- **cli**: Keep the crew's watch, budget and files whole when a run fails or ends
- **cli**: Mark every number an agent wrote outside a claim in the crew's outputs
- **cli**: Pin each crew memory item to the relations and nodes it rests on
- **query**: Keep a stale mark another crew saved when the memory is saved
- **query**: Redact a secret named inside a longer name or sent as Basic credentials
- **alteryx**: Never keep a credential and bound the SQL a flow makes
- **cli**: Refuse or leave unproved every heal the twins cannot prove
- **cli**: Never call a heal proved when a statement is refused

### Perf

- **lineage**: Compose a formula read through another model as text, not again as a tree

## v0.13.62 (2026-12-10)

### Feat

- **cli**: Heal a project after a source changes shape and prove nothing moved
- **informatica**: Read Informatica PowerCenter exports as column lineage
- **alteryx**: Read Alteryx workflows, apps and macros as column lineage
- **build**: Read Spark DataFrame code, notebooks, pipelines and bundles
- **lineage**: Read Data Factory pipelines and SSIS packages in the Rust core
- **cli**: Add konstruct crew, a data team whose every number is computed and audited
- **query**: Add the crew's memory store and redaction to the core
- **cli**: Add konstruct ask, konstruct agent and the verify_answer tool
- **query**: Add the answer guard to the core

### Fix

- **alteryx**: Refuse a deeply nested expression before descending into it
- **build**: Skip a SQL file that is not valid UTF-8 with a warning

## v0.13.61 (2026-12-10)

### Feat

- **cli**: Add a private data handshake between two organisations

## v0.13.60 (2026-12-10)

### Feat

- **cli**: Add redefine and the redefine_plan MCP tool
- **query**: Redefine a term in every tool and prove it
- **query**: Add the core of term redefinition
- **cli**: Simulate a business decision through the project's own pipelines
- **cli**: Add konstruct twin, a synthetic twin of the data a project reads
- **cli**: Benchmark a metric's definition against public data projects

### Fix

- **query**: Say a rewritten column is rewritten, not that it depends on itself
- **lineage**: Read a relation named without a catalog from the database it is in

## v0.13.59 (2026-12-10)

### Feat

- **cli**: Prove a metric's number and audit the proof without the warehouse

### Fix

- **lineage**: Report a Spark map with an odd number of arguments as unparsed

## v0.13.58 (2026-12-10)

### Feat

- **cli**: Explain why a metric moved between two periods

## v0.13.57 (2026-12-10)

### Refactor

- **sql**: Print the dialect evidence with the core's printable

### Perf

- **build**: Move the reading of a commit's file listing into the Rust core
- **cli**: Move the terminal layout into the Rust core

## v0.13.56 (2026-12-10)

### Perf

- **warehouse**: Move the dbt seed file reader into the Rust core

## v0.13.55 (2026-12-10)

### Feat

- **warehouse**: Warn when the columns of categories name every column
- **cli**: Add brief, what one question needs from the semantic layer
- **warehouse**: Show the values of low-cardinality text columns in describe
- **query**: Relate tables over declared foreign keys when no entity holds them
- **query**: Find business terms by their acronym and their initials
- **build**: Read a business glossary as definitions

### Fix

- **query**: Say two entities that only share a table are not joined by a foreign key
- **plugins**: Reserve the attributes that relate and describe read
- **warehouse**: Catch more personal data in the name check of category values
- **query**: Document the narrower field of a term definition where it was
- **build**: Open a CSV quote after spaces that follow the delimiter
- **build**: Read a quote inside a CSV value as text

### Perf

- **warehouse**: Move query history usage counts and SQL into the Rust core

## v0.13.54 (2026-12-10)

### Fix

- **query**: Read the attributes the core reads in the plugin test and label nested columns alike
- **query**: Stop a free-text query when its neighbourhood has no more to reach
- **graph**: Label columns that name each other as parent without recursing forever
- **query**: Keep a lone surrogate as it is in a hint and rank suggestions on code points
- **query**: Find the tests on the columns of a node of any kind and set every field of an item
- **query**: Pass ruff and mypy in the tests of the native questions

### Refactor

- **query**: Delete the walk of steps and the alias of the search index

### Perf

- **query**: Answer the questions over a graph in the native core

## v0.13.53 (2026-12-09)

### Feat

- **query**: Add konstruct joins, the joins the data supports
- **query**: Add the core's search for joins in the data

### Fix

- **viewer**: Show only its name inside an entity of the world map
- **cli**: Match copied warehouses, bound seed and Postgres reads by time
- **cli**: Read base tables in a sandbox and say only what the data shows
- **graph**: Write more of a world's facts as orjson does
- **graph**: Match Python's word characters and keys in the world facts
- **deps**: Bump sqlglot from 30.33.0 to 30.35.0

### Refactor

- **graph**: Make a world's facts in the Rust core
- **graph**: Digest formulas and compare worlds in the Rust core

### Perf

- **build**: Read Terraform in the Rust core

## v0.13.52 (2026-12-09)

### Fix

- **deps**: Raise filelock to 4.4.1 and serde_json to 1.0.157 for published advisories
- **deps**: Bump hyper from 1.12.0 to 1.13.0
- **deps**: Bump github/codeql-action from 4.39.4 to 4.39.5

## v0.13.51 (2026-12-04)

### Feat

- **cli**: Show what a pull request changes on data Konstruct makes, with verify --synthesise
- **sql**: Synthesise the smallest data on which two versions of a model differ

### Fix

- **sql**: Divide an interval the SQL does not show as one with DuckDB's slash
- **sql**: Prove nothing from seed types, and keep interval and safe divisions in DuckDB
- **sql**: Prove nothing from guessed types, keep integer division and bound each model's queries
- **sql**: Add the synthesised examples as the last field of the review
- **sql**: Give join keys one type, and refuse SQL that renders None, when synthesising

## v0.13.50 (2026-12-04)

### Feat

- **dbt**: Render models for the dialect given, and read the adapter a repository names
- **dbt**: List each macro path above the build, and where it leads, in konstruct trust

### Fix

- **dbt**: Find snapshot blocks by the rules of dbt's block extractor
- **dbt**: Read a config() inside another's brackets as part of it
- **dbt**: Read a config() given a dict, and config.set(), as dbt does
- **dbt**: Read whether a set statement opens a block from its tokens
- **dbt**: Read a model's Jinja in one pass as Jinja's lexer does, and warn where it fails
- **dbt**: Read a model's Jinja once, so a config() inside a string is no call of its own
- **dbt**: Read a config() call up to the bracket that closes it
- **cli**: Report a dbt test turned off as removed in a diff
- **dbt**: Give a test's config precedence over the configs beside it as dbt does
- **dbt**: Read every config dbt allows beside a test's arguments as config
- **dbt**: Read the configs under a test's arguments as its config
- **dbt**: Keep the ids of tests read from files as they were
- **dbt**: Leave out a test its enabled config turns off, as dbt does
- **dbt**: Choose the adapter from the main requirements over the development ones and profiles
- **dbt**: Read a TOML file Python cannot convert as naming nothing, and fail clearly on one's own
- **build**: Watch every file the adapter was read from, and check out the workflows above
- **dbt**: Read the base and each commit for the adapters the head's build took
- **report**: Escape the names of the files the dialect was read from
- **dbt**: Read only the requirements a repository installs, and choose its adapter by dialect
- **dbt**: Read the adapter only from the repository's own files, never through a link
- **dbt**: Leave out any path of a dbt project with a NUL byte as outside the project
- **dbt**: Leave out a macro path with a NUL byte as outside the project
- **cli**: Read the macro paths elsewhere in the repository when a review tells disabled models
- **dbt**: Say why calls of an override of ref or source resolve as dbt's own
- **dbt**: Follow the calls one override of ref or source makes of the other as its own
- **cli**: Name the macro paths above the build among what konstruct status says trust covers
- **config**: Keep the fields of Trust in their first order, with macro paths last
- **build**: Record the first links an untrusted build leaves out, in order, past the limit
- **dbt**: Read no file linked out of an untrusted project in diff and review
- **dbt**: Follow an override's calls of itself only a few deep, with few plain arguments
- **dbt**: Read macro paths above the build in diff and review once trusted, and trust them
- **build**: Keep a link an untrusted build leaves out from marking the graph out of date
- **dbt**: Count each name a model calls once, and follow an override's calls with other arguments
- **dbt**: Read macro paths above the folder built only in a trusted project
- **dbt**: Read a macro file of many unended tags in linear time, and count each call once
- **dbt**: Read macro paths that lead elsewhere in the project's repository
- **dbt**: Read a macro file block by block and follow overrides of ref and source

## v0.13.49 (2026-12-04)

### Fix

- **cli**: Read the graph a repository's build wrote from a directory with nothing to build
- **cli**: Refuse to write konstruct.lock where a removed clone of a repository was
- **lineage**: Leave unknown every column built from a NULL a template wrote for a missing column

## v0.13.48 (2026-12-04)

### Fix

- **cli**: Read a join's ON whole after its label, and an OR outside brackets as one condition
- **cli**: Read a join's ON as the conditions its own ANDs join in the review
- **lineage**: Read each side of a diff and a review from its own commit
- **sql**: Count only the clauses that drop rows a left join's side is NULL on
- **sql**: Shape every value by a left join whose side a clause that drops rows reads
- **sql**: Shape a side found through a left join's ON by that join's conditions
- **sql**: Read a column a USING after a comma merges as the relations after the comma
- **sql**: Compare a USING after a comma with the relation after the comma

## v0.13.47 (2026-12-04)

### Feat

- **dbt**: Read the SQL dialect from the dbt profile

### Fix

- **cli**: Say once what a change does to numbers alike in the review comment
- **sql**: Shape a MAX by a left join read through another's ON, and count top-n lists
- **sql**: Shape a value by the subqueries its filters read and the rows it counts
- **sql**: Record a RIGHT JOIN's conditions as the LEFT JOIN of its sides reversed
- **plugins**: Reserve the dialect attribute a model is read in
- **cli**: Read whether dbt disables a changed model for its profile's adapter, as reviewed
- **cli**: Read no package of a review through a link out of the repository
- **cli**: Read no package from a packages folder that leads outside the repository
- **cli**: Name no model the change disables as not read at the base
- **dbt**: Read a comment opener in a Jinja string as text, as Jinja does
- **dbt**: Write a snapshot read from its file in the schema the models are read into
- **cli**: Name the models of a package the change removes whole as not read
- **dbt**: Take packages to be in dbt_packages where packages-install-path is a template
- **cli**: Name each snapshot of a file not read once, in its file
- **cli**: Read a commit's profile in DBT_PROFILES_DIR to tell whether dbt disables a model
- **cli**: Name no model of the project the change moves or deletes as not read
- **cli**: Name a snapshot not read by its snapshot, as the other entries do
- **dbt**: Read raw blocks and comments in one pass, as Jinja does
- **cli**: Name a package's model not read wherever it is installed, and when deleted
- **cli**: Count each installed package once in the first line of a review
- **cli**: Compare each snapshot of a file that holds several on its own
- **dbt**: Render where a snapshot is written with the schema the models are read into
- **cli**: Read the target and vars of a disabled model from the root's konstruct.toml
- **dbt**: Take a model enabled by the target's schema as unknown without a profile's
- **cli**: Leave out a changed file whose name is not UTF-8
- **cli**: Name each installed package once among the files not read
- **cli**: Count no changed model dbt disables as not read
- **cli**: Read the changed files of a diff and a review by their names as written
- **dbt**: Put a snapshot read from its file where dbt writes it
- **dbt**: Leave out a snapshot read from its file wherever dbt disables it
- **dbt**: Find no snapshot in a Jinja comment or a raw block of a snapshot file
- **dbt**: Take a versioned model's latest version at a commit from the commit's YAML
- **dbt**: Keep a dependency that another call of a model still names at a commit
- **dbt**: Resolve a ref at a commit only in the package it names, and its version as dbt does
- **cli**: Name a changed model or snapshot file nothing was read from as not read
- **dbt**: Read the snapshots of a project without a manifest from their blocks
- **dbt**: Follow the commit's nodes in the dependencies of a model it left alone
- **dbt**: Keep the macros a model moved to another folder calls at a commit
- **dbt**: Resolve a ref to a versioned model to the version it names at a commit
- **dbt**: Read the project's own source before a package's of the same name at a commit
- **build**: Analyse again the models an earlier build cached under the build's dialect
- **dbt**: Dispatch dbt's cross-database macros to a project's or a package's own
- **dbt**: Read datediff as both dates for an adapter Konstruct writes no forms for
- **dbt**: Write datediff for SQL Server, Fabric and Synapse as dbt-adapters does
- **dbt**: Read a datediff part the adapter refuses or Konstruct cannot know as both dates
- **dbt**: Give dbt's cross-database macros by their plain names, as dbt does
- **dbt**: Name the types of Trino, Athena, Teradata and dbt-adapters as their adapters do
- **dbt**: Key a commit's world without the user's dbt settings where they are not read
- **dbt**: Write dbt.datediff as each adapter does, so both dates keep their lineage
- **dbt**: Name a kept base graph for the target environment
- **dbt**: Read the first profiles.yml that has the profile, as dbt does
- **dbt**: Compare commits for the profile's adapter and without the user's dbt settings
- **dbt**: Write the cross-database macros of Trino, Athena and Teradata as they parse
- **cli**: Read a fetched pull request without the user's dbt settings
- **dbt**: Write api.Column's types as dbt does and read only a plain adapter type
- **dbt**: Write dbt's cross-database macros as the profile's adapter does
- **dbt**: Render models for the profile's adapter and compare each in its project's dialect
- **dbt**: Read the dialect from the profile only, after the warehouse and per project

### Perf

- **cli**: Read only what tells whether dbt disables a changed model at a commit
- **dbt**: Resolve a model's refs and sources at a commit through an index

## v0.13.46 (2026-12-04)

### Feat

- **mcp**: Let the gate tool and the hook count only what a change brings
- **build**: Lead a first build with what its lineage holds

### Fix

- **query**: Leave copies, placeholders and labels out of conflicting definitions
- **skill**: Name only options each command takes, and run the gate once per edit
- **sql**: Shape a value that reads no column by the rows its query reads
- **build**: Clip the names and placeholder a lineage warning holds
- **lineage**: Count a model that asks the warehouse for its columns as a gap
- **lineage**: Name only the projects of the gap whose packages are missing
- **lineage**: Name the macro Konstruct does not know in its warning
- **build**: Offer verify for a conflict only where verify can rerun both sides
- **lineage**: Count a macro in a CTE that leaves columns unresolved as a gap
- **dbt**: Decide whether dbt enables a model by its enabled argument alone
- **lineage**: Count a model that renders an unknown macro as a gap
- **build**: Open graph.html next only when this build wrote it
- **cli**: Name the graph in the findings unless it is the current directory's
- **lineage**: Tell a gap by its models, and say why in explain
- **build**: Never start the read or reach finding at a column only its readers name
- **query**: Name the count of joining relations apart from the set of them
- **build**: Mark a column documented only when the model's columns are certainly all listed
- **query**: Keep an impact's summary as it was and say the joins in the text
- **build**: Count a column a model's SQL builds as one the read finding can name
- **query**: Say the relations that join or filter on a column read it there
- **build**: Leave a column only inferred from its readers out of the gap
- **build**: Keep the names in REPORT.md's findings from becoming Markdown
- **build**: Quote the column a finding's command names for the shell
- **build**: Name the graph in the findings' commands wherever it was written
- **build**: Never name a phantom column as the column read most
- **build**: Name as a gap only a column whose lineage could not be followed
- **query**: Count what a column's change reaches alike on every surface

### Perf

- **build**: Find the macros a model's warning names in one pass over its file
- **query**: Resolve the default schema once for every table verify can rerun
- **build**: Look for conflicts only where konstruct build prints them

## v0.13.45 (2026-12-04)

### Fix

- Name five of the unread models a number is computed past, then count the rest
- Know a window named in a WINDOW clause as one that decides a number's rows
- Collapse the numbers past a model unread after every number that changes
- Say the window functions once for a condition that stands before two windows
- Know a relation past a model unread by its name in full, not its last part
- List the numbers past a model unread by model, after the declared numbers
- Find the window that decides a number's rows by the place its own condition lists
- Take a grouping by a key collated before it as one row per key under the collation
- Compare where a filter stands only against a window or limit that decides the number
- Compare no formula composed only part way past a model unread at one side
- Read a join on a key a model upstream collates as one that can repeat rows
- Compare where a filter stands against a window or a limit that decides the number
- Name each number set aside for a model unread at one side, and say its new formula

## v0.13.44 (2026-12-04)

### Fix

- **dbt**: Give a model a commit changed the dependencies of the commit's files
- Reach every model a count of rows comes from on its way to source
- Read a join under a collation or a cast to a number as one that can repeat rows
- **sql**: Record a set-returning function a query selects as rows it makes
- Take a column as unique only from its own test or a column it passes on
- Read a filter inside a left-joined grouping as changing only what reads it

### Perf

- **sql**: Find the set-returning functions a statement selects once

## v0.13.43 (2026-12-04)

### Fix

- **skill**: Name the clauses in the reconcile skill as explain prints them
- **report**: Keep a listed warning whole and let no repository text start a block
- **report**: Name a kind of warning only by an input Konstruct knows
- **dbt**: Give a model read from its files the sources it reads as dependencies
- **report**: Name each kind of warning by what it is about, and quote no SQL
- **sql**: Say the column and what stopped the tokenizer where SQL fails to parse
- **cli**: Word only the reading labels Konstruct writes
- **lineage**: Warn of a star that reaches the output inside a struct or subquery
- **sql**: Read a quoted name with no characters as the empty string
- **cli**: Word readings and clauses in the text commands print
- **sql**: Say where SQL fails to parse without the parser's notation
- **report**: Count warnings by kind, as the build summary says
- **build**: Say what is true of a build of a repository on GitHub
- **lineage**: Warn of SELECT * only where its columns reach the output

## v0.13.42 (2026-12-03)

### Feat

- **cli**: Add --no-dbt and --no-warehouse to review
- **dbt**: Take dbt vars from --vars and [dbt] vars

### Fix

- **dbt**: Read a manifest that links to itself as missing instead of failing the build
- **config**: List the environment variables an env_var call reads when a space comes before it
- **dbt**: Keep the record of dbt vars private under a umask that lets the group write
- **dbt**: Drop the doubled prefix from the warning about recorded vars
- **dbt**: Bound the text of vars as they are read, before aliases are written out
- **dbt**: Record only the vars given in graph.json and read each commit's own
- **dbt**: Leave a var given as a template out of what the sandbox knows
- **dbt**: List the environment variables dbt vars read in konstruct trust
- **dbt**: Record the vars dbt was run with by the manifest, in the user's cache
- **dbt**: Give every repository a build lists the same vars at the head and the base
- **dbt**: Bound the vars a committed graph.json records
- **dbt**: Render enabled settings with list and mapping vars as dbt does
- **dbt**: Refuse vars that graph.json cannot hold
- **dbt**: Run dbt again when its manifest was made with other vars
- **dbt**: Make [dbt] vars part of what a project is trusted for

## v0.13.41 (2026-12-03)

### Fix

- **dbt**: Keep a model whose enabled config Konstruct cannot evaluate, and say so
- **dbt**: End the macro that called caller() at a return in a call block
- **cli**: Keep the API's base of a pull request from reaching git as an option
- **cli**: Refuse a pull request whose base git cannot tell
- **dbt**: Read a model's enabled config as Jinja, beside arguments Python cannot parse
- **dbt**: Make a macro's call the value its return gives
- **cli**: Review a pull request that changes only a macro or dbt_project.yml
- **cli**: Compare a pull request merged through another branch with its base
- **dbt**: Support Jinja's boolean test in the dbt renderer
- **dbt**: Read generic tests and materializations in macro files as macros
- **dbt**: Leave out the models dbt disables when a project has no manifest

## v0.13.40 (2026-12-03)

### Feat

- **dbt**: Fetch the dbt packages of a project built without them

### Fix

- **dbt**: Name a packages file that is not YAML on one line
- **dbt**: Fetch only a package's macros, whatever its folders of macros are named
- **dbt**: Fetch no package whose URL could carry a credential, and show none git quotes
- **dbt**: Fetch a build's dbt packages within one bound, and name what cannot be read
- **dbt**: Leave out a package named like a macro of the project or a name dbt gives
- **dbt**: Read one dbt package named twice as one, not as two of one name
- **cli**: Render a pull request's changed models with the packages its build fetched
- **dbt**: Fetch dbt packages from known hosts within bounds, and keep one of each name
- **dbt**: Reach a package's macros by its name alone, as dbt does
- **cli**: Fetch with an empty home so git sends no credential from the user's netrc
- **dbt**: Dispatch a package's macros as dbt does and read its generic tests

## v0.13.39 (2026-12-03)

### Feat

- **cli**: Build a public repository on GitHub by its URL

### Fix

- **dbt**: Name a commit whose dbt project names resource paths outside it
- **cli**: Bound fetching and building a repository on GitHub in time together
- **cli**: Write control characters in the repository's text to the terminal as spaces
- **cli**: Fetch a repository on GitHub with none of the user's git configuration
- **dbt**: Read a dbt project's resource paths only inside the project

## v0.13.38 (2026-12-03)

### Fix

- **query**: Give a term no brief SQL when only its column says to add it up

## v0.13.37 (2026-12-03)

### Fix

- Read a left join to a grouped query in another model as keeping the rows

## v0.13.36 (2026-12-03)

### Fix

- Read a left join to a model grouped by its key under the names the model gives it
- Read a model renamed word for word by its new name at the base too

## v0.13.35 (2026-12-03)

### Fix

- **deps**: Bump pyyaml from 6.0.3 to 6.0.4
- **tests**: Read merge keys in the YAML oracle as YAML 1.1 does
- **deps**: Bump sqlglot from 30.30.0 to 30.33.0
- **lineage**: Say when a modulo gives no value for a zero divisor

## v0.13.34 (2026-12-03)

### Fix

- **query**: Take no key from a project that replaces how dbt builds models
- **dbt**: Take only dbt's own tests that count every failure as proof
- **sql**: Name the relation a semi or anti join joins when its ON names none
- **dbt**: Attach a source's relationships test to the column it tests
- **query**: Let only tests that fail on any row vouch for a join
- **query**: Take no key from a model with an enforced contract
- **query**: Take no key from a table of a project with run hooks
- **dbt**: Render uncompiled models with the macros of macro-paths
- **query**: Take no key from a model read from its uncompiled SQL
- **sql**: Count a column a star leaves out as read
- **sql**: Print the relations inner joins bring together as a set
- **query**: Take no key from a model that samples, filters or rebuilds rows
- **sql**: Count a removed column a CTE still selects as read
- **sql**: Name the relation a join joins when its ON names none
- **query**: Take a key a view copies row for row as a key of its source
- **sql**: Record the rows a PIVOT or UNPIVOT makes

## v0.13.33 (2026-12-03)

### Feat

- **mcp**: Serve the business definitions brief as a resource
- **build**: Write a brief of the project's business terms and give it to each agent

### Fix

- **skill**: Tell a home link that loops back on itself by the error stat gives
- **definitions**: Hint at the term to define when a project term takes a dbt metric's place
- **skill**: Refuse a home link that loops back on itself before writing
- **skill**: Make a project directory an install names that is not there yet
- **skill**: Refuse a hard link and open each directory from the project's root
- **skill**: Follow the user's own links in a home install
- **definitions**: Say why a dbt metric a term took the place of is no metric
- **build**: Name a term with no visible name in the brief
- **build**: Never write a term's name into a command in the brief
- **definitions**: Compile a dbt metric with its rendered filters and composed formula

## v0.13.32 (2026-12-03)

### Fix

- **deps**: Bump duckdb from 2.0.0 to 2.0.1
- **deps**: Bump the rust-dependencies group across 1 directory with 4 updates
- **deps**: Bump github/codeql-action/init from 4.39.3 to 4.39.4
- **deps**: Bump ossf/scorecard-action from 2.5.0 to 2.6.0
- **deps**: Bump github/codeql-action/analyze from 4.39.3 to 4.39.4
- **deps**: Bump astral-sh/setup-uv from 10.3.3 to 10.4.0
- **deps**: Bump github/codeql-action/upload-sarif from 4.39.3 to 4.39.4

## v0.13.31 (2026-12-03)

### Feat

- **definitions**: Warn of a measure that reads a column its model lacks
- **definitions**: Lead the findings with a metric a model computes another way
- **definitions**: Read dbt's semantic layer as business terms

### Fix

- **definitions**: Write the metric's condition in place of a count's own in the fix
- **definitions**: Hold a count under a condition of its own to each part on a column it reads
- **definitions**: Say why a leading metric pair is paired and what its formula does
- **definitions**: Divide a ratio metric by NULLIF of its denominator, as MetricFlow does
- **definitions**: Name a measure by its CTE where it is the CTE's one aggregate
- **definitions**: Tell no metric pair apart by the NULLs of a factor its sum skips
- **definitions**: Hold a count under a condition on the metric's column to the metric's condition
- **definitions**: Say of a leading metric pair only what the SQL shows
- **definitions**: Tell a count under a condition of its own however far it composes
- **definitions**: Hold a query that counts under a condition of its own to none of the metric's
- **definitions**: Name a measure by its CTE only where the CTE has one column
- **definitions**: Read a roll-up through COALESCE only to zero
- **definitions**: Tell no metric pair apart by a filter that changes no value
- **definitions**: Hold a query to the condition a metric's count is written under
- **definitions**: Give no formula to a ratio of an input offset in time
- **definitions**: Name a measure for a term by its own alias, its CTE and a longer name
- **definitions**: Take a query to compute an approved term only if it reads all its columns
- **definitions**: Say a measure lacks a column only of a model whose columns are all known
- **definitions**: Warn of rows counted against a distinct count, and join once
- **dbt**: Leave out at a commit the semantic layer dbt_project.yml disables
- **definitions**: Give no formula to a ratio of row counts of two semantic models
- **definitions**: Tell a metric's other formula at another grain from a roll-up
- **definitions**: Hold a query to the approved term it computes, not its siblings

### Perf

- **build**: Work out the columns a semantic layer reads only for a project that has one
- **sql**: Look at each scope that reads a measure once when placing a filter

## v0.13.30 (2026-12-03)

### Feat

- **cli**: Review a public pull request on GitHub by its URL
- List a conflicting pair that shares only a name rather than fail the gate on it, when asked
- Cut the pull request comment where its structure is known, and gate only on what is new
- **dbt**: Read models for the target konstruct.toml, DBT_TARGET or the profile names
- Lead the review with the numbers the project declares
- Lead the pull request review with what the change does to business numbers

### Fix

- Tell a model's column read through a numbered reading of its source as the model's
- Name several models unread at both sides in the plural in the diff's warning
- Escape emphasis in the review's prose, and show a name a reading's label escapes
- Take each number of a model whose grouping column is renamed as renamed
- Read a left join to a CTE that moves into a model of its own as the same join
- **dbt**: Call a macro by its package's name from inside another macro
- Count two sums of one name as a conflict, and each conflicting pair once
- Count a conflict the base has only when it is between the same two columns
- Read a model renamed word for word as the same table in each number's rows
- Leave a left join to one row per key out of each number's rows, added or taken away
- Fail a check of breaking changes only on a model the change made unreadable
- Read a left join to one row per key as no change of a model's row logic
- Rewrite a flag around a compared label in the identity test, and name alike changes once
- Name in the review's first line only what it can show exactly, and never clear changed rows
- **dbt**: Read the project's own profiles.yml only as a regular file of the project
- Say a long formula by the part of it that changed, and a cast in brackets as a cast
- Name the likeliest numbers in the review's first line, and keep the comment short
- Read a left join on keys cast to text, to a model whose QUALIFY keeps one row per key
- Watch the seed data's disk while a statement runs, and give its reads one deadline
- Leave out a proposed number no column holds, and escape a backslash in the comment
- **sql**: Raise the reading limit to 16,384 and read a SQL file that fails as unread
- Leave a left join to one row per key, and the joined side's filters, out of a number's rows
- Count a cast to a decimal, and to text that is compared, as a change of formula
- Name numbers not compared after those that may change in the review's first line
- Size seeds before copying them, time their reads, and key the world cache by the Rust core
- **sql**: Fail the column lineage of a statement that reads a relation more than 1,024 times
- Keep proposals, division casts, self-join sides and dropped numbers out of the all clear
- **sql**: Read a truncation written with its date part last as BigQuery writes it
- Compare the numbers of a changed model unread at both sides
- Compare a number computed from a model unread at both sides
- Count an entity by its key spelt another way as the same count
- Read a formula that is only a cast to a double as the value it casts
- Leave out of the review a condition moved elsewhere and a number computed from an unread model
- **dbt**: Give a project without a manifest a plain database name, and take seeds only as CSV
- Say when a proposed number drops out, and leave out file names that are not UTF-8
- Harden the review's comment: seeds from git, prose on one line, and a comment that fits
- Lead the review with the number and what changed, and keep its detail short
- Track the largest and smallest of a measure as business numbers
- **dbt**: Render a source's schema, database or identifier written as Jinja
- Leave out of the review the changes that leave a number's rows and formula alone
- Name a changed model whose columns cannot be traced, and fail closed when the head is unread
- **sql**: Read a name an alias shadows as the column the alias is computed from
- Hold each condition of a world once, and tell a change past where a formula stops
- Stop the data effect on the seeds at its limits, and compare its numbers by value
- Keep a number whose columns the review cannot trace
- Keep the worlds each version of Konstruct builds apart in the cache
- Leave out of the review a number nothing of the change reaches
- Compare a number's conditions by clause, not by where they stand against a window
- Name a proposal outside an entity's relation with its relation, and read flags by name
- Leave comments, and a proposal's description, out of what a number means
- Compare a model whose star cannot be expanded, and take no label for a rate
- Treat a formula that computes the same thing as unchanged in the review
- Track rollups, rates and flags as business numbers in the review
- Say first when a changed model cannot be read, and never count its columns removed
- **dbt**: Render target.name as prod in the sandbox
- **dbt**: Take a seed's CSV header as all its columns without a catalog
- **dbt**: Read a dbt project's models from its files when it has no manifest
- **lineage**: Bound formulas that double at each CTE, and name relations of four parts
- Make the pull request review safe and right on the data, in its readers' words

### Perf

- Parse a column's SQL once for every test of what it computes

## v0.13.29 (2026-11-26)

### Fix

- **build**: Keep file text out of the problems a build reports

## v0.13.28 (2026-11-26)

### Feat

- **sql**: Read the files a query reads by path as a relation of their own

### Fix

- **query**: Say which file builds a pin the gate cannot judge under another form
- **sql**: Name the columns of two table functions apart
- **sql**: Name a table function's column without a relation
- **sql**: Quote each part of a name that needs quotes in formulas

### Perf

- **sql**: Quote a plain word without parsing it

## v0.13.27 (2026-11-26)

### Feat

- **query**: Tell each conflicting pair's kind, and list the likely conflicts first
- **build**: End the build with the findings worth acting on
- **cli**: Run each conflicting pair on the data with verify --conflicts
- **examples**: Give jaffle_shop a second order amount that leaves out returns

### Fix

- **warehouse**: Run only a query that reads on a DuckDB warehouse verify attaches

## v0.13.26 (2026-11-26)

### Fix

- **query**: Read unqualified names in the schema of the dbt project that holds them
- **query**: Stop reporting columns check-sql cannot see as unknown
- **query**: Check measures, units and joins in check-sql only as far as the SQL shows

## v0.13.25 (2026-11-20)

### Feat

- **plugins**: Add the platform-definition-differs gate rule
- **cli**: Add konstruct conform and the conform MCP tool
- **query**: Check platform semantic layers against what the code computes
- **query**: Add the native check of platform semantic layers against the code
- **mcp**: Offer the views to hosts with the MCP Apps extension
- **viewer**: Draw the impact, explain, gate and conform results as MCP App views
- **dbt**: Read the manifest and catalog in the Rust core
- **dbt**: Render dbt Jinja in the Rust core

### Fix

- **viewer**: Say when a copy button selected the text instead
- **dbt**: Leave macro links to the build's trust, and confine the reads that have none
- **dbt**: Read relation names as sqlglot does, and test it against sqlglot
- **dbt**: Keep every Jinja2 feature and bound what a render may do

## v0.13.24 (2026-11-20)

### Feat

- **cli**: Export ODCS 3.2 data contracts and test a contract's claims against the graph
- **graph**: Record how many nulls konstruct verify found in a key column

### Fix

- **graph**: Read a not_null and a relationships test's where and severity like a unique test's

## v0.13.23 (2026-11-12)

### Fix

- **sql**: Report failed lineage for a relation whose name holds a semicolon

### Perf

- **query**: Answer an unchanged hook without loading the MCP SDK or sqlglot
- **query**: Import sqlglot in verify only where a query is read
- **build**: Read every YAML file through the core and drop the PyYAML reader
- **build**: Read YAML in the Rust core as PyYAML's safe loader reads it

## v0.13.22 (2026-11-12)

### Feat

- **cli**: Show how the business's meaning changed with konstruct timeline
- **mcp**: Compile a metric query over MCP with the compile_metric tool
- **cli**: Compile a metric query from the command line with konstruct compile-metric
- **query**: Compile a metric by entities and properties to SQL that joins onto unique keys only
- **lineage**: Record which of a relation's conditions hold on each column's rows

### Fix

- **definitions**: Say the limit was reached only when commits were left unread
- **sql**: Word each reading of a relation a query reads more than once
- **lineage**: Give var() the values that vars in dbt_project.yml sets
- **dbt**: Read the generic tests dbt's YAML declares with one parser
- **lineage**: Keep the columns a model's SQL gives when the dbt catalog does not list it
- **query**: Count a filter in check-sql only where it holds on every row the measure reads
- **query**: Join relate's path onto another relation of an entity only on a key shown unique
- **lineage**: Take no entity key from a unique test that holds only on the rows its where selects
- **definitions**: Take no key from a unique test or primary key that does not hold on every row

### Perf

- **html**: Keep the page's formulas when conflicts shows what it found
- **query**: Ask only the columns of a matching name for their edges in check-sql
- **query**: Check a graph's inputs without loading the build
- **dbt**: Match dbt selectors against an index of the dbt nodes
- **build**: Analyse dbt models in workers a level of the DAG at a time

## v0.13.21 (2026-11-12)

### Fix

- **lineage**: Place each reading through a CTE on its own side of a join

## v0.13.20 (2026-11-12)

### Perf

- **graph**: Move the graph model and graph.json writing into the native core

## v0.13.19 (2026-11-12)

### Perf

- **build**: Find files in one native walk and record what a build read in Rust

## v0.13.18 (2026-11-12)

### Fix

- **build**: Report YAML that PyYAML cannot read in every reader instead of raising

### Perf

- **dagster**: Read Dagster definitions in the Rust core
- **airflow**: Read Airflow DAG files in the Rust core

## v0.13.17 (2026-11-12)

### Fix

- **sql**: Name each reading of a relation a query reads more than once

## v0.13.16 (2026-11-11)

### Fix

- **build**: Count an input changed while the build ran as changed

## v0.13.15 (2026-11-11)

### Fix

- **lineage**: Keep a product's presence the same however its operands are grouped

## v0.13.14 (2026-11-11)

### Feat

- **viewer**: Draw the business as a world map of entities, metrics and their trust
- **lineage**: Follow sensitive data through the lineage, with a gate rule and an erasure map
- **warehouse**: Read the tags and masking policies on each column

## v0.13.13 (2026-11-11)

### Feat

- **cli**: Export the ontology as OWL, a Snowflake semantic view and Databricks metric views
- **definitions**: Name the entity each derived Ossie dataset holds

### Fix

- **definitions**: Leave out an Ossie metric whose composed formula would miscount
- **sql**: Record UNNEST, LATERAL and TABLE sources, and name every condition's tables by relation

## v0.13.12 (2026-11-11)

### Feat

- **cli**: Pin upstream meaning with konstruct lock and lock --check
- **cli**: Check data laws with verify --laws, the laws MCP tool and the gate

### Fix

- **cli**: Say in the hook's pass when no data law was checked

## v0.13.11 (2026-11-11)

### Fix

- **sql**: Report a failed lineage, not a crash, when one of sqlglot's checks rejects the SQL
- **sql**: Look a subquery's alias up in the subquery before the query around it
- **sql**: Trace a lateral subquery's columns through the select that makes them
- **sql**: Warn when a subquery's column is taken to be its own relation's
- **sql**: Match names in any case, as Snowflake's upper-case names need
- **sql**: Record the columns DISTINCT, LIMIT and set operations pick rows by as references
- **sql**: Follow a column through a SELECT * over unknown columns
- **sql**: Keep the lineage of a model that filters on a subquery over unknown columns
- **sql**: Leave functions sqlglot does not know out of the keys of GROUP BY ALL

## v0.13.10 (2026-11-11)

### Fix

- **query**: List the copies of each conflict's own idea in carried_into

### Perf

- **query**: Compare only the pairs of the columns a change alters in the gate
- **query**: Work out each column of a conflict once, not once for every pair

## v0.13.9 (2026-11-11)

### Feat

- **query**: Work through the ontology with entity, metric and relate, each fact with its trust
- **plugins**: Record the metrics dbt's semantic layer, Looker and Power BI define

### Fix

- **query**: Say when a check-sql finding rests on a key an ontology pack presumes
- **query**: Trust only unique columns when check-sql looks for a fan-out
- **definitions**: Count only confirmed edges as verified in the ontology

### Refactor

- **query**: Keep one set of unique columns for the ontology and its derivation

## v0.13.8 (2026-11-11)

### Feat

- **lineage**: Write release notes of formula changes, and their effect with verify --effect
- **lineage**: Word a column's formula in plain English with explain --english

### Fix

- **cli**: Serve every graph Graph.read reads, from one copy, and make edges reentrantly

### Refactor

- **cli**: Read graph.json for konstruct serve with the core's one reader

### Perf

- **sql**: Check each column type once rather than once per statement
- **graph**: Read graph.json in the core and make each edge only when read
- **graph**: Scan JSON for its tokens in assembly for each architecture

## v0.13.7 (2026-11-11)

### Feat

- **mcp**: Issue an answer receipt from the MCP server
- **cli**: Record what an answer rests on, and check later whether it still holds

### Fix

- **mcp**: Let one gate at a time update its copy of the graph, without graph.html
- **mcp**: Keep the project's graph when the gate updates from files alone
- **query**: Count a measure's formula in the version of its term, whatever its status

### Refactor

- **build**: Share the making of real output folders
- **query**: Share the lockfile's pinning, and say when a pin was made

## v0.13.6 (2026-11-11)

### Feat

- **cli**: Check SQL from the command line, the MCP server and the Python API
- **query**: Check ad-hoc SQL against the project's definitions, keys and relationships
- **warehouse**: Read query texts from Snowflake, Databricks and BigQuery history

### Fix

- **sql**: Compare filters however they are written, in one form analyses share

### Refactor

- **definitions**: Expose the keys an ontology rests on and the helpers analyses share

## v0.13.5 (2026-11-11)

### Feat

- **warehouse**: Read the schemas dlt keeps in _dlt_version for the resource behind each table
- **lineage**: Read Sling replications, Lakeflow Connect bundles and DMS table mappings
- **lineage**: Follow Debezium, Kafka Connect sinks and Estuary from source tables to landed ones
- **lineage**: Read Airbyte connections and Fivetran and Airbyte Terraform for source lineage
- **build**: Read dlt pipelines, meltano.yml and Singer catalogs for lineage from source systems
- **warehouse**: Recognise the tables two dozen loaders land, from one table of marks

### Fix

- **lineage**: Limit how deeply a loader configuration may nest, the same on every Python
- **sql**: Report a relation named by a parameter or a stage instead of raising
- **airflow**: Report Python too complex for its parser as unreadable, not a failed build

## v0.13.4 (2026-11-11)

### Feat

- **cli**: Serve the viewer and a versioned JSON API over the graph with konstruct serve
- **build**: Write explain.json, the viewer's data, beside graph.html

### Fix

- **cli**: Resolve each diff base and head to a commit before git is given it anywhere else

## v0.13.3 (2026-11-10)

### Fix

- **mcp**: Declare all four tool annotations on every tool

## v0.13.2 (2026-11-10)

### Refactor

- **tests**: Move the fuzz harnesses to tests/fuzz_targets/
- **skill**: Move the Claude Code plugin to claude-code-plugin/

## v0.13.1 (2026-11-10)

### Feat

- **cli**: Search by meaning from the command line, the MCP server and Project
- **query**: Search by meaning, making the index on first use
- **query**: Embed nodes by words, lineage, formula and structure, and save the index
- **query**: Add a deterministic HNSW index over quantised vectors
- **query**: Read identifiers, synonyms and formulas as hashed features
- **viewer**: Add the map page to the navigation
- **viewer**: Draw a map of the whole project with WebGPU
- **viewer**: Order the lineage graph's layers with fewer crossings
- **viewer**: Render descriptions as Markdown, with the dbt project overview
- **viewer**: Load a served graph and reload it in place, under a strict CSP
- **viewer**: Translate the viewer into thirteen more languages
- **viewer**: Rebuild graph.html as a documentation site for the data stack
- **html**: Embed the SQL, the ontology and conflicts for the graph viewer

### Fix

- **build**: Build the compatibility corpus trusted, as CI does
- **viewer**: Fit narrow and zoomed windows, translate selector errors, and smaller fixes

### Refactor

- **query**: Read names in conflicts with the core's splitter and concept table

### Perf

- **query**: Add an int8 dot-product kernel in assembly for each architecture
- **html**: Find conflicts on demand instead of in every build
- **html**: Reuse the viewer's conflicts while the graph is unchanged

## v0.13.0 (2026-11-10)

### BREAKING CHANGE

- **config**: Until a project is trusted, warehouses named in its own konstruct.toml or profiles.yml, other than a DuckDB file inside the project, are skipped, dbt is not run, [usage] reads no query history, path settings that lead outside the project are refused, and input files that a symbolic link leads outside it are not read. Run `konstruct trust` once per project after reviewing it; from Python, call Project.trust() or pass trusted=True to load_config. For one command, pass --trust-config; in CI on trusted branches set KONSTRUCT_TRUST_CONFIG=1, never for pull requests from forks.

### Feat

- **query**: Add the analysis behind a lineage lockfile for consumers of upstream data
- **lineage**: Propose and confirm data laws from each model's SQL
- **dbt**: Keep a test's where, its columns and enforced keys in the graph
- **lineage**: Count columns whose formulas compute the same thing as one definition
- **lineage**: Compare and fingerprint formulas from Python
- **lineage**: Decide in the Rust core whether two formulas compute the same thing
- **cli**: Show the source rows behind a value with verify --why, an MCP tool and the API
- **lineage**: Show the source rows behind one value, with each row's share
- **lineage**: Let a verify engine copy only the rows a condition picks
- **cli**: Mutation test the dbt tests with verify --mutate, an MCP tool and the API
- **mcp**: Add --no-prompts to serve the tools and resources alone
- **mcp**: Offer the workflows as prompts and the report and ontology as resources
- **skill**: Add a Claude Code plugin and marketplace to the repository
- **cli**: Add konstruct hook to run the gate after an agent edits SQL
- **skill**: Install workflow skills and native instructions for six coding agents
- **mcp**: Update the graph from files alone in the gate tool
- **config**: Use a repository's own connections only once they are trusted
- **graph**: Give every machine-readable output a format version

### Fix

- **sql**: Record where each condition applies, and every clause that decides a query's rows
- **lineage**: Compose formulas through a relation another repository builds
- **build**: Link the table one repository's SQL reads to the dbt model another builds
- **build**: Keep the defining repository's formulas for a relation another reads
- **lineage**: Compose a column the same whatever was composed before it
- **dbt**: Shift a date literal only when the whole literal is a date
- **build**: Require Rust 1.95, the first that builds the core on powerpc64le
- **build**: Refuse to load the core on an s390x older than z13
- **build**: Keep a rewritten file's mode and retry a rename a reader blocks

### Refactor

- **lineage**: Let the Explainer compose a free expression and stop at given columns
- **lineage**: Make the git, history and composition helpers other modules use public
- **lineage**: Share how the columns in an expression resolve to its inputs
- **graph**: Share the macro that assembles a routine

### Perf

- **graph**: Look for the key escape with the substring routine
- **query**: Test labels for a search word in assembly
- **query**: Find the words of names and descriptions in assembly
- **query**: Copy a word into the search vocabulary only when it is new

## v0.12.8 (2026-11-10)

### Feat

- **plugins**: Load inputs, exports, checks, packs and MCP tools from installed plugins

### Refactor

- **plugins**: Run Konstruct's own inputs, exports, checks and packs through one registry

## v0.12.7 (2026-11-10)

### Feat

- **dbt**: Mutation test a project's dbt tests inside verify
- **dbt**: Make semantic mutants of a model's SQL

### Refactor

- **lineage**: Make verify's quote and rewrite public

## v0.12.6 (2026-11-10)

### Feat

- **cli**: Group the commands in help, add examples, and suggest close names
- **cli**: Accept --json on diff and gate, and -n on history
- **cli**: Colour, fit and show progress on a terminal, and plain text in pipes
- **cli**: Render every result as a header, aligned tables and lineage trees
- **build**: Log each stage of the build for progress displays
- **definitions**: Ship 274 ontology packs from permissively licensed connector schemas

### Perf

- **cli**: Measure start-up and the text of a large result in the benchmark
- **cli**: Import the error types only when one is raised
- **cli**: Import the package's public names when first used

## v0.12.5 (2026-11-10)

### Feat

- **mcp**: Mark repository text in tool results as data, not instructions

### Fix

- **lineage**: Keep the input's row order in the shuffled copy verify compares
- **lineage**: Keep a verified model to the copies of its inputs

## v0.12.4 (2026-11-10)

### Fix

- **graph**: Accept ids and names that hold lone surrogates in the Rust core

### Refactor

- **graph**: Number nodes, edges and words with a checked conversion
- **graph**: Build the native indexes one node and one edge at a time

### Perf

- **graph**: Add the consumers and through tasks of a walk in the Rust core
- **query**: Rank search results in the Rust core
- **graph**: Walk, find paths and resolve relation names in the Rust core
- **html**: Escape the viewer's embedded data with str.replace

## v0.12.3 (2026-11-10)

### Fix

- **dbt**: Turn off dbt's anonymous usage statistics when Konstruct runs dbt
- **lineage**: Run a model only when its SQL is a single query that reads

## v0.12.2 (2026-11-09)

### Fix

- **build**: Report Python and YAML files nested too deeply to read instead of stopping
- **sql**: Report SQL that makes the parser fail with an AttributeError as unparsed
- **mcp**: Refuse a diff base or head that git would read as an option

## v0.12.1 (2026-11-09)

### Feat

- **cli**: Show every input and the bound ontology packs in konstruct status

### Fix

- **config**: Refuse a repositories table instead of reading its keys as paths

### Perf

- **lineage**: Compose the viewer's formulas as text instead of as trees

## v0.12.0 (2026-11-09)

### BREAKING CHANGE

- Code that imports a module directly uses its new path, such as konstruct.core.graph for konstruct.graph or konstruct.analysis.explain for konstruct.explain.

### Feat

- **definitions**: Write an Ossie model back as authored, graded on Ossie's portability ladder

### Refactor

- Group the package's modules into subpackages by role

## v0.11.13 (2026-11-09)

### Feat

- **definitions**: Read SKOS and OWL vocabularies, with a concept hierarchy

### Fix

- **sql**: Report SQL that crashes the parser as unparsed instead of stopping the build
- **cli**: Report an export with nothing to export as an error, not a traceback

### Perf

- **build**: Analyse dbt models in worker processes, a DAG level at a time

## v0.11.12 (2026-11-09)

### Feat

- **definitions**: Bind shared ontology packs for common source schemas
- **cli**: Answer when a column's formula changed and who approved it
- **graph**: Say which business entities a change touches

### Fix

- **lineage**: Keep the brackets that operator-style functions need in formulas

### Perf

- **sql**: Print canonical column formulas without copying their trees

## v0.11.11 (2026-11-09)

### Feat

- **warehouse**: Show the tables Fivetran and Airbyte land, and Fivetran's source lineage
- **build**: Read Power BI semantic models as exposures of the columns they use

## v0.11.10 (2026-11-09)

### Feat

- **warehouse**: Read Trino catalogues and sample them for verify
- **build**: Read Looker views as exposures of the columns they use

## v0.11.9 (2026-11-09)

### Feat

- **build**: Read the SQL in PySpark jobs for column lineage
- **cli**: Add konstruct gate, the check a change passes before it is proposed

## v0.11.8 (2026-11-09)

### Feat

- **cli**: Verify lineage on a sample of Snowflake, BigQuery or Databricks

## v0.11.7 (2026-11-09)

### Feat

- **definitions**: Read and write Apache Ossie semantic models

## v0.11.6 (2026-11-09)

### Feat

- **cli**: List the inputs of other repositories in konstruct status
- **build**: Build several repositories into one graph
- **definitions**: Derive an ontology of entities, measures and relationships
- **warehouse**: Read primary keys from DuckDB, Postgres and dbt constraints

## v0.11.5 (2026-11-09)

### Feat

- **cli**: Compare the data stack with any date in konstruct diff

## v0.11.4 (2026-11-09)

### Perf

- **build**: Build about twice as fast with compiled sqlglot and fewer tree copies

## v0.11.3 (2026-11-09)

### Fix

- **deps**: Pin actions and images, bound sqlglot and mcp, test on Python 3.14

## v0.11.2 (2026-11-09)

### Fix

- **sql**: Order a column's sources the same way in every process
- **graph**: Choose the same path between equal routes on every build
- Skip fetching the base branch when the repository has no origin

## v0.11.1 (2026-11-09)

### Refactor

- Capitalise Konstruct, build the viewer to one file, match the house formatting

## v0.11.0 (2026-11-09)

### Refactor

- **html**: Rebuild the graph viewer in Svelte and TypeScript
- Rename the project to konstruct and flatten the package layout

## v0.10.2 (2026-11-09)

### Feat

- **warehouse**: Rank columns by what query history shows people read

## v0.10.1 (2026-11-09)

### Feat

- **lineage**: Find columns that compute the same business idea differently

### Fix

- **release**: Only treat a real breaking-change footer as breaking

## v0.10.0 (2026-11-09)

### Feat

- **definitions**: Record business terms in definitions.yml and attach them to the graph

## v0.9.1 (2026-11-09)

### Fix

- **ci**: Never run dbt in the GitHub Action by default

### Perf

- **lineage**: Build large projects in linear time and update in seconds

## v0.9.0 (2026-11-09)

### Feat

- **lineage**: Export the graph as OpenLineage, Mermaid, DOT and CSV

## v0.8.0 (2026-11-09)

### Feat

- **ci**: Make konstruct a GitHub Action for pull request lineage review

### Fix

- **cli**: Allow diff --format selector and add --json-file for scripts

## v0.7.0 (2026-11-09)

### Feat

- **html**: Isolate a selected column's path and show verification results
- **html**: Rebuild the graph viewer on the Kodex Labs design system
- **lineage**: Explain how a column is calculated, composed down to sources

## v0.6.0 (2026-11-06)

### Feat

- **dagster**: Parse op-based jobs, schedules and sensors

## v0.5.1 (2026-11-06)

### Fix

- **readme**: Install from GitHub, since konstruct is not on PyPI yet

## v0.5.0 (2026-11-06)

### Feat

- **lineage**: Follow lineage into list elements and map values

## v0.4.0 (2026-11-06)

### Feat

- **warehouse**: Add Snowflake, BigQuery and Databricks connectors as extras

## v0.3.0 (2026-11-06)

### Feat

- **dagster**: Parse Dagster assets, dbt assets, jobs and schedules statically
- **dbt**: Report dbt YAML changes in konstruct diff

### Fix

- **graph**: Report the tasks that read changed data in impact

## v0.2.0 (2026-11-06)

### Feat

- **lineage**: Verify lineage against Postgres as well as DuckDB
- **dbt**: Select only the dbt nodes a change affects, column by column
- **lineage**: Add konstruct diff for column-level change review
- **dbt**: Render dbt Jinja without dbt, matching compiled lineage
- **lineage**: Follow lineage into struct fields
- **lineage**: Verify column lineage against the data by perturbation

### Fix

- **ci**: Use the runner's Chrome for browser tests and fix the default diff base

## v0.1.1 (2026-11-06)

### Fix

- **ci**: Push the release tag by name

## v0.1.0 (2026-11-06)

### Feat

- **skill**: Tell agents about --refresh, status and list
- **cli**: Rework the command line and add a typed Python API
- **skill**: Install a /konstruct skill for Claude Code and Cursor
- **mcp**: Add a stdio MCP server with impact, trace, search, describe and path
- **cli**: Add the konstruct command line
- **query**: Add impact, trace, path, search, describe and query
- **html**: Add a single-file interactive graph viewer
- **build**: Build the graph, report and viewer from every input
- **warehouse**: Read DuckDB, Postgres and Iceberg catalog metadata
- **airflow**: Parse Airflow DAG files statically
- **dbt**: Load dbt projects from the manifest and catalog
- **examples**: Add the jaffle_shop example with an Airflow DAG
- **sql**: Add column-level lineage for SQL statements with sqlglot
- **graph**: Add the graph model with impact, trace and path traversal

### Fix

- **ci**: Install Chromium once and cache it, and time-limit every job
- **readme**: Format the Python example and check Markdown code blocks before commit
- **ci**: Pin setup-uv to v10.3.3 and use the publish action's release/v1 branch
- **airflow**: Link a TaskGroup at its first and last tasks, as Airflow does
- **html**: Keep the selected node in view, columns in table order and dbt source names
- **lineage**: Follow seeds into the sources over them and stop guessing star columns
- **query**: Shorten long descriptions in impact and trace headers

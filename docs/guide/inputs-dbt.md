# Reading dbt projects

Konstruct reads a dbt project from dbt's artefacts when they exist, and from the project's own files
when they do not. This page explains what it reads in each case, how it renders models without
dbt, how it fetches the macros of dbt packages, and which models it leaves out.

## With dbt's artefacts

When `target/manifest.json` and `catalog.json` exist, Konstruct reads:

- models, seeds, snapshots and sources;
- tests, attached to the columns they test;
- `primary_key` constraints, exposures, descriptions and column types.

It analyses each model's compiled SQL. Where the manifest holds only raw SQL, it resolves `ref()` and
`source()` from the manifest.

In a trusted project, Konstruct runs `dbt docs generate` when the artefacts are missing or stale.
`[dbt] run = false` turns that off, and `--no-dbt` skips dbt for one build.

| Setting | What it sets |
|---------|--------------|
| `[dbt] projects` | The dbt projects to read. Default: every `dbt_project.yml` found |
| `[dbt] run` | Run `dbt docs generate` when artefacts are missing or stale (trusted projects only). Default: `true` |
| `[dbt] target` | `target.name` in the models Konstruct renders |
| `[dbt] vars` | dbt vars, as `dbt build --vars` takes them. `--vars` goes over these |
| `[dbt] fetch_packages` | Fetch the packages of a project without a manifest or `dbt_packages/` (trusted projects only) |
| `[dbt] package_hosts` | Hosts a git package may be fetched from besides github.com, gitlab.com and bitbucket.org (trusted projects only) |

## Without a manifest

Without a manifest, Konstruct reads the project from its files and renders each model's Jinja in a
sandbox. A fresh clone, a repository on GitHub and a project where dbt cannot run are read this way.

### What the sandbox renders

- Loops, variables, `ref`, `source` and `config`.
- `var()`, with the values `vars` in `dbt_project.yml` gives the project's models: the global ones,
  with the block under the project's name over them, and `--vars` or `[dbt] vars` over both. A
  package's macros called from a model see the same values.
- The project's macros, from the folders `macro-paths` names, and packages' macros
  (`dbt_utils.*`).
- `adapter.dispatch` and dbt's cross-database macros (`dbt.date_trunc`, `dbt.cast`, `dbt.concat`,
  `dbt.hash`, `dbt.date_spine` and others).
- An unknown macro becomes a function call that keeps its arguments, so the columns passed to it
  stay in the lineage.

The models are rendered for the adapter the dbt profile names, so `target.type` and
`adapter.dispatch` see it. [The SQL dialect](inputs-dialect.md#the-adapter-models-are-rendered-for)
says which adapter is used when no profile names one.

### Models, seeds and snapshots

- Konstruct reads each model SQL file and seed CSV file in `model-paths` and `seed-paths`.
- It reads each `{% snapshot %}` block of a SQL file in `snapshot-paths`, except one held in a Jinja
  comment or a `{% raw %}` block.
- A snapshot is placed where its `config()` says, else its YAML, else `snapshots:` in
  `dbt_project.yml`:
  - in its `target_schema` and `target_database` as written;
  - or in a `schema` put after the target's own schema (`main_hist`), as dbt's default
    `generate_schema_name` does. A project's own `generate_schema_name` is not applied;
  - under its `alias`.
- Each literal argument of a `config()` is read. Any other argument is an expression only Jinja
  reads.
- Where a snapshot's location is a template or such an expression
  (`"{{ target.schema }}_snapshots"`, `target_schema=target.schema ~ '_x'`), it is rendered.
  `target.schema` and `target.database` are where the project's models are read to be, whatever the
  profile gives (`main_snapshots` for a project read from its files alone).
- A snapshot dbt disables is left out as a model is: by its `config()`, its YAML, or `snapshots:` in
  `dbt_project.yml` where its folders end with its file's name.

### Versioned models

- The `versions:` of a model's YAML, and their `defined_in`, are read only from a manifest.
- Without one, each version's file is a model named for its file (`dim_customers_v2`).
- A `ref()` to the versioned model's own name (`ref('dim_customers')`, with or without `v=`) then
  finds no model.
- For a project with versioned models, generate the manifest with `dbt parse`.

## Macros

### Cross-database macros and dispatch

- As in dbt, the cross-database macros are also reached by their plain names (`date_trunc`,
  `safe_cast`, `type_int`), unless a macro of the project or a package has that name.
- Each one dispatches as dbt's does, whether called by its plain name, as `dbt.datediff` or through
  `adapter.dispatch('datediff', 'dbt')`.
- The project's `postgres__datediff` or `default__datediff` is written in place of dbt's own form. So
  is a package's, where `dispatch` in `dbt_project.yml` lists the package for the `dbt` namespace
  before `dbt`.
- A macro named `datediff` alone replaces only the plain name.
- `adapter.dispatch('name', 'package')` searches as dbt does: the packages `dispatch` in
  `dbt_project.yml` lists for that namespace, else the project, then the package. In each it looks
  for the adapter's macro, then that of the adapter it is built on (Spark for Databricks, Postgres
  for Redshift), then the `default__` one.

### The SQL cross-database macros write

- dbt's cross-database macros (`dbt.date_trunc`, `dbt.dateadd`, `dbt.datediff`, `dbt.cast` and
  others) are written in the form of the adapter's family: BigQuery, Postgres, Redshift, Snowflake,
  Spark and Databricks, Trino, Athena and Teradata, SQL Server, Fabric and Synapse for `datediff`,
  and the portable form, DuckDB's, for any other.
- Where the adapter's own form does not parse (Teradata's `dateadd`, `datediff` and
  `type_string()`), they are written in a form that does and reads the same columns.
- `dbt.datediff` keeps the lineage of both dates. Its portable form is kept for DuckDB and ClickHouse
  only: the dialects of MySQL, Oracle and SQLite, and sqlglot's default, read it with the second date
  as a unit word.
- For any other adapter, and for a project without a manifest rendered for no adapter Konstruct
  reads, `datediff` is read as an unknown function of both dates. So is a date part the adapter does
  not take, or one only dbt can render (a var set with `env_var`). The column keeps both dates'
  lineage without a formula.
- The type macros (`type_string()`, `type_numeric()` and others) and `api.Column.translate_type`,
  `api.Column.numeric_type` and `api.Column.string_type` give the adapter's type names.
- Another method of `api` stays a function call that keeps its arguments, which no dialect reads as
  a type. Build a project that casts to one with dbt, or pass `--dialect`.

### Package macros and names

- As in dbt, a package's macros are reached by its name (`dbt_utils.star`) and through
  `adapter.dispatch`. Only the project's own macros are reached by their names alone, so no package
  redefines `ref`, `source` or a macro of the project.
- A package named like a name every model sees is not used, with a warning. Such names are `ref`,
  `source`, `schema` and the other names of dbt or Jinja, the project's name and the project's
  macros.

### Macro files

- A generic test (`{% test %}`) or a materialisation (`{% materialization %}`) in a macro file is
  read as dbt reads it: as the macro `test_<name>` or `materialization_<name>_<adapter>`.
- As in dbt, each top-level block of a macro file is read on its own, and nothing outside the blocks
  is read. A stray tag between two macros (a separator line such as `{% ##### %}`) costs nothing, and
  a `{% set %}` outside every macro is not seen by them.
- A macro whose block does not parse is left out on its own, and the file's other macros are read.
  The build warns once for the file, naming the macro and how many models call it.
- A macro that calls `return(value)` ends there, and its call is that value, as in dbt: a boolean, a
  list or a dict, and not the text the macro writes.
- A `return` in the body of a `{% call %}` block ends the macro that called `caller()`, as in dbt.

### Overrides of ref and source

A project can override `ref` or `source`, and Konstruct follows the override:

```jinja
{% macro source(a, b) %}{% do return(builtins.source(a, b)) %}{% endmacro %}
```

- `builtins.ref`, `builtins.source` and `builtins.config` are dbt's own.
- An override's calls of itself, or of the other override, are followed as dbt follows them, up to 8
  calls deep. Each such call may have at most 8 arguments, each a text of up to 1,024 bytes, a
  number, a boolean or none.
- A call of an override with the arguments of a call of it still running resolves as dbt's own.
- Some calls resolve as dbt's own `ref` or `source`, with the arguments the model or macro gave:
  - where an override reads what the sandbox does not have, such as a method of dbt's Relation
    (`replace_path`, `include`) or a `var` with no value;
  - where a call beneath it goes deeper, or has other arguments, than the limits above.

  The build warns how many calls of which override resolved so, and why.

## Macro folders and project paths

- The folders `model-paths`, `seed-paths`, `snapshot-paths` and `test-paths` name are read only
  inside the dbt project. A path that is absolute or climbs out with `..` is left out, with a
  warning.
- `macro-paths` may also name a folder elsewhere in the folder the build reads, such as
  `../../dbt_macros` shared by the projects of a monorepo built from its root.
- A macro path above that folder, inside the git repository that holds it (the nearest folder that
  holds `.git`), is read only in a trusted project. Until then the build warns that it was left out.
- A build from GitHub fetches only the dbt project's folder, so it reads no macro path above it, and
  warns which it did not read.
- A macro path that is absolute, or that leads out of the repository as written or through a
  symbolic link, is left out, with a warning.
- A macro file that is a link out of the folder the build reads is read only in a trusted project.

## dbt packages

The macros of dbt packages are those installed in `dbt_packages/`. When a project has neither a
manifest nor `dbt_packages/` (a fresh clone, where `dbt deps` has not run), Konstruct can fetch the
packages itself, without dbt.

### When packages are fetched

- When the project is built from GitHub: `konstruct build OWNER/REPO` and `konstruct review URL`.
- When `[dbt] fetch_packages = true` asks, in a trusted project.
- `--no-packages` turns fetching off. The build summary lists the packages fetched for each project.

### What is fetched

- Each package `packages.yml` or `dependencies.yml` names, at the version `package-lock.yml` pins,
  else the newest release its range allows, with the packages it needs in turn.
- Only a package's macros and its own package files.
- A folder whose name starts with a dot, or holds a character other than a letter, a digit, `_`, `.`
  or `-`, is never read as part of a package's macros.

| Package | Where it is fetched from |
|---------|--------------------------|
| dbt Hub | GitHub, found through the Hub's index (`hub.getdbt.com`). Where the index cannot be reached, the most used packages (`dbt_utils`, `fivetran_utils`, `dbt_expectations`, `dbt_date`, `codegen`, `audit_helper` and `spark_utils`) are found by their repositories' tags |
| git | Its `revision` and `subdirectory`, from github.com, gitlab.com or bitbucket.org. A trusted project adds hosts with `[dbt] package_hosts` |
| `local` | Where it is, inside the repository |

### How packages are fetched

- By git over HTTPS, following no redirect.
- Without your credentials: none of your git configuration or `~/.netrc` is read.
- At most 100 MB a package, and 500 MB and five minutes a build, for all its dbt projects together.
- Nothing in a package runs outside the sandbox.

### The package cache

- Packages are kept in your user cache directory, by repository and release or commit:
  `$XDG_CACHE_HOME/konstruct/packages`, otherwise under `~/.cache`, `~/Library/Caches` or
  `%LOCALAPPDATA%`. Nothing is cached in CI.
- The next build reads them from the cache.
- A package no build has used for 30 days is removed. Past 2,000 MB, the least recently used are
  removed, before and after a build's fetches, though none used in the last hour.

### When a package is not fetched

- Two packages of one name would each replace the other. The one the project names itself is used,
  else neither.
- A package that cannot be fetched is named in a warning, with git's reason, and the models that
  call its macros are read as before. This covers a private repository, a URL written as a template
  or with a control character, a user name, a query or a fragment, a `tarball` or `private` package,
  and a host that is not allowed.
- `konstruct review URL` renders both sides of a changed model with the packages the head's build
  fetched.

## Disabled models

Without a manifest, Konstruct leaves out a model dbt disables, as dbt leaves it out of its manifest.

### Where `enabled` is read

1. The `enabled` its `config()` call gives, rendered in the sandbox with the project's vars and those
   `--vars` or `[dbt] vars` give (`enabled=var('shopify_api', 'rest') == 'rest'`).
2. Else `config: {enabled: false}` in its YAML.
3. Else `+enabled` in `dbt_project.yml`.

### How `config()` is read

- The template is read as Jinja reads it, so `{% do config(...) %}` and `{% set x = config(...) %}`
  are calls too.
- A `config()` in a Jinja comment, a `{% raw %}` block or a string gives nothing, as dbt never runs
  it.
- Only the `enabled` argument decides. The call's other arguments may read the adapter or a name the
  file sets before it, and the model is still left out when its `enabled` is false.

### Models kept with a warning

The build keeps a model, and warns which models it kept, when its `enabled` depends on something
Konstruct does not know:

- a macro of a package that is not installed;
- a name nothing defines;
- a `var` or `env_var` without a default;
- the adapter's type, when neither a manifest nor the profile names it;
- `target.schema` or `target.database`, when the profile's output for the target does not give it;
- a `config()` inside an `{% if %}` or another block, or part of a larger expression.

So does Jinja that dbt fails on: a tag, a string, a bracket, a comment or a raw block that does not
close, in the model or in a hook its `config()` gives.

## dbt vars

A project that switches models or behaviour on with vars is read as you build it when you give the
same vars with `--vars` (as `dbt build --vars` takes them) or `[dbt] vars` (see
[dbt Vars](../reference/configuration.md#dbt-vars)).

Without them, `var()` reads only the project's `dbt_project.yml`:

- a package's own `dbt_project.yml` vars are not seen;
- a value that is itself a template (`"{{ env_var('START_DATE') }}"`) is unknown, so the call's
  default is used.

Where those values change the lineage, build the project with dbt so that its compiled SQL is read.

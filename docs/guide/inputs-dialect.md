# The SQL dialect

Konstruct reads SQL in one dialect per dbt project, and one for the SQL outside dbt. The dialect
matters: BigQuery reads a double-quoted string as a string, and most other dialects read it as a
column name, so a wrong dialect changes the lineage. This page explains how the dialect is chosen
and how to set it.

The build summary, `REPORT.md` and `graph.json` say which dialect was used and why:

```text
  dialect   bigquery (from the dbt profile)
```

Where it is wrong, set it:

```bash
konstruct build --dialect snowflake
```

or in `konstruct.toml`:

```toml
dialect = "snowflake"
```

`konstruct review` and `konstruct diff` take `--dialect` too.

## How the dialect is chosen

Konstruct takes the first of these that names a dialect:

1. `--dialect`, or `dialect` in `konstruct.toml`.
2. The adapter of the dbt manifest.
3. The adapter of a warehouse the build connects to.
4. The `type` of the target of the dbt project's profile.
5. The one dbt adapter the repository's own files name.
6. sqlglot's default.

`graph.json` records the choice in `meta.dialect`, `meta.dialect_source` and
`meta.dialect_evidence` (see [Outputs](../reference/outputs.md)).

A type, or a manifest's adapter, that has no SQL dialect Konstruct reads (`glue`, `vertica`) is named
in a warning, once for each project. The dialect is then chosen as if no adapter were named.

## Read from the dbt profile

- The profile is read as data, without trust, from the `profiles.yml` files dbt reads, in dbt's
  order: the one in `DBT_PROFILES_DIR`, the project's own, then `~/.dbt/profiles.yml`.
- dbt reads only the first of these files that exists. Konstruct passes over a file that does not
  have the project's profile and reads the profile from the next file that has it.
- The target is the one `[dbt] target` names, else `DBT_TARGET`, else the profile's `target`, else
  `dev`.
- Where the profile has no such target, or names it with a template, Konstruct reads the type every
  target shares.
- A type is not read when it is written as a template, is longer than 64 characters, or, after
  lower-casing, holds anything but lower-case letters, digits and underscores.
- A build of a repository on GitHub (`konstruct build OWNER/REPO`) reads only the project's own
  `profiles.yml`, for the dialect and for `target.name`. Your `DBT_PROFILES_DIR`, `DBT_TARGET` and
  `~/.dbt/profiles.yml` do not change it. The same holds for `konstruct review URL`.

## Read from the repository's files

Most public repositories keep their dbt profile in `~/.dbt`, outside the repository. Where nothing
above names a dialect, Konstruct reads the repository's files for the dbt adapter it installs.

### When the files are read

- For each dbt project with no profile in any file dbt reads, and whose dialect no option,
  configuration, manifest or warehouse names. The files give its dialect and the adapter its models
  are rendered for.
- For the build's own dialect, which the SQL outside dbt is read in. This applies where no option,
  configuration, manifest, warehouse or profile names one and no dbt project has a profile, and also
  in a repository with no dbt project.

### What is read

The files are read as data and never run. Konstruct reads a `dbt-<adapter>` requirement as the tools
that install it read one, without comments:

| File | What is read |
|------|--------------|
| `requirements*.txt`, `requirements*.in` | Each line |
| `pyproject.toml` | Dependencies, optional dependencies and dependency groups, with Poetry's and uv's |
| `setup.cfg` | `install_requires` and `extras_require` |
| `Pipfile` | `[packages]` and `[dev-packages]` |
| `environment.yml` | Its `dependencies` and their `pip` list |
| `.github/workflows` | A package a `run` step installs (`pip install`, `uv pip install`, `uv add`, `poetry add`) |
| A profiles file anywhere in the repository (`sample_profiles.yml`, `ci/profiles.yml`) | The `type` of each target |

- A dbt project's own `profiles.yml` names that project's adapter alone, and is not read as a
  repository file.
- For a project in a folder of a git repository, the files directly in each folder above it, up to
  the repository's top, and the workflows of each, are read too. A dbt project's `profiles.yml` there
  is left out. A build of a repository on GitHub, and `konstruct review URL`, check those files out
  with the project's directory.
- A change to any file read makes the graph out of date, as a change to an input does.

### What is left out

- The files are found as discovery finds a project's. Konstruct skips a `docs` folder (its
  requirements are those the documentation is built with), a hidden folder (the workflows aside),
  installed packages (`dbt_packages`, `site-packages`, `node_modules`) and a virtual environment (a
  folder holding `pyvenv.cfg`), whose adapters ship sample profiles.
- A link, to a file or to a folder such as `.github/workflows`, is never followed. A file whose real
  path is outside the repository is not read.
- Only adapters whose dialect Konstruct reads count.

### Which files decide

The first of these groups that names any adapter decides:

1. **Main requirements**, those the project is installed with: `requirements.txt` and
   `requirements.in` (and any other `requirements*` file except those in the next group), the
   `[project]` `dependencies` of `pyproject.toml` and Poetry's main dependencies, `install_requires`
   in `setup.cfg`, `[packages]` in a `Pipfile`, and `environment.yml`.
2. **Development requirements**, those it is developed and tested with: `requirements-dev*`,
   `requirements-test*`, `requirements-ci*` and `requirements-local*` (with `_` or `.` too), optional
   dependencies, dependency groups and the development groups of Poetry and uv, `extras_require`,
   `[dev-packages]`, and the packages a workflow installs.
3. **The targets of the profiles files**, usually a CI test's.

Within the group that decides:

- Where its adapters share one dialect, the SQL is read in it. `dbt-synapse` and `dbt-sqlserver` are
  both T-SQL.
- An adapter whose package another one's depends on does not count beside it: `dbt-spark` is
  `dbt-databricks`'s, and `dbt-postgres` is `dbt-redshift`'s, in a lock file.
- Where the adapters are of several dialects, none is chosen. A profiles file never breaks the tie.

For example, `dbt-snowflake` in `requirements.txt` is read as Snowflake beside `dbt-duckdb` in
`requirements-dev.txt` and a `ci/profiles.yml` whose target is DuckDB.

The summary names the files that name the chosen adapter:

```text
  dialect   clickhouse (from requirements.txt)
```

Where they name several dialects and nothing chooses one, the SQL is read in sqlglot's default and
the summary names the adapters:

```text
  dialect   sqlglot default (the repository names bigquery and duckdb; pass --dialect)
```

`meta.dialect_inferred` in `graph.json` lists each adapter the files name, as
`{"adapter", "file", "role"}` (see [Outputs](../reference/outputs.md)).

## The adapter models are rendered for

Without a manifest, Konstruct renders a project's models itself (see
[Reading dbt projects](inputs-dbt.md#without-a-manifest)). It renders them for an adapter, as dbt
does: `target.type` is that adapter, and `adapter.dispatch` chooses its macros (`snowflake__`, else
`default__`).

1. The adapter the profile names, where Konstruct reads its dialect. A profile's adapter comes first
   whatever dialect is given.
2. Else the adapter of the dialect `--dialect` or `konstruct.toml` names (`sqlserver` for `tsql`).
3. Else, for a project with no profile, the adapter the repository's files name.

## Several dbt projects

- In a repository with several dbt projects, each project's SQL is read in its own manifest's
  adapter, else the warehouse's, else its own profile's, else, for a project with no profile, the
  repository's adapter. Another project's profile is never used.
- The SQL outside dbt is read in the first that names one, else, where no project has a profile, in
  the repository's adapter.
- A model whose dialect is not the build's has it in `graph.json` as `attrs.dialect` (null for
  sqlglot's default). `konstruct diff` and `konstruct review` read each changed model's SQL in it.
- The formulas and exports read the build's dialect. In a repository whose projects name different
  adapters, that is the first project's.

## Comparing commits

- `konstruct review` and `konstruct diff` render and read both sides of a change as the build did:
  in the dialect it was given, and each project without a profile for the adapter the build took
  from the repository's files at the head (`meta.dialect_inferred`). The base's files are not read
  for it again.
- `konstruct timeline`, at each commit, and the gate, building the base, also read each project
  without a profile for that adapter, and in the dialect `--dialect` gave the build. A commit's files
  read on their own may not hold the files above the project.

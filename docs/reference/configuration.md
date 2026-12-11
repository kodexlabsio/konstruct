# Configuration

Konstruct needs no configuration: it discovers the inputs of a repository by itself. Add settings
when discovery needs help, for example to name a warehouse, limit the paths read, or set dbt vars.

Put the settings in `konstruct.toml` at the project root, or under `[tool.konstruct]` in
`pyproject.toml`. `konstruct init` writes a commented `konstruct.toml` from what discovery found.

```toml
dialect = "postgres"
exclude = ["scratch/**"]

[dbt]
target = "prod"

[[warehouse]]
type = "postgres"
dsn = "${WAREHOUSE_DSN}"
schemas = ["raw", "analytics"]
```

- `${VAR}` and `${VAR:-default}` read the environment, so credentials stay out of the file.
- Warehouses, and paths that lead outside the project, are used only once the project is trusted.
  Konstruct runs dbt only in a trusted project (see
  [Trusting a project's connections](#trusting-a-projects-connections)).

## Project settings

| Key | Default | What it sets |
|-----|---------|--------------|
| `dialect` | From the dbt manifest, the warehouse, the dbt profile or the repository's files | The SQL dialect the SQL is read in |
| `default_catalog` | None | The catalogue for unqualified tables in Airflow and SQL files |
| `default_schema` | None | The schema for unqualified tables in Airflow and SQL files |
| `exclude` | None | Glob patterns of files discovery skips |
| `out_dir` | `konstruct-out` | The output directory |
| `repositories` | None | Other repositories built into the same graph |

```toml
dialect = "postgres"              # default: dbt manifest, warehouse, profile, repository's files
default_catalog = "analytics"     # for unqualified tables in Airflow and SQL files
default_schema = "public"
exclude = ["scratch/**"]
out_dir = "konstruct-out"
repositories = ["../marketing"]   # other repositories built into the same graph
```

## dbt

| Key | Default | What it sets |
|-----|---------|--------------|
| `projects` | Every `dbt_project.yml` found | The dbt projects to read |
| `run` | `true` | Run `dbt docs generate` when artefacts are missing or stale. Trusted projects only |
| `target` | `DBT_TARGET`, else the profile's target, else `prod` | `target.name` in the models Konstruct renders |
| `fetch_packages` | `false` (a repository built from GitHub fetches them) | Fetch the dbt packages named by a project that has no manifest and no `dbt_packages/`. Trusted projects only |
| `package_hosts` | `github.com`, `gitlab.com` and `bitbucket.org` | More hosts a git package may be fetched from. Trusted projects only |
| `vars` | None | dbt vars, as `dbt build --vars` gives them. `--vars` on the command line goes over these (see [dbt vars](#dbt-vars)) |

```toml
[dbt]
projects = ["transform"]          # default: every dbt_project.yml found
run = true                        # run `dbt docs generate` when artefacts are missing or stale (trusted projects only)
target = "prod"                   # target.name in models Konstruct renders; default: DBT_TARGET, else the profile's target, else prod
fetch_packages = false             # fetch the dbt packages a project without a manifest or dbt_packages/ names (trusted projects only)
package_hosts = ["git.example.com"] # hosts a git package may be fetched from besides github.com, gitlab.com and bitbucket.org (trusted projects only)
vars = { claims_enabled = true }  # dbt vars, as `dbt build --vars` gives them; --vars goes over these
```

## Input paths

Each input finds its files by itself. Set its paths to read only those files.

| Table and key | Default | What it reads |
|---------------|---------|---------------|
| `[airflow] dags` | Python files that look like DAGs | Airflow DAG files |
| `[dagster] paths` | Python files that look like Dagster definitions | Dagster definitions |
| `[spark] paths` | Every file that uses Spark | Spark jobs, notebooks and pipelines |
| `[spark] dialect` | `spark` | The SQL dialect of their `spark.sql` strings (`spark` or `databricks`) |
| `[looker] paths` | Every `*.lkml` file | LookML |
| `[powerbi] paths` | Every `*.tmdl` file | Power BI semantic models in TMDL |
| `[alteryx] paths` | Every `*.yxmd`, `*.yxwz` and `*.yxmc` file | Alteryx workflows, apps and macros |
| `[informatica] paths` | Every XML file that starts with `POWERMART` | Informatica PowerCenter exports |
| `[adf] paths` | The files discovery recognises | Data Factory, Synapse and Fabric pipeline files |
| `[ssis] paths` | Every `*.dtsx`, `*.dtproj` and `*.conmgr` file | SSIS packages, project files and connection managers |
| `[sql] paths` | `.sql` files outside dbt folders and not used by DAGs | Plain SQL files |
| `[definitions] paths` | Every `definitions.yml` | Business terms |
| `[glossary] paths` | Every `glossary.*` and `*.glossary.*` file | Business terms as JSON Lines, YAML or CSV |
| `[vocabularies] paths` | None | SKOS or OWL vocabularies, read as terms. Needs `konstruct[rdf]` |
| `[ossie] paths` | Every `*.ossie.yaml` | Apache Ossie models |
| `[ingestion] paths` | The files discovery recognises, which add no tables | Loader configuration, which may add tables |
| `[ontologies] packs` | All packs | The ontology packs to bind. `[]` binds none |

```toml
[airflow]
dags = ["orchestration/dags"]     # default: Python files that look like DAGs

[spark]
paths = ["jobs/"]                 # Spark jobs, notebooks and pipelines; default: every file that uses Spark
dialect = "spark"                 # the SQL dialect of their spark.sql strings (or "databricks")

[looker]
paths = ["lookml/"]               # LookML; default: every *.lkml file

[powerbi]
paths = ["reports/Sales.SemanticModel"]  # TMDL; default: every *.tmdl file

[alteryx]
paths = ["workflows/"]            # workflows, apps and macros; default: every *.yxmd, *.yxwz and *.yxmc file

[informatica]
paths = ["informatica/"]          # PowerCenter exports; default: every XML file that starts with POWERMART

[sql]
paths = ["sql/**/*.sql"]          # default: .sql files outside dbt folders and not used by DAGs

[definitions]
paths = ["definitions.yml"]       # business terms; default: every definitions.yml

[ontologies]
packs = ["stripe", "shopify"]     # ontology packs to bind; default: all; [] for none

[glossary]
paths = ["glossary.csv"]          # business terms as JSON Lines, YAML or CSV

[vocabularies]
paths = ["vocabulary/business.ttl"]  # SKOS or OWL, read as terms; needs konstruct[rdf]

[ossie]
paths = ["semantic/"]             # Apache Ossie models; default: every *.ossie.yaml

[adf]
paths = ["factory/"]              # Data Factory, Synapse and Fabric pipeline files

[ssis]
paths = ["etl/"]                  # SSIS packages, project files and connection managers

[ingestion]
paths = ["pipelines/", "meltano.yml"]  # loader configuration, which may add tables
```

## Loaders

| Table and key | Default | What it sets |
|---------------|---------|--------------|
| `[fivetran] lineage` | `true` | Read the Platform Connector's lineage tables |
| `[dlt] lineage` | `true` | Read the schemas in each dataset's `_dlt_version` |

```toml
[fivetran]
lineage = false

[dlt]
lineage = false
```

## Plugins

| Table and key | Default | What it sets |
|---------------|---------|--------------|
| `[plugins] enabled` | None | The installed plugins this project runs (see [Writing a Konstruct plugin](../guide/plugins.md)) |

```toml
[plugins]
enabled = ["konstruct-yaml-pipelines"]
```

## Sensitive data

See [Sensitive data and erasure](../guide/sensitivity.md).

| Key | Default | What it sets |
|-----|---------|--------------|
| `holders` | None | Models and exposures marked to hold sensitive data. Patterns allowed |
| `sanitisers` | None | Functions that remove sensitivity. A hash does not |
| `tags` | The built-in tags | More warehouse tags that mark a column sensitive |
| `k` | `10` | The distinct keys each group of an aggregate must hold |

```toml
[sensitivity]
holders = ["customers", "crm_*"]
sanitisers = ["tokenise"]
tags = ["restricted"]
k = 10
```

## Column usage

Column usage comes from the warehouse's query history, and is off by default (see
[Column usage from query history](../guide/usage.md)). The project must be trusted.

| Key | Default | What it sets |
|-----|---------|--------------|
| `enabled` | `false` | Read query history |
| `days` | `90` | How many days of history to read |
| `exclude_users` | None | Users whose queries are not counted |

```toml
[usage]
enabled = true
days = 90
exclude_users = ["DBT_SERVICE"]
```

## Category values

The values of low-cardinality text columns, copied into the graph (see
[Category values](../guide/inputs.md#category-values)). Nothing is read unless `columns` lists the
column, and only in a trusted project.

| Key | Default | What it sets |
|-----|---------|--------------|
| `columns` | None | Patterns of `relation.column`. A bare `"*"` warns |
| `max_values` | `20` | The most distinct values a category column may have |
| `max_rows` | `100000` | The rows read of each table |
| `seconds` | `30` | The time the whole build is given for these reads, at most 86400 |

```toml
[categories]
columns = ["orders.status", "customers.segment", "orders.*_type"]
max_values = 20
max_rows = 100000
seconds = 30
```

## Warehouses

Each `[[warehouse]]` table names one warehouse. Setting any warehouse turns warehouse discovery off.

| `type` | Needs | Keys |
|--------|-------|------|
| `postgres` | | `dsn`, `schemas` |
| `duckdb` | | `path` |
| `snowflake` | `konstruct[snowflake]` | `account`, `user`, `password`, `database`, `databases` (optional, for more than one). Other options go to `snowflake.connector.connect` |
| `bigquery` | `konstruct[bigquery]` | `project`, `datasets`. Uses application default credentials |
| `databricks` | `konstruct[databricks]` | `server_hostname`, `http_path`, `access_token`, `catalogs` |
| `trino` (and Starburst) | `konstruct[trino]` | `host`, `port`, `user`, `password` or `token` (either one means https), `catalog` (the default for catalogs), `schema` (for unqualified tables), `catalogs`. Other options go to `trino.dbapi.connect` |
| `iceberg` | | `name` (the catalogue name SQL uses, such as `lake.sales.orders`), `uri`, `namespaces`, and `[warehouse.properties]`, passed to `pyiceberg.catalog.load_catalog` |

```toml
[[warehouse]]                     # setting any warehouse turns discovery off
type = "postgres"
dsn = "${WAREHOUSE_DSN}"
schemas = ["raw", "analytics"]

[[warehouse]]
type = "duckdb"
path = "data/local.duckdb"

[[warehouse]]                     # needs konstruct[snowflake]; options go to snowflake.connector.connect
type = "snowflake"
account = "acme-xy12345"
user = "${SNOWFLAKE_USER}"
password = "${SNOWFLAKE_PASSWORD}"
database = "ANALYTICS"
databases = ["RAW", "ANALYTICS"]  # optional: more than one database

[[warehouse]]                     # needs konstruct[bigquery]; uses application default credentials
type = "bigquery"
project = "my-project"
datasets = ["shop", "marts"]

[[warehouse]]                     # needs konstruct[databricks]
type = "databricks"
server_hostname = "${DATABRICKS_HOST}"
http_path = "${DATABRICKS_HTTP_PATH}"
access_token = "${DATABRICKS_TOKEN}"
catalogs = ["main"]

[[warehouse]]                     # needs konstruct[trino]; Starburst too
type = "trino"                    # other options are passed to trino.dbapi.connect
host = "trino.example.com"
port = 443
user = "me"
password = "${TRINO_PASSWORD}"    # or token = "${TRINO_JWT}"; either one means https
catalog = "lake"                  # default for catalogs
schema = "sales"                  # for unqualified tables
catalogs = ["lake", "hive"]

[[warehouse]]
type = "iceberg"
name = "lake"                     # the catalogue name SQL uses, e.g. lake.sales.orders
uri = "http://localhost:8181"
namespaces = ["sales"]
[warehouse.properties]            # passed to pyiceberg.catalog.load_catalog
credential = "${ICEBERG_CREDENTIAL}"
```

## dbt vars

`[dbt] vars` sets dbt vars for every build, as `dbt build --vars` does.

```toml
[dbt]
vars = { claims_enabled = true }
```

### What the vars reach

- What `var()` gives in the models Konstruct renders itself, in the macros they call (a package's
  too), and in the templates of sources and `enabled` settings.
- So the vars decide which models a var enables.
- An untrusted project's `[dbt] vars` are still read for the models Konstruct renders itself.
- The vars a build reads its own dbt projects with (`[dbt] vars`, with `--vars` over them) reach the
  dbt projects of every repository in `repositories` too, over that repository's own `[dbt] vars`.
  This is how one `dbt build --vars` behaves.

### Which value wins

dbt's order holds, from strongest to weakest:

1. `--vars` on the command line (`build`, `review`, `gate`), name by name.
2. `[dbt] vars`.
3. The vars in `dbt_project.yml`, including a block under the project's name.
4. A `var()` call's default.

### Values and limits

- Values are TOML values, read as data. Give a date as its text.
- A value that is a template (`{{ ... }}` or `{% ... %}`) is dbt's to render, so Konstruct's sandbox
  does not know it. Neither its text nor the var's default stands in for it, and a model whose
  `enabled` reads it is kept, with a warning. The same holds for such a value in
  `dbt_project.yml`.
- `[dbt] vars` and `--vars` are each at most 64 KiB written as JSON, 10,000 values and 32 levels
  deep.
- An integer beyond 64 bits, NaN or infinity is an error, since graph.json records the vars as JSON.

### When Konstruct reads a manifest or runs dbt

- A project whose `target/manifest.json` Konstruct reads is read as dbt compiled it. dbt decided
  which models the vars enable when it wrote the manifest.
- When Konstruct runs dbt, it passes the vars on. As soon as dbt succeeds, it records them with the
  manifest's `invocation_id`, which is new for every run of dbt.
- The record is kept by the manifest's path in your user cache directory:
  `$XDG_CACHE_HOME/konstruct/dbt-vars`, otherwise `~/.cache`, `~/Library/Caches` or
  `%LOCALAPPDATA%`. It belongs to the manifest, whatever `--out` a build writes to, and is never in
  the repository.
- A record that is a link, or that someone else can write, is not read.
- A manifest is stale, and dbt runs again with the build's vars (once the project is trusted), when
  it was made with other vars than the build's, or when the build has vars and Konstruct did not
  make the manifest (dbt run by hand writes a new `invocation_id`).
- In CI (`CI` or `GITHUB_ACTIONS` set) there is no cache. A manifest is read as made with no vars,
  and a build with vars runs dbt every time.
- Where dbt does not run (`--no-dbt`, an untrusted project, dbt not on `PATH`), the build warns that
  the manifest was not made with these vars. The models it enables and their compiled SQL follow
  the vars dbt was run with, so run dbt with the same vars yourself.

### Vars at other commits

- graph.json records the vars given with `--vars` as `meta.dbt_vars`.
- `review`, `timeline` and the base `gate` builds read each commit with that commit's own
  `[dbt] vars`, with the recorded vars over them, as the build read the working tree.
- `diff`, and the gate's comparison of a model's SQL, read both sides of a model with the working
  tree's `[dbt] vars`, as they read both with its `dbt_project.yml`.
- So `diff` does not see a change made only to `[dbt] vars`, or to the vars in `dbt_project.yml`,
  and the gate can pass it.

### Vars and trust

- dbt renders `profiles.yml` with the vars it is given, so a var can choose a connection's host or
  user. `[dbt] vars` are therefore part of what `konstruct trust` records, and Konstruct passes them
  to dbt only in a trusted project.
- dbt renders the text of a var as Jinja, so an `env_var()` in a value of `[dbt] vars` or `--vars`
  reads the environment when dbt runs. `konstruct trust` lists the environment variables those
  `[dbt] vars` read.
- `--vars` is your own, as dbt's own option is. A trusted project passes it to dbt without another
  `konstruct trust`, so give it only values you would give `dbt build --vars` in that project.

## Trusting a project's connections

A repository's own `konstruct.toml` and `profiles.yml` can name a warehouse, read environment
variables into its connection, and point Konstruct at paths outside the project. Running dbt runs
the repository's macros and SQL. Konstruct uses those settings, and runs dbt, only once you trust
the project:

```bash
konstruct trust             # after reviewing konstruct.toml and profiles.yml
konstruct trust --revoke    # stop trusting them
```

`konstruct status` shows whether the project is trusted.

### What the record covers

`konstruct trust` records a SHA-256 of the settings that carry connections and paths:

- the `[[warehouse]]` and `[usage]` tables in `konstruct.toml` (or `[tool.konstruct]`);
- `fetch_packages` and `package_hosts` under `[dbt]`, which choose what a build fetches and from
  where;
- `vars` under `[dbt]`, which dbt renders `profiles.yml` with;
- `columns` under `[categories]`, which choose the columns whose values are copied into the graph;
- each path setting that leads outside the project, together with where it leads;
- each dbt project's `macro-paths` above the folder built, together with where each leads;
- every `profiles.yml` in the repository that a dbt project reads;
- the same for each repository listed in `repositories`.

The path settings are `out_dir`, `repositories`, `[dbt] projects`, `[airflow] dags`, and `paths`
under `[dagster]`, `[spark]`, `[looker]`, `[powerbi]`, `[adf]`, `[ssis]`, `[definitions]`,
`[glossary]`, `[vocabularies]`, `[ossie]` and `[sql]`.

- A path leads where its symbolic links resolve.
- A `[sql]` glob is judged by its part before the first wildcard.
- Other settings, such as `exclude`, and paths inside the project can change freely.
- A change to any covered setting no longer matches the record, so the project is untrusted again
  until you review it and run `konstruct trust` once more.

`konstruct trust` prints the files it covers, the environment variables they read, the macro paths
above the folder built that it lets the build read (with where each leads), and the dbt projects it
lets Konstruct run dbt in.

The record is kept outside the repository, in `$XDG_CONFIG_HOME/konstruct/trusted.json`. Without
`XDG_CONFIG_HOME` it is in `~/.config/konstruct/`, `~/Library/Application Support/konstruct/` on
macOS, or `%APPDATA%\konstruct\` on Windows.

### What trust lets dbt do

The record does not cover the dbt project's models, macros and hooks. Trusting a project lets
Konstruct run `dbt docs generate` in it, which runs the repository's Jinja and SQL with your
environment and your profile's credentials. That holds now and after any later change to that code.
Trust a project only when you would run dbt in it yourself.

### Until the project is trusted

| Setting | What Konstruct does |
|---------|---------------------|
| A warehouse in `konstruct.toml` or in the repository's `profiles.yml` | Skips it without reading the environment variables it names, and warns once per build: ``the project is not trusted; run `konstruct trust` after reviewing it``, naming what it skipped. The build still succeeds from the files. A DuckDB file inside the project is read |
| A DuckDB `path` outside the project, or one that reads the environment | Skips it, with the same warning |
| Running dbt | Never runs dbt, whatever the profile names. The build reads the `target/manifest.json` already there, even when it is older than the models. Without one, it warns that dbt was not run and leaves that dbt project out of the graph. Run `dbt docs generate` yourself, or trust the project |
| A path setting that leads outside the project | Stops with an error that names the setting. `--out` sets the output directory instead |
| A `konstruct-out` that is a symbolic link leading outside the project | Stops with an error. `--out` sets the output directory instead |
| A file in an input directory, discovered or configured, that leads outside the project through a symbolic link (dbt artefacts, macros and Airflow SQL templates included) | Does not read it, and warns once for each directory that holds such links |
| A dbt project's `macro-paths` entry above the folder built, in the git repository that holds it | Does not read it, warns for each, and names it in the warning about what it skipped |
| `[usage] enabled = true` | Does not read query history, with the same warning as for a warehouse |
| `konstruct verify` without `--warehouse` | Uses only a DuckDB file or Postgres database that the last build read and that the configuration still allows under the trust recorded now |

Trusted or not:

- Each file Konstruct writes in the output directory replaces what is there, so a symbolic link
  committed in `konstruct-out` is replaced, never followed.
- A DuckDB file that discovery finds in the project is never covered by the record. It is read only
  when it is inside the project, and a symbolic link that leads outside is skipped with a warning.
  To read such a file, name it under `[[warehouse]]` and trust the project.

### Settings that are always trusted

Your own settings are always trusted:

- `~/.dbt/profiles.yml`;
- a `profiles.yml` in a `DBT_PROFILES_DIR` outside the project (a relative `DBT_PROFILES_DIR` is read
  from the dbt project's directory, as dbt reads it);
- options given on the command line or to `Project.build`.

They connect to warehouses in an untrusted project, but do not make Konstruct run dbt there.

The project's own `profiles.yml`, and one in a `DBT_PROFILES_DIR` inside the repository (as named,
or where its links lead), is read only when it is a regular file of the repository. A symbolic link
in its place is not followed, so a repository cannot have a file elsewhere on the machine read.

### Trust in CI

- On a branch whose content is already trusted, such as the default branch after review,
  `KONSTRUCT_TRUST_CONFIG=1` or `--trust-config` trusts the project without a record.
- Never set either for a pull request from a fork, or for any branch whose `konstruct.toml` and
  `profiles.yml` have not been reviewed. The change under review would choose the connections and
  the environment variables sent to them.
- To read a warehouse for pull requests, have the workflow write the profile outside the checkout
  and point `DBT_PROFILES_DIR` at it. That profile is trusted without trusting the repository.

## Environment

| Variable | Effect |
|----------|--------|
| `KONSTRUCT_LOCALE` | The language `graph.html` opens in when the reader has not chosen one, such as `de` or `pt-BR` (see [the viewer](../guide/viewer.md)) |
| `KONSTRUCT_NO_PLUGINS` | `1` runs no plugin, whatever `[plugins] enabled` says, as `--no-plugins` does (see [Writing a Konstruct plugin](../guide/plugins.md)) |
| `KONSTRUCT_TRUST_CONFIG` | `1` trusts every project, as `--trust-config` does (see [Trusting a project's connections](#trusting-a-projects-connections)) |
| `KONSTRUCT_SERVE_TOKEN` | The bearer token `konstruct serve --host` requires (see [Access](http-api.md#access)) |
| `XDG_CONFIG_HOME` | Where `konstruct trust` keeps its record, in `konstruct/trusted.json` |
| `KONSTRUCT_WORKERS` | How many worker processes analyse dbt models in a build: by default one per CPU, up to eight. `1` analyses them in the build's own process |

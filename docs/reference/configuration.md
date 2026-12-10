# Configuration

Configuration is optional. Put it in `konstruct.toml` at the project root, or under `[tool.konstruct]` in `pyproject.toml`. `${VAR}` and `${VAR:-default}` read the environment, so credentials stay out of the file. Warehouses, and paths that lead outside the project, are used only once the project is trusted, and Konstruct runs dbt only in a trusted project (see [Trusting a Project's Connections](#trusting-a-projects-connections)).

```toml
dialect = "postgres"              # default: dbt manifest, warehouse, profile, repository's files
default_catalog = "analytics"     # for unqualified tables in Airflow and SQL files
default_schema = "public"
exclude = ["scratch/**"]
out_dir = "konstruct-out"
repositories = ["../marketing"]   # other repositories built into the same graph

[dbt]
projects = ["transform"]          # default: every dbt_project.yml found
run = true                        # run `dbt docs generate` when artefacts are missing or stale (trusted projects only)
target = "prod"                   # target.name in models Konstruct renders; default: DBT_TARGET, else the profile's target, else prod
fetch_packages = false             # fetch the dbt packages a project without a manifest or dbt_packages/ names (trusted projects only)
package_hosts = ["git.example.com"] # hosts a git package may be fetched from besides github.com, gitlab.com and bitbucket.org (trusted projects only)
vars = { claims_enabled = true }  # dbt vars, as `dbt build --vars` gives them; --vars goes over these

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
paths = ["glossary.csv"]           # business terms as JSON Lines, YAML or CSV; default: every
                                  # glossary.* and *.glossary.* file

[vocabularies]
paths = ["vocabulary/business.ttl"]  # SKOS or OWL, read as terms; needs konstruct[rdf]

[ossie]
paths = ["semantic/"]             # Apache Ossie models; default: every *.ossie.yaml

[adf]
paths = ["factory/"]              # Data Factory, Synapse and Fabric pipeline files; default: the files discovery recognises

[ssis]
paths = ["etl/"]                  # SSIS packages, project files and connection managers; default: every *.dtsx, *.dtproj and *.conmgr file

[plugins]
enabled = ["konstruct-yaml-pipelines"]  # installed plugins this project runs; default: none

[ingestion]
paths = ["pipelines/", "meltano.yml"]  # loader configuration, which may add tables; default: the files discovery recognises, which add none

[fivetran]
lineage = false                   # read the Platform Connector's lineage tables; default true

[dlt]
lineage = false                   # read the schemas in each dataset's _dlt_version; default true

[sensitivity]                     # see Sensitive Data and Erasure
holders = ["customers", "crm_*"]  # models and exposures marked to hold sensitive data
sanitisers = ["tokenise"]         # functions that remove sensitivity; a hash does not
tags = ["restricted"]             # warehouse tags that mark a column sensitive, beside the built-in ones
k = 10                            # distinct keys each group of an aggregate must hold (default 10)

[usage]                           # column usage from query history; off by default
enabled = true
days = 90
exclude_users = ["DBT_SERVICE"]

[categories]                      # the values of low-cardinality text columns; nothing is read unless columns lists it
columns = ["orders.status", "customers.segment", "orders.*_type"]  # patterns, relation.column; trusted projects only; a bare "*" warns
max_values = 20                   # the most distinct values a category column may have
max_rows = 100000                 # rows read of each table
seconds = 30                      # time the whole build is given for these reads (at most 86400)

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

## dbt Vars

`[dbt] vars` sets dbt vars for every build, as `dbt build --vars` does: what `var()` gives in the models Konstruct renders itself, in the macros they call (a package's too) and in the templates of sources and `enabled` settings, and so which models a var enables. dbt's order holds: `--vars` on the command line (`build`, `review`, `gate`) goes over `[dbt] vars`, name by name, and both go over the vars in `dbt_project.yml`, including a block under the project's name, and then a `var()` call's default. Values are TOML values, read as data; a date is given as its text. A value that is a template (`{{ ... }}` or `{% ... %}`) is dbt's to render, so Konstruct's sandbox does not know it, as for such a value in `dbt_project.yml`: neither its text nor the var's default stands in for it, and a model whose `enabled` reads it is kept, with a warning. `[dbt] vars` and `--vars` are each at most 64 KiB written as JSON, 10,000 values and 32 levels deep, and an integer beyond 64 bits, NaN or infinity is an error, since graph.json records the vars as JSON. A project whose `target/manifest.json` Konstruct reads is read as dbt compiled it, and dbt decides which models the vars enable when it writes the manifest. When Konstruct runs dbt it passes the vars on and, as soon as dbt succeeds, records them with the manifest's `invocation_id`, which is new for every run of dbt, in your user cache directory (`$XDG_CACHE_HOME/konstruct/dbt-vars`, otherwise `~/.cache`, `~/Library/Caches` or `%LOCALAPPDATA%`), by the manifest's path. The record is the manifest's, whatever `--out` a build writes to, and is never in the repository; one that is a link or that someone else can write is not read. A manifest made with other vars than the build's, or one Konstruct did not make (dbt run by hand writes a new `invocation_id`) while the build has vars, is stale, so dbt runs again with the build's vars (once the project is trusted). In CI (`CI` or `GITHUB_ACTIONS` set) there is no cache, so a manifest is read as made with no vars, and a build with vars runs dbt every time. Where dbt does not run (`--no-dbt`, an untrusted project, dbt not on `PATH`), the build warns that the manifest was not made with these vars: the models it enables and their compiled SQL follow the vars dbt was run with, so run dbt with the same vars yourself. As with one `dbt build --vars`, the vars a build reads its own dbt projects with (`[dbt] vars` with `--vars` over them) reach the dbt projects of every repository in `repositories` too, over that repository's own `[dbt] vars`. graph.json records the vars given with `--vars` (`meta.dbt_vars`), and `review`, `timeline` and the base `gate` builds read each commit with that commit's own `[dbt] vars` with those over them, as the build read the working tree's; `diff`, and the gate's comparison of a model's SQL, read both sides of a model with the working tree's `[dbt] vars`, as they read both with its `dbt_project.yml`. So a change made only to `[dbt] vars`, or to the vars in `dbt_project.yml`, is not seen by `diff`, and the gate can pass it. An untrusted project's `[dbt] vars` are still read for the models Konstruct renders itself. Since dbt renders `profiles.yml` with the vars it is given, so a var can choose a connection's host or user, `[dbt] vars` are part of what `konstruct trust` records, and Konstruct passes them to dbt only in a trusted project, as for running dbt at all. dbt renders the text of a var as Jinja, so an `env_var()` in a value of `[dbt] vars` or `--vars` reads the environment when dbt runs; `konstruct trust` lists those `[dbt] vars` read among the environment variables it prints. `--vars` is your own, as dbt's own option is: a trusted project passes it to dbt without another `konstruct trust`, so give it only values you would give `dbt build --vars` in that project.

## Trusting a Project's Connections

A repository's own `konstruct.toml` and `profiles.yml` can name a warehouse, read environment variables into its connection, and point Konstruct at paths outside the project, and running dbt runs the repository's macros and SQL. Konstruct uses those settings, and runs dbt, only once you trust the project:

```bash
konstruct trust             # after reviewing konstruct.toml and profiles.yml
konstruct trust --revoke    # stop trusting them
```

`konstruct trust` records a SHA-256 of the settings that carry connections and paths: the `[[warehouse]]` and `[usage]` tables in `konstruct.toml` (or `[tool.konstruct]`), `fetch_packages` and `package_hosts` under `[dbt]`, which choose what a build fetches and from where, `vars` under `[dbt]`, which dbt renders `profiles.yml` with, `columns` under `[categories]`, which choose the columns whose values are copied into the graph, each path setting that leads outside the project together with where it leads, each dbt project's `macro-paths` above the folder built together with where each leads, every `profiles.yml` in the repository that a dbt project reads, and the same for each repository listed in `repositories`. The path settings are `out_dir`, `repositories`, `[dbt] projects`, `[airflow] dags`, and `paths` under `[dagster]`, `[spark]`, `[looker]`, `[powerbi]`, `[adf]`, `[ssis]`, `[definitions]`, `[glossary]`, `[vocabularies]`, `[ossie]` and `[sql]`; a path leads where its symbolic links resolve, and a `[sql]` glob is judged by its part before the first wildcard. It prints the files it covers, the environment variables they read, the macro paths above the folder built that it lets the build read, with where each leads, and the dbt projects it lets Konstruct run dbt in. The record is kept outside the repository, in `$XDG_CONFIG_HOME/konstruct/trusted.json`; without `XDG_CONFIG_HOME`, in `~/.config/konstruct/` (`~/Library/Application Support/konstruct/` on macOS, `%APPDATA%\konstruct\` on Windows). A change to any of those settings no longer matches the record, so the project is untrusted again until you review it and run `konstruct trust` once more. Other settings, such as `exclude`, and paths inside the project can change freely. `konstruct status` shows whether the project is trusted.

The record does not cover the dbt project's models, macros and hooks. Trusting a project lets Konstruct run `dbt docs generate` in it, which runs the repository's Jinja and SQL with your environment and your profile's credentials, now and after any later change to that code. Trust a project only when you would run dbt in it yourself.

Until the project is trusted:

| Setting | What Konstruct does |
|---------|---------------------|
| A warehouse in `konstruct.toml` or in the repository's `profiles.yml` | Skips it without reading the environment variables it names, and warns once per build: ``the project is not trusted; run `konstruct trust` after reviewing it``, naming what it skipped. The build still succeeds from the files. A DuckDB file inside the project is read |
| A DuckDB `path` outside the project, or one that reads the environment | Skips it, with the same warning |
| Running dbt | Never runs dbt, whatever the profile names. The build reads the `target/manifest.json` already there, even when it is older than the models, and without one warns that dbt was not run and leaves that dbt project out of the graph. Run `dbt docs generate` yourself, or trust the project |
| A path setting that leads outside the project | Stops with an error that names the setting. `--out` sets the output directory instead |
| A `konstruct-out` that is a symbolic link leading outside the project | Stops with an error. `--out` sets the output directory instead |
| A file found in an input directory, discovered or configured, that leads outside the project through a symbolic link, including dbt artefacts, macros and Airflow SQL templates | Does not read it, and warns once for each directory that holds such links |
| A dbt project's `macro-paths` entry above the folder built, in the git repository that holds it | Does not read it, warns for each, and names it in the warning about what it skipped |
| `[usage] enabled = true` | Does not read query history, with the same warning as for a warehouse |
| `konstruct verify` without `--warehouse` | Uses only a DuckDB file or Postgres database that the last build read and that the configuration still allows under the trust recorded now |

Each file Konstruct writes in the output directory replaces what is there, trusted or not, so a symbolic link committed in `konstruct-out` is replaced rather than followed. A DuckDB file that discovery finds in the project is never covered by the record, so it is read only when it is inside the project, trusted or not; a symbolic link that leads outside is skipped with a warning. To read such a file, name it under `[[warehouse]]` and trust the project.

Your own settings are always trusted: `~/.dbt/profiles.yml`, a `profiles.yml` in a `DBT_PROFILES_DIR` outside the project (a relative `DBT_PROFILES_DIR` is read from the dbt project's directory, as dbt reads it), and options given on the command line or to `Project.build`. They connect to warehouses in an untrusted project, but do not make Konstruct run dbt there. The project's own `profiles.yml`, and one in a `DBT_PROFILES_DIR` inside the repository (as named, or where its links lead), is read only when it is a regular file of the repository: a symbolic link in its place is not followed, so a repository cannot have a file elsewhere on the machine read.

In CI on a branch whose content is already trusted, such as the default branch after review, `KONSTRUCT_TRUST_CONFIG=1` or `--trust-config` trusts the project without a record. Never set either for a pull request from a fork, or for any branch whose `konstruct.toml` and `profiles.yml` have not been reviewed: the change under review would choose the connections and the environment variables sent to them. To read a warehouse for pull requests, have the workflow write the profile outside the checkout and point `DBT_PROFILES_DIR` at it; that profile is trusted without trusting the repository.

## Environment

| Variable | Effect |
|----------|--------|
| `KONSTRUCT_LOCALE` | The language `graph.html` opens in when the reader has not chosen one, such as `de` or `pt-BR` (see [the viewer](../guide/viewer.md)) |
| `KONSTRUCT_NO_PLUGINS` | `1` runs no plugin, whatever `[plugins] enabled` says, as `--no-plugins` does (see [Writing a Plugin](../guide/plugins.md)) |
| `KONSTRUCT_TRUST_CONFIG` | `1` trusts every project, as `--trust-config` does (see [Trusting a Project's Connections](#trusting-a-projects-connections)) |
| `XDG_CONFIG_HOME` | Where `konstruct trust` keeps its record, in `konstruct/trusted.json` |
| `KONSTRUCT_WORKERS` | How many worker processes analyse dbt models in a build: by default one per CPU, up to eight; `1` analyses them in the build's own process |

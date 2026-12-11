# Column usage from query history

The graph records what depends on what. Query history adds what people read. With usage on,
Konstruct reads the warehouse's query history and counts the queries and distinct users that read
each column over a window. It reads metadata only, once a day, and sends nothing anywhere.

The counts appear as:

- a usage score on each column, 0 to 100 on a log scale;
- a "Most queried columns" table in `REPORT.md`;
- a line in `describe`;
- a tag in `graph.html`.

## Turn it on

```toml
[usage]
enabled = true                  # off by default
days = 90
exclude_users = ["DBT_SERVICE"] # leave out pipeline and orchestrator accounts
# objects = "base"              # Snowflake: count the underlying tables' columns
```

| Setting | What it sets |
|---------|--------------|
| `enabled` | Read query history in each build. Off by default |
| `days` | The window of history read, in days |
| `exclude_users` | Users left out, such as pipeline and orchestrator accounts |
| `objects` | Snowflake only: `"base"` counts the columns of the underlying tables, where by default the objects the queries named are counted |

`[usage]` carries connections, so it is used only once the project is trusted (see
[Trusting a Project's Connections](../reference/configuration.md#trusting-a-projects-connections)).

## What each warehouse gives

| Warehouse | Source | Columns from | History | Access needed |
|-----------|--------|--------------|---------|---------------|
| Snowflake | [`SNOWFLAKE.ACCOUNT_USAGE.ACCESS_HISTORY`](https://docs.snowflake.com/en/sql-reference/account-usage/access_history) | The columns recorded for each object the query named (`DIRECT_OBJECTS_ACCESSED`), or, with `objects = "base"`, the underlying tables' columns, including those used only in filters and joins | 365 days; up to 3 hours behind; Enterprise Edition or higher | The `SNOWFLAKE.GOVERNANCE_VIEWER` database role, or `IMPORTED PRIVILEGES` on the SNOWFLAKE database ([access](https://docs.snowflake.com/en/sql-reference/account-usage)) |
| BigQuery | [`region-REGION.INFORMATION_SCHEMA.JOBS`](https://cloud.google.com/bigquery/docs/information-schema-jobs) | The view records tables and no columns, so Konstruct parses each distinct query text with its own SQL analysis. It counts the sources of the output columns and the columns used in joins, filters and grouping | 180 days | `bigquery.jobs.listAll` on the project (BigQuery Resource Viewer) |
| Databricks | [`system.access.column_lineage`](https://docs.databricks.com/aws/en/admin/system-tables/lineage) | Every column a query read, including reads with no target table | 395 days | `USE CATALOG` on `system`, `USE SCHEMA` and `SELECT` on `system.access` ([system tables](https://docs.databricks.com/aws/en/admin/system-tables/)) |

- Without the access, the build carries on and warns `cannot read query history`, with the
  warehouse's message.
- BigQuery takes the region from the warehouse's `location` (default `us`).

## Shadow metrics

A shadow metric is a query that computes a measure differently from its definition, by leaving out
a required filter or computing it another way. `konstruct check-sql --history` finds them: it reads
the texts of the queries people ran and checks each one as `konstruct check-sql` checks a single
query (see [Checking SQL against the project](check-sql.md)).

```bash
konstruct check-sql --history --days 30 --pseudonymise
```

The result groups shadow metrics by measure and difference, approved measures first. Each group
shows:

- how many distinct queries, runs and people compute the measure that way;
- the fix;
- the query run most often, as an example.

It also counts how often each term is read through its own columns.

| Option | What it does |
|--------|--------------|
| `--days N` | The days of history read. Default: `[usage] days` |
| `-n/--limit N` | The most distinct query texts read, those run most often first. Default: 5,000 |
| `--pseudonymise` | Counts people without naming them, and leaves the literals out of the example queries |
| `--strict` | Exit 1 when a shadow metric computes an approved term |

| Warehouse | Query texts from |
|-----------|------------------|
| Snowflake | `SNOWFLAKE.ACCOUNT_USAGE.QUERY_HISTORY`: successful `SELECT` queries |
| BigQuery | `region-REGION.INFORMATION_SCHEMA.JOBS`: query jobs that finished without an error |
| Databricks | `system.query.history`: finished `SELECT` statements |

### Details

- `[usage] enabled` is not needed. The users `[usage] exclude_users` names are left out.
- It reads history metadata only, over the project's own warehouse connections, so the project must
  be trusted (`konstruct trust`).
- Databricks shows `<REDACTED>` in place of a statement's text to anyone but account admins and
  members of the account-level `databricks_pii_access` group. Those runs are counted and reported,
  and not checked.
- `--pseudonymise` names each person by a pseudonym made with a new random key for each run, so two
  reports cannot be matched. It leaves the literals out of the example queries because a literal can
  identify a customer or a person.
- The `check_history` MCP tool always does both, as `--pseudonymise` does.

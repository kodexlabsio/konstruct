# Airflow and Dagster

Konstruct reads Airflow DAG files and Dagster definition files as Python syntax trees and never
imports or runs them. Each DAG or job becomes a `dag` node and each task an ordered `task`, tied to
the tables and dbt models it reads and writes, so `impact` and `trace` show which pipeline step
moves each column.

| Setting | What it sets |
|---------|--------------|
| `[airflow] dags` | The DAG files or folders. Default: Python files that look like DAGs |
| `[dagster] paths` | The Dagster definition files or folders |
| `default_catalog`, `default_schema` | The catalogue and schema of unqualified tables in Airflow and SQL files |

## Airflow

### DAGs and task order

Konstruct finds DAGs written in any of these forms:

- `with DAG(...)`, and a DAG assigned to a name;
- `@dag`, with TaskFlow tasks;
- TaskGroups.

Task order comes from `>>`, `<<`, `chain` and `cross_downstream`.

### What each task gives

- **dbt commands** run by a BashOperator, `@task.bash`, Cosmos or a dbt operator, resolved to models
  with dbt's selection syntax.
- **SQL**, written inline or read from files, analysed for column lineage.
- **Target and source tables** the task names.
- **Inlet and outlet assets.**

A table an Airflow task writes is the same node as the dbt model, warehouse table or Iceberg table of
the same name, so a column's lineage runs through the task.

## Dagster

### Assets

- `@asset`, `@multi_asset` and `@dbt_assets` (with its dbt selection).
- Asset keys and key prefixes.
- Dependencies from parameters, `ins=` and `deps=`.
- Groups, asset jobs with their selections, and schedules.
- An asset's data is the dbt model, warehouse table or SQL target of the same name.
- SQL an asset runs gets column lineage.

### Op-based jobs

- `@op`, `@graph` and `@job`, with nested graphs, `.alias()`, fan-in, `.map()` and `.collect()`,
  and `graph.to_job()`.
- One task for each op invocation, named by its Dagster handle.
- Column lineage from each op's SQL, and dbt runs from `dbt.cli([...])`.

### Schedules and sensors

- `@schedule`.
- Sensors: `@sensor`, `@asset_sensor`, `@multi_asset_sensor`, `@run_status_sensor` and
  `@run_failure_sensor`.
- An asset sensor orders its job after the asset.
- A success sensor orders its job after the job it monitors.

# Reading your data stack

Konstruct builds its graph from what your data stack already holds: dbt projects, SQL, orchestrator
code, ETL pipelines, dashboards, warehouse metadata and query history. These pages say what it reads
from each tool, what that becomes in the graph, and where its reading stops.

Start with the overview, then open the page for each tool you use.

- [Inputs and how lineage works](inputs.md): every input in one table, a short section on each, the
  loaders Konstruct recognises in the warehouse, and how column lineage is worked out.
- [Reading dbt projects](inputs-dbt.md): what Konstruct reads with and without dbt's artefacts, how it
  renders models and macros, fetches packages and treats disabled models and vars.
- [The SQL dialect](inputs-dialect.md): how the dialect SQL is read in is chosen, and how to set it.
- [Airflow and Dagster](inputs-orchestrators.md): DAGs, assets, ops, jobs, schedules and sensors.
- [Spark and Databricks](inputs-spark.md): PySpark files, notebooks, Delta Live Tables pipelines and
  asset bundles.
- [Looker and Power BI](inputs-bi.md): LookML views and TMDL semantic models as exposures of
  warehouse columns.
- [Azure Data Factory, Synapse and Fabric](data-factory.md): pipelines, Copy activities and Mapping
  Data Flows.
- [SSIS](ssis.md): packages, data flows and Execute SQL Tasks.
- [Alteryx](alteryx.md): workflows, analytic apps and macros.
- [Informatica PowerCenter](informatica.md): mappings, sessions and workflows from repository
  exports.
- [Loader files and lineage](inputs-loaders.md): ingestion tools' configuration files, and Fivetran's
  and dlt's lineage tables.
- [Column usage from query history](usage.md): which columns people query, and queries that compute
  a measure differently from its definition.
- [Konstruct on public dbt projects](public-projects.md): what a build, `konstruct conflicts` and
  `konstruct review` find in public dbt projects.

```{toctree}
:maxdepth: 1

inputs
inputs-dbt
inputs-dialect
inputs-orchestrators
inputs-spark
inputs-bi
data-factory
ssis
alteryx
informatica
inputs-loaders
usage
public-projects
```

# Apache Ossie models

[Apache Ossie](https://ossie.apache.org/) (formerly the Open Semantic Interchange) is a YAML format
for semantic models: datasets over physical tables, their fields, the relationships between them and
the metrics computed over them. Konstruct reads Ossie models as an input and writes its
[ontology](ontology.md) as one. The model it writes adds what the format leaves out: where each
metric comes from, who owns it and whether its lineage is verified.

To check an Ossie model, a Snowflake semantic view or a Databricks metric view against what the code
computes, use [`konstruct conform`](conform.md).

## Read a model

Every `*.ossie.yaml` or `*.ossie.yml` file in the repository is read on each build. To read only
some files or directories, list them:

```toml
[ossie]
paths = ["semantic/"]
```

Both the released 0.1.1 shape, with models in a `semantic_model` list, and the 0.2.0 draft, with one
model at the root, are read.

### What each part becomes

| Ossie | In Konstruct |
|-------|--------------|
| Dataset | The relation its `source` names, such as `main.orders` |
| Field | The source columns its expression reads |
| Metric | A business term of kind `measure`, with its description, its `ai_context` synonyms and its own expression |
| Primary key | The key of an entity, so the dataset's relation holds one row per instance |
| Relationship | A relationship between the entities of the two datasets, from `from` to `to`, on one field each |

- The source columns a metric reads through its fields are its inputs. `define` and `describe` do
  not list the metric as defining them, and `conflicts` does not compare them.
- A metric whose expression does not resolve is left out.
- A primary key of several fields is not an entity key, as no one field is unique.
- A metric with the same name as a term in `definitions.yml` keeps the definition from
  `definitions.yml`.

### Expressions

An expression is read from the first of these that it has:

1. `sql`;
2. its `OSSIE_SQL_2026` or `ANSI_SQL` dialect;
3. a SQL dialect Konstruct knows (Snowflake, Databricks, BigQuery, Trino, ClickHouse, Postgres,
   Redshift), read in that dialect.

### Problems in a model

Each of these is a build warning, so `konstruct build --strict` fails on it:

- a dataset whose source does not exist;
- a field with no expression Konstruct can read, or that reads a column its source does not have;
- a metric that names a field the model does not declare;
- a metric defined twice in one model (the first is kept);
- a model-scoped metric that names a field without its dataset. The specification requires
  `dataset.field`, as in `SUM(sales.amount)`, even when only one dataset has the field;
- a relationship that does not resolve, has unequal `from_columns` and `to_columns`, or joins on
  several fields.

## Write a model

```bash
konstruct export ossie -o semantic.ossie.yaml
```

The export is one 0.2.0.dev0 model of the whole ontology, so it does not take `--select`. When every
dataset and metric exported comes from one Ossie model, the document keeps that model's name and
description. Otherwise it is named after the project.

When the ontology has no entities or measures, or every measure is left out, there is nothing to
export: the command writes nothing, says why, and exits with status 1.

### Datasets

- **A dataset read from an Ossie model** is written back as authored: its name, source, fields and
  every other property. A field is added after them for any other column of its relation that a
  rewritten metric or relationship reads.
- When two models read the same relation, or give the same dataset name to two relations, the first
  file read, by path, is the one written back.
- **Every other relation** that holds an entity, is joined by a relationship or is a source of a
  measure becomes a dataset, with:
  - its fields, with their data types and descriptions;
  - as its primary key, the key of the entity it holds, when a test, primary key or identifier field
    shows it unique. Of the entities keyed in it, this is the one named for the relation;
  - the other entities' unique keys, as `unique_keys`;
  - the entity's name, in a `KONSTRUCT` custom extension, since Ossie has no entities of its own.
- Field data types map to Ossie's logical types. A type outside them, such as a struct, array, JSON
  or interval, is `Opaque`, with the physical type in a `KONSTRUCT` custom extension.
- Two relations with the same name, such as `raw.orders` and `main.orders`, become two datasets. The
  second is named after its full relation (`raw_orders`).

### Relationships

- A relationship read from an Ossie model is written as authored when its two datasets are written
  back from that model and it names only their fields. This includes a relationship of a dataset to
  itself and one on several fields.
- The other relationships between entities whose key is known to be unique are written too (the
  ontology gives them a cardinality). Ossie's `to_columns` are a key, so a relationship without one
  is left out.
- A relationship read from an Ossie model keeps its name.

### Metrics

Each aggregate measure becomes a metric.

- **Written as authored.** A metric read from an Ossie model whose datasets are all written back
  under their own names from that same model keeps its name (made an Ossie identifier when it is not
  one), expression and dialects, data type and other properties. Konstruct's custom extension is
  added. An `ai_context` written as a string stays one.
- **Rewritten.** Any other metric's expression is its formula composed down to its source datasets.
  For a metric read from an Ossie model, it is the metric's own expression, with each field it names
  replaced by the field's expression over source columns.
- **Scope.** A metric that was scoped to a dataset, such as `COUNT(*)` on `emp`, is written under that
  dataset's `metrics`. The rest are model-scoped.
- **Dialects.** The expression's `sql` is ANSI SQL. When the warehouse's dialect has an Ossie name
  (Snowflake, Databricks, BigQuery, Trino, ClickHouse, Postgres, Redshift), the same expression in
  that dialect is under `dialects`. A metric read from Ossie as portable SQL keeps only its portable
  form, since translating it could change its meaning.
- **What Konstruct adds.** Each metric has the term's definition as its description, its synonyms and
  grain in `ai_context`, and a `KONSTRUCT` custom extension holding its status, owner, approval date,
  entity, and each bound column with its formula, sources, verified lineage edges and usage score.
- Names are made Ossie identifiers and kept distinct, so two metrics or relationships never share
  one.

### Measures left out

Each measure left out is reported on standard error with the reason. A measure is left out when:

- its formula does not reach source columns;
- it is a per-row or window formula, since an Ossie metric aggregates;
- its composed formula would count other rows than the measure does: it aggregates an aggregate,
  combines the rows of a `UNION ALL`, or its way down passes a filter, a set operation or a join that
  drops or repeats rows (see [Exporting](exporting.md)). It is kept when another column bound to it
  passes none of these;
- it is a metric of dbt's semantic layer, which dbt's own tools write out.

## Round trips

A model that Konstruct reads and writes back keeps what it authored, except as
[Write a model](#write-a-model) describes.

Ossie's portability ladder (`compliance/portability` in the Ossie repository) has four rungs, M0 to
M3: one `SUM` metric, a calculated field, the core aggregates and a filtered aggregate. On it:

- every field and metric of the qualified fixtures comes back with the dialect tag it was authored
  in (`ANSI_SQL` or `OSSIE_SQL_2026`) and the same expression;
- the datasets come back unchanged;
- the ladder's bare variants write model-scoped metrics without their dataset, such as
  `SUM(amount)`, which the specification does not allow. Each is a build warning and is left out,
  while the datasets and fields are written back.

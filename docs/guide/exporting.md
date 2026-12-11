# Exporting

`konstruct export` writes the lineage, or the ontology, in the formats other tools read: lineage
catalogues, diagrams, spreadsheets, semantic layers, knowledge graphs and data contract tools.

```bash
konstruct export openlineage -o lineage.jsonl --namespace duckdb://analytics
konstruct export mermaid -s orders.amount --columns > docs/orders-amount.mmd
```

## Formats

The lineage formats:

| Format | What it writes | Use |
|--------|----------------|-----|
| `openlineage` | One OpenLineage `JobEvent` per built table, as JSON lines (see [OpenLineage](#openlineage)) | Load into Marquez, DataHub, OpenMetadata or any OpenLineage consumer |
| `mermaid` | A `flowchart` of tables, models and tasks, or of columns with `--columns` | Documentation and pull requests; GitHub renders it inline |
| `dot` | A Graphviz graph, with column ports under `--columns` | Large static diagrams |
| `csv` | One row per column edge: relation, column, upstream relation and column, transform, verification and expression | Spreadsheets, or a lineage table in the warehouse |

The ontology formats:

| Format | What it writes | Use |
|--------|----------------|-----|
| `ossie` | The [ontology](ontology.md) as an Apache Ossie semantic model: datasets, relationships, and each measure as a metric with its composed formula and a `KONSTRUCT` extension for status, owner and verification (see [Apache Ossie models](ossie.md)) | Semantic layers and BI tools that read Ossie |
| `owl` | The ontology as OWL 2 in Turtle (see [OWL and Turtle](#owl-and-turtle)) | Knowledge graphs, ontology editors and platforms that import RDF |
| `semantic-view` | The ontology as one Snowflake `CREATE OR REPLACE SEMANTIC VIEW` statement (see [Snowflake semantic view](#snowflake-semantic-view)) | Snowflake semantic views and Cortex Analyst |
| `metric-view` | The ontology as Databricks metric views, one `CREATE OR REPLACE VIEW ... WITH METRICS` statement per table (see [Databricks metric views](#databricks-metric-views)) | Unity Catalog metric views |
| `odcs` | The ontology as ODCS 3.2 data contracts, one YAML document per model (see [Data contracts](#data-contracts)) | Data contract tools and catalogues that read ODCS |

A [plugin](plugins.md#an-export-format) the project enables can add a format, which
`konstruct export <format>` writes as it does these.

## Options

| Option | Effect |
|--------|--------|
| `-o FILE` | Write to this file; by default, standard output |
| `-s NAME` | Only the lineage of one table or column (not for the ontology formats) |
| `--columns` | Draw columns (`mermaid` and `dot`) |
| `--namespace` | The OpenLineage namespace, or the OWL ontology's IRI |

## OpenLineage

Each event holds:

- the job's inputs and outputs, the outputs with schema and column lineage facets;
- each column's input fields, with `DIRECT` transformations (`IDENTITY`, `TRANSFORMATION` or
  `AGGREGATION`, with the expression);
- the columns used in joins, filters and grouping, as dataset-wide `INDIRECT` dependencies (`JOIN`,
  `FILTER`, `GROUP_BY`).

Every event, with its column lineage and schema facets, follows the OpenLineage 2-0-2 JSON schemas.

## The ontology for each platform

`ossie`, `owl`, `semantic-view` and `metric-view` write the same [ontology](ontology.md), derived
from the code and `definitions.yml`, each in its own platform's format.

```text
konstruct export owl -o shop.ttl --namespace https://example.com/shop
konstruct export semantic-view -o semantic_view.sql
konstruct export metric-view -o metric_views.sql
```

- They carry the same entities. Each relation that holds an entity is a dataset, a logical table or
  a metric view keyed by the entity's key. In OWL the entity is a class.
- A project with no `definitions.yml` exports the entities and relationships Konstruct derives from
  keys, tests and joins, and the entities and measures of any [ontology pack](ontology-packs.md) it
  matches.
- Nothing is invented: a description, synonym, grain or filter is written only when the ontology
  holds it.
- Each export takes the whole ontology, so `--select` does not apply.
- An ontology with no entities or measures, or whose every measure is left out, exports nothing,
  says why, and exits with status 1.
- The `owl`, `semantic-view` and `metric-view` files open with comments that list what each leaves
  out and why. The `ossie` export names each measure it leaves out on standard error (see
  [Apache Ossie models](ossie.md)).

### Measures that count other rows

A measure's composed formula is only right when the queries on the way count the same rows as the
measure. When they would count other rows, by what the graph records of them, the `ossie`,
`semantic-view` and `metric-view` exports leave the measure out, and `owl` writes it without its
formula.

Each relation on the way from the measure's column down to source columns is checked. These change
the rows:

- a `WHERE`, `HAVING`, `QUALIFY`, `LIMIT`, `OFFSET`, `DISTINCT`, sample (`TABLESAMPLE`,
  `USING SAMPLE`), anti join, `UNION` that removes duplicates, `INTERSECT` or `EXCEPT`;
- an inner or semi join whose `ON` does more than set a column of one relation equal to one of
  another (`ON TRUE`, `ON a.id = 2`, a filter beside a pair of keys);
- a table read with no such join condition, as a cross join reads it;
- a source that makes rows of its own anywhere in the relation's query: a table function
  (`generate_series`, `range`, a Snowflake `TABLE(FLATTEN(...))`), `VALUES`, `UNNEST`, `LATERAL`,
  `LATERAL VIEW`, a `PIVOT` or `UNPIVOT`, a CTE or subquery that reads no relation, or a
  set-returning function a `SELECT` selects (`unnest(items)`).

A join keeps the rows only when:

- the joined side's column is known to be unique (a `unique` test, a primary key or an identifier
  field), so that it matches at most one row;
- for an inner join, or an outer join that reads the measure's table only on its nullable side (or
  joins it through such a table), a `not_null` test and a `relationships` test on the foreign key,
  targeting the joined column, show that every row matches. A test with a `where` config,
  `severity: warn` or an `error_if` threshold that lets rows fail shows nothing;
- for a self join, both its columns are unique.

A join between two tables the measure reads is checked both ways.

Also left out:

- a measure that aggregates an aggregate (`AVG(SUM(...))`), as a formula composed across two grains
  does;
- a measure that combines the rows of a `UNION ALL`;
- a metric of dbt's semantic layer, which dbt's own tools write out with its filters;
- a measure whose SQL Konstruct could not analyse: its formula does not reach source columns.

Konstruct does not record the rows a recursive CTE adds, so a measure composed through one is not
left out for them. A measure is composed from another column bound to it when its first column's
way down changes the rows.

### OWL and Turtle

| Ontology | OWL |
|----------|-----|
| Entity | An `owl:Class`, labelled with its name (`rdfs:label`) and term (`skos:prefLabel`), with the term's definition (`skos:definition`), its key as `owl:hasKey` when a test, primary key or identifier field shows it to be unique, and the relations that hold it and the evidence for it as annotations |
| Property | An `owl:DatatypeProperty` for each column of the entity's relations, with the class as its domain, a range from the OWL 2 datatype map when every column of that name has the same known type, its description, and the columns it is read from |
| Relationship | An `owl:ObjectProperty` from one class to the other: functional when many-to-one, and inverse functional as well when one-to-one, with the joining columns, whether a test vouches for it, and its evidence |
| Measure | A named individual with its definition, synonyms (`skos:altLabel`), formula composed to source columns, grain, unit, currency, filters, status, owner, approval date and columns. Its entity's class names it with `konstruct:measure` |
| Broader term | `rdfs:subClassOf`, when both terms are entities |

IRIs are stable:

- Each name is under the ontology's IRI, which is `urn:konstruct:<project>` unless `--namespace`
  gives another. `--namespace` must be an absolute IRI.
- An entity or measure whose term was read from a [SKOS or OWL vocabulary](definitions.md) keeps
  that concept's IRI.
- Konstruct's annotation properties are declared in the file under
  `https://kodexlabsio.github.io/konstruct/vocabulary#`.

Left out of the file:

- the columns of relations that hold no entity, which appear only in formulas;
- a key not known to be unique, such as one only a term names;
- the range of a date or time property, as the OWL 2 datatype map has no date or time;
- the ontology's rules and violations (`konstruct ontology` lists them);
- a broader term that is not an entity.

Konstruct reads the file back as a vocabulary, each class an entity term.

### Snowflake semantic view

| Ontology | Semantic view |
|----------|---------------|
| Relation holding an entity, or read by a measure | A logical table under `TABLES`, with the entity's name and term as `WITH SYNONYMS` and the relation's description as `COMMENT` (see keys below) |
| Column | A dimension under `DIMENSIONS`, with its description |
| Relationship to a primary key or unique key | `RELATIONSHIPS`: `orders (customer_id) REFERENCES customers (customer_id)` |
| Aggregate measure that reads one table | A metric of that table under `METRICS`, its formula composed to source columns in Snowflake SQL, the term's name and synonyms as `WITH SYNONYMS`, and a `COMMENT` with its definition, grain, required filters and unit |

Keys:

- A relation that holds the keys of several entities holds the one named for it (`orders` holds
  *order*), as relationships read it.
- That entity's key is its `PRIMARY KEY` when a test, primary key or identifier field shows it to be
  unique. The other entities' unique keys are `UNIQUE`.

Names that differ only by case are kept apart, since unquoted Snowflake names are not case
sensitive, and a reserved word is quoted.

Left out:

- a key not known to be unique;
- a measure that is a per-row formula, whose formula does not reach source columns, that reads more
  than one table, or that [counts other rows](#measures-that-count-other-rows);
- a relationship whose key is not known to be unique, that refers to a column the target does not
  key, that joins a table to itself, or that would close a cycle, which Snowflake does not allow;
- facts, since Konstruct does not tell facts from dimensions;
- data types, owners, status and verification, which a semantic view has no place for.

### Databricks metric views

Each table above is the `source` of one metric view, `<table>_metrics`, written as YAML version 1.1
inside a `CREATE OR REPLACE VIEW ... WITH METRICS LANGUAGE YAML AS $$ ... $$` statement:

| Ontology | Metric view |
|----------|-------------|
| Relation | `source`, with its description as `comment` |
| Relationship to a primary key or unique key | A join under `joins` to each table the source refers to, `on` the joining columns, with `rely: at_most_one_match`. It is named after that table, or after the referring column (such as `billing_customer`) when the source refers to the table more than once. The tables a joined table refers to have views of their own and are not joined again |
| Column | A field under `fields`: each column of the source, as `source.<column>`, then each column of every joined table, named `<join>_<column>` |
| Aggregate measure that reads the source | A measure, its formula in Databricks SQL with each column as `source.<column>`, the term's name as `display_name`, up to ten synonyms, and a `comment` with its definition, grain, required filters and unit |

Names that differ only by case are kept apart, and keywords are quoted.

Left out:

- the same measures and relationships as the semantic view, apart from cycles, since a view joins
  only the tables its source refers to;
- a synonym or display name over 255 characters;
- a comment, synonym or display name that holds `$$`, which would end the statement;
- data types, owners, status and verification.

## Data contracts

`odcs` writes the ontology as [ODCS](https://github.com/bitol-io/open-data-contract-standard) 3.2
data contracts, and `konstruct contract check` tests a contract against the graph:

```text
konstruct export odcs -o contracts.yml
konstruct contract check contracts.yml
```

- The export writes one YAML document per model that holds an entity or a measure, in one stream
  (`---` between them).
- Each document starts with comments that say what it leaves out.
- Each contract has the status `draft`, and nothing in it claims to be enforced. Konstruct runs none
  of its quality rules, and says so in the file.

### What a contract holds

| Ontology | ODCS field |
|----------|-----------|
| Relation | A `schema` object: `name`, `physicalName`, `physicalType` (`table` or `view`), `description`, and the entity's name and term as `businessName` and `synonyms` |
| Column | A property: `physicalType` and `logicalType` from the column's type, `description`, `unique` and `primaryKey` where a test, key or `konstruct verify` shows the column unique, `required` where a `not_null` test says so |
| Measure column | `semanticType: measure` when its composed formula is an aggregate, with `transformLogic` (the formula composed down to source columns), `transformSourceObjects` and the term's name as a synonym |
| Relationship | A `foreignKey` under the object's `relationships`, with its cardinality and grade as `customProperties` |
| `unique`, `not_null` and `relationships` tests | `quality` rules for the tools that run them: `duplicateValues`, `nullValues` (ODCS's predefined metrics, `mustBe: 0`) and a `sql` rule that counts values with no match, each naming its test |
| Evidence | The object's `context.verifiedStatements` |

### Grades and verified statements

Every fact carries its grade, `verified`, `declared` or `inferred` (see [The ontology](ontology.md)),
in `customProperties` as `konstructGrade`.

A *verified statement* is written only where Konstruct holds evidence for it. It names the evidence
in `konstructEvidence` and its grade in `konstructGrade`:

| Statement | Evidence |
|-----------|----------|
| A column is unique, or never null | The id of the dbt `unique` or `not_null` test that requires it (`declared`), or the result of `konstruct verify`, which checked the data (`verified`) |
| A relationship holds | The dbt `relationships` test (`declared`), or `konstruct verify`'s check of every value (`verified`). Its cardinality is in a verified statement only when verify confirmed it; a one-to-one needs verify's own check of the referring column |
| A measure's lineage | Only when `konstruct verify` confirmed every lineage edge from the column down to source (`verified`). The statement says its lineage was confirmed, and gives the formula |

- A relationship read only from a join, an entity named only by a column's name, and a formula
  verify has not confirmed are written with their grade (`inferred`, or `declared` for a measure a
  person defined), and never as a statement.
- A key or uniqueness that `konstruct verify` found false is not written, and the file's comments
  say so.
- A dbt test is evidence that someone declared the claim, and says nothing of whether the data
  passes it. Run `konstruct verify` to check the data.

### Keys and required columns

- A key is written as `primaryKey` once for an object: the primary key the relation declares, else
  the unique key of the entity the relation is named for, else that of its first entity.
- Any other unique column is `unique`.
- A test with a `where` holds only for some rows, so it gives no `unique`, `primaryKey`, `required`
  or statement.
- Nulls that `konstruct verify` found remove `required` and the not-null statement.

### What is not written

- `servers`, `team`, `roles`, SLAs, `support`, `price`, `slaProperties` and `domain`, which the data
  stack does not hold.
- A relationship whose names cannot stand in an ODCS reference: one that does not start with a letter
  or underscore, or holds a character other than letters, digits, `_` and `-`. It is listed in the
  file's comments.
- A relation whose text holds a lone surrogate. It is named in the file's comments.

`--select` does not apply. An ontology with no entity or measure in a model exports nothing and exits
with status 1.

### Check a contract

`konstruct contract check FILE` reads a contract (one YAML document, or several) and tests the claims
the graph can answer, without reading the warehouse. Each finding is:

- **contradicted** when the graph holds the opposite;
- **unsupported** when nothing in the graph says so.

| Claim | Finding |
|-------|---------|
| A table, or a column of it | `missing-table`, `missing-column`: unsupported when the project has no such relation, contradicted when a relation has no such column (see [Names in a contract](#names-in-a-contract)) |
| `physicalType` or `logicalType` | `wrong-type`: contradicted when the type differs from the graph's (see [Types in a contract](#types-in-a-contract)) |
| `primaryKey: true`, `unique: true` | `key`, `unique`: contradicted when `konstruct verify` found the column repeated, unsupported when no test, primary key or verify result shows it unique. The properties with `primaryKey: true` of one object are one key, compared with the primary key the graph declares |
| `required: true` | `required`: contradicted when `konstruct verify` found nulls, unsupported when no `not_null` test, primary key or verify result says so. A supported `primaryKey` implies it |
| A `relationships` entry | `relationship`: contradicted only on evidence, when `konstruct verify` found the link false or the claimed target's values repeated. Unsupported when nothing shows it, when the graph has the referring column pointing elsewhere, or when the claimed target is not known to be unique. A dbt `relationships` test between relations that hold no entity is a link the check knows |
| `semanticType: measure` | `measure`: contradicted when the column's formula is not an aggregate, unsupported when nothing in the graph computes it |
| A claim in the wrong shape | `malformed`: contradicted, such as a property that is not a mapping, a flag that is not true or false, or a relationship without `from` and `to`. The contract must have `kind: DataContract` |

| Option or interface | Effect |
|---------------------|--------|
| `FILE` as `-` | Read standard input |
| `--strict` | Exit 1 when any finding remains |
| `--json` | Print the result as JSON |
| MCP `contract_check` | The same check for an agent |

The command exits 1 when a claim is contradicted.

Konstruct runs no quality rule: the rules are text for the tools that run them. `contract check`
lists each `sql` and predefined rule, at the object or a property, under "Quality rules, not run".
`konstruct verify` checks keys and relationships against the data, but does not run a contract's
rules. Konstruct's own export checks with no findings.

### Names in a contract

- A `physicalName`, of an object or a property, names the relation or column in place of `name`. It
  may be partly qualified (`main.customers`).
- A name qualified otherwise than the graph's is `table-qualifier`, unsupported, and the graph's
  relation is checked in its place. For example, `prod.db.main.customers` or
  `prod_db.main.customers` for `db.main.customers`, where the trailing schema and table match.
- Names are compared in Unicode normal form C, without the quote characters of a part.
- A relation whose text holds a lone surrogate is left out of the check and named in its notes.

### Types in a contract

Types are compared as the graph's dialect reads both:

- Snowflake's `NUMBER(38,0)` is `INTEGER`, `INT` and `BIGINT`; its `FLOAT` is `DOUBLE` and `REAL`;
  its `TIMESTAMP_NTZ` is `TIMESTAMP`; its `TEXT` is `VARCHAR`.
- BigQuery's `INT64` is every integer, and its `FLOAT64` is `FLOAT`.
- Databricks's `TIMESTAMP` is `TIMESTAMP_LTZ`.
- Elsewhere `INTEGER` and `BIGINT` differ, and `STRING` and `VARCHAR` do not.
- A nested type is compared with what it holds: `ARRAY<STRING>` is not `ARRAY<INT64>`, and `STRUCT`
  fields are compared by name and type.
- A precision, scale, length or element type given on one side only is no difference: `NUMERIC` is
  `NUMERIC(10,2)`, and `VARCHAR` is `VARCHAR(20)`. Given on both, it must be the same: `NUMERIC(12,2)`
  and `VARCHAR(50)` are not.
- A `number` may be claimed of an integer, and a decimal of scale zero is an integer.

# Business meaning

Lineage says where a number comes from. The pages in this section cover what the business means by
it: how to record definitions next to the code, the ontology Konstruct derives from the data stack,
and the checks that tell you when the code, your platforms' semantic layers or other teams disagree
about a number.

## The ideas this section uses

**Term.** A named business concept, such as *Customer* or *Customer lifetime value*. A term has a
name, any synonyms, and a kind: an entity, a measure, or neither. Terms come from
`definitions.yml`, glossary files, SKOS and OWL vocabularies, dbt's semantic layer, Apache Ossie
models and ontology packs.

**Definition.** The record of what a term means: its wording, and the facts that pin it down, such as
its owner, status, grain, unit and the filters every answer must apply. A definition with the status
`approved` is the business's agreed meaning.

**Binding.** The link from a term to the columns that hold it, written as `columns:` in
`definitions.yml`. A bound term travels with the lineage: `impact`, `describe` and `explain` show it
on its columns, and the build warns when a bound column disappears.

**Entity.** A kind of business object, such as a customer or an order, identified by a key column
such as `customer_id`. A relation keyed by it holds one row per instance.

**Measure.** A number computed about entities, such as lifetime value per customer, with a formula
over source columns. `konstruct metric` lists measures, and the metrics of dbt, Looker and Power BI,
as metrics.

**Relationship.** How two entities connect, such as an order belonging to a customer, with the
columns that join them and the cardinality (many-to-one, one-to-one).

**Ontology.** The entities, measures and relationships of the business, with the rules they must
keep. Konstruct derives it on every build, mostly from the code and tests, and writes it to
`ontology.yml`.

**Ontology pack.** A ready-made set of terms for a common source system, such as Stripe or
Salesforce. A pack binds by itself when that system's tables are in the warehouse.

**Confidence.** How far to trust a fact of the ontology: `verified` against the data, `declared` by a
person, or `inferred` from the code alone.

## Pages in this section

- [Business definitions](definitions.md): write terms in `definitions.yml`, and read them from
  glossary files, vocabularies and dbt's semantic layer.
- [The ontology](ontology.md): the entities, measures and relationships Konstruct derives, how far
  each is trusted, the rules it holds them to, and ontology packs.
- [Ontology pack list](ontology-packs.md): every pack Konstruct ships and what it holds.
- [Apache Ossie models](ossie.md): read semantic models in the Ossie format, and export the ontology
  as one.
- [Finding conflicting definitions](conflicts.md): find columns that compute the same number in
  different ways, and see how they differ.
- [Checking semantic layers](conform.md): check Snowflake semantic views, Databricks metric views and
  Ossie models against what the code computes.
- [Benchmarking a metric](benchmark.md): see how public dbt projects define the same metric, and how
  yours differs.
- [Redefining a term](redefine.md): change what a term means once, and rewrite and prove every place
  that computes it.

```{toctree}
:maxdepth: 1

definitions
ontology
ontology-packs
ossie
conflicts
conform
benchmark
redefine
```

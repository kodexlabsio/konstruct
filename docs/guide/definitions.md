# Business Definitions

Lineage says where a number comes from; it does not say what the business means by it. `definitions.yml` records that in the repository, next to the models, reviewed in pull requests like code:

```yaml
version: 1
terms:
  - name: Customer lifetime value
    kind: measure                 # entity, measure or term; inferred when left out
    synonyms: [lifetime value, LTV, CLV]
    definition: Total value of every payment a customer has made, in Australian dollars.
    owner: {name: Priya Shah, role: Head of Finance}
    status: approved              # draft, agreed, approved or retired
    approved: 2026-10-30
    grain: one row per customer
    columns: [customers.customer_lifetime_value, customer_ltv.lifetime_value]
    filters: ["orders.status <> 'returned'"]   # filters any answer must apply
    unit: currency
    currency: AUD
    related: [Order amount]
    broader: [Lifetime metric]    # the wider concepts it is a kind of
    exceptions: Refunds are not netted off.
    sensitivity: personal         # only for a term whose columns hold sensitive data
```

The build attaches each term to the columns it names, so the definition travels with the lineage:

```text
$ konstruct define lifetime value
Customer lifetime value  [approved, Priya Shah (Head of Finance), approved 2026-10-30]
  Total value of every payment a customer has made, across all orders and payment methods, in Australian dollars.
  also called: lifetime value, LTV, CLV
  grain: one row per customer
  unit: currency AUD
  exceptions: Refunds are not netted off; returned orders still count.
  related: Order amount, Customer
  defined in: definitions.yml:5
  columns:
    customer_ltv.lifetime_value  DOUBLE
    customers.customer_lifetime_value  DOUBLE
```

- **Agents get the agreed answer.** The `define` MCP tool returns the approved definition, owner, required filters and columns for a term or a column, and `query` puts definitions first, so an agent asked "what is our lifetime value?" starts from the wording the business approved.
- **Changes show what they touch.** `impact` lists the business terms a change reaches, so changing `stg_payments.amount` names *Customer lifetime value* and *Order amount*. `describe` shows the terms that define a column. graph.html searches terms by name and synonym and highlights their columns.
- **Definitions cannot drift silently.** The build warns, and fails under `--strict`, when a bound column or a column in a required filter no longer exists (naming the likely rename), when an approved term has no owner or approval date, when an agreed or approved term is bound to nothing, when two terms share a name or synonym, when a related or broader term is not defined, and when broader terms form a cycle. `REPORT.md` lists every term with its status, owner and columns.
- **Pull requests review them.** `konstruct diff` reports terms added, removed and changed field by field, and flags an approved term whose definition, grain, columns or filters changed while it stayed approved with the same date.

- **They mark sensitive data.** A term with a `sensitivity` marks the columns it binds as holding that kind of data, and the column lineage carries the mark to every column computed from them; `konstruct gate` fails a change that moves it into a model not marked to hold it, and `diff` reports a mark added or taken away. [Sensitive Data and Erasure](sensitivity.md)
- **They feed the ontology.** A term of kind `entity` names a business object, and a term of kind `measure` (or one bound to a computed column) is a measure, with each column's formula and verification in `ontology.yml`. The build warns when a measure's columns compute it differently. [The Ontology](ontology.md)

Konstruct reads every `definitions.yml` (or `.yaml`) in the repository; `[definitions] paths` in `konstruct.toml` pins the files. The example project has six terms in [`examples/jaffle_shop/definitions.yml`](https://github.com/kodexlabsio/konstruct/tree/main/examples/jaffle_shop/definitions.yml).

## dbt's Semantic Layer

A dbt project that declares metrics in its semantic layer (MetricFlow `semantic_models:` and `metrics:`) has already said what they mean, and Konstruct reads them from `target/manifest.json` (and, for a build of the project's files at a commit, as `konstruct diff`, `gate` and `timeline` make, from the commit's YAML, in the shape the manifest gives them, with its exposures, leaving out what dbt disables: an entry's `config: {enabled: false}`, or `+enabled: false` in the commit's dbt_project.yml under `metrics:`, `semantic-models:` or `exposures:`, by project and folder, with a template such as `{{ var('legacy', false) }}` rendered with the commit's vars) as business terms of that project, beside those of `definitions.yml`, with no definitions file to write. Each metric is a term, and so is each measure that no metric shares a name with and no simple metric gives unfiltered under another name:

- **Its name, label, description and type.** The label is the term's name and the metric's name a synonym, so `konstruct define revenue` finds a metric labelled *Revenue*; where two labels give one term (*Food Revenue* and *Food Revenue %*), the second is named by its metric's name, with its label a synonym.
- **Its formula**, composed to the columns of the dbt model its semantic model reads: a measure's `agg` over its `expr` (`SUM(orders.amount)`); a ratio as its numerator over its denominator, and a derived metric as its `expr` over its inputs, each input with its own filters and those the metric applies to it written into its aggregates (`SUM(CASE WHEN orders.status = 'completed' THEN orders.amount END)`). A measure whose `expr` names a column its semantic model's model does not have (written for another model, or for a column since renamed) has no formula, as no query of it could run: the build warns of it, `konstruct define` shows the columns it lacks, and it is the `definition` finding a build ends with. A ratio or a derived metric of inputs from more than one semantic model has no formula when an input counts rows without a column (`agg: sum` of `expr: 1`, or `count` of `*`), as a formula over columns cannot say whose rows it counts. A ratio divides as a double, as MetricFlow does: in a dialect that divides integers to an integer (Postgres, Redshift, Trino) its numerator is cast (`CAST(... AS DOUBLE PRECISION) / (...)`). A cumulative or conversion metric, a percentile, a semi-additive measure (one with a `non_additive_dimension`, such as a balance at the end of each period) and the metrics made of one, and a ratio or a derived metric with an input offset in time (last year's revenue) have no formula. Neither has a metric made of itself through the metrics it reads, nor one whose formula, composed, has more than 4,000 SQL nodes or nests more than 120 levels deep (a derived metric that reads its input twice, nested, doubles at each level); each is a build warning.
- **Its filters**: each `filter` of the metric, and of a simple metric's measure input, with `{{ Dimension('order__status') }}`, `{{ TimeDimension(...) }}` and `{{ Entity(...) }}` rendered to the column each names, through the semantic models' entities; `metric_time` is the measure's own `agg_time_dimension`, else its semantic model's. A filter on a dimension of another semantic model (`{{ Dimension('customer__tier') }}`) also gives the join to it through the entity both declare (`orders.customer_id = customers.customer_id`), which conflicts compare with the joins of a model. A filter renders in a sandbox that has those functions, `Metric` and Jinja's own, and nothing else: no macro of the project or of a package, none of dbt's context (`var`, `env_var`, `run_query`, `adapter`), and a name it does not define fails it. A filter that fails, names anything else, such as another metric, or renders to more than 4,000 characters, is kept as dbt writes it, is not checked, and is a build warning.
- **Its columns.** A sum, an average, a minimum, a maximum or a median of a column is held by that column, for a simple metric or a measure: `revenue` holds `orders.amount`. Every other column its formula or filters read is an input (`role: input`), so a count holds no column, and no other column of the model, nor any column elsewhere named like the metric, is bound. A semi-additive measure holds no column either. The column of a semantic model's primary or unique entity is marked `semantic_key`: one row of its model per value, never NULL, which check-sql reads as a unique key.
- **Its project and file**: the dbt project that declares it (`dbt_project`, the project's directory) and the YAML file. Where two dbt projects of one repository declare a metric of one name, each is a term of its own, with its project in its id (`term.revenue.east`).

These terms are declared by the project, not approved: they have no status, owner or approval date, `konstruct define` shows them as `declared in dbt semantic layer` with their formula, and graph.json marks each with `declared_in: dbt semantic layer` and what dbt declares of it (`dbt_metric`). A term of `definitions.yml`, a vocabulary or an Ossie model with the same name is the project's own definition and wins; the build warns that the metric's term was left out.

What reads business terms reads these:

- **Conflicts.** A metric that holds a column is compared, as a definition of its own, with every column of another relation of its own dbt project named like it that aggregates (a column with one value per row is what the metric adds up, at another grain): its formula composed through that column, with the filters on the column's route and the metric's own filters, written in its YAML file. A metric that sums a column which is already an aggregate only rolls it up, so that column's own formula is compared, and a column that adds up the column a metric sums at another grain (a daily or a monthly total) is the metric rolled up: a *grain* pair, listed with `--all`, unless a filter or a join it does not share tells them apart. A constant factor (`SUM(amount) * 100`), or rows of another source added by a `UNION`, is another number at any grain: a *measure* pair. A filter that only drops the rows where the column an aggregate reads is NULL (`grade_points IS NOT NULL` under `AVG(grade_points)`), which the aggregate skips anyway, and a `HAVING`, which keeps or drops whole groups, change no value, so neither tells a pair apart nor is named as its difference. A metric against a model's column that likely computes it another way (`confident`) leads the findings a build ends with, in one sentence of what the SQL of each shows, the metric by its name and file, then the column: an aggregation that differs (`the dbt metric 'Revenue' (models/metrics.yml) takes the SUM; monthly.revenue takes the MAX`), then an aggregate of another model's aggregate (an average of each course's average, against the metric's average of every enrollment), then the rows each keeps (`... keeps every row; snap_mrr.total_mrr_usd keeps only the rows where status = 'active'`). It says nothing of the numbers: its command, `konstruct verify --conflicts`, checks whether they differ on the data, and the finding says so once it has; any other metric pair is one of them only once `konstruct verify --conflicts` has shown the two disagree on the data (see [Conflicts on the Data](verify.md#conflicts-on-the-data)). The metric's columns are the ones its own project's models give, whatever another project's relations are called. A model that computes revenue without the metric's filter, or with another, is a conflict whose differences name both filters and their files (see [Finding Conflicting Definitions](conflicts.md)), and `konstruct gate` reports it when a change adds or alters either side.
- **check-sql.** A query output named for a metric (by name or label) is compared with the metric's formula, and needs its filters: `SUM(amount) AS revenue` without the metric's `status = 'completed'` is a `missing-filter`, and a formula that is not the same, by the identity test (`AVG(x)` is `SUM(x) / COUNT(x)`, `COUNT_IF(c)` is `SUM(CASE WHEN c THEN 1 ELSE 0 END)`), is `formula-differs`. A count of a column counts rows only where the column is known never to be NULL (a semantic model's primary or unique entity, a `not_null` test or an enforced primary key, or a column one of those copies): `COUNT(*)` against a metric's `COUNT(customer_id)` is a `formula-differs` note that they are the same unless `customer_id` is NULL. A metric whose measure counts or adds up only some rows with a `CASE` (a `count` of `case when status = 'completed' then order_id end`) needs that condition as it needs a filter: `COUNT(order_id) AS completed_orders` without it is a `missing-filter`, and the condition in the query's `WHERE` passes. A query that counts under a `CASE` of its own by another column (`case when amount > 0 ...`) chose its rows itself, perhaps the same rows, and is not held to the metric's condition; one by a column the metric's condition reads, as written or through the columns it is made of (`case when status = 'cancelled' ...`), is held to it. Likewise a count of distinct values against the metric's count of rows is a note that the two are the same where no two rows have one value; a count of rows against the metric's count of distinct values (each customer once) is a warning, as it counts a value again for each row that repeats it. Only the queries that read a relation of the metric's own dbt project are compared with it, and not the SQL of the model its semantic model reads (an output that model has, made of what that column is made of); a query of the rows the metric is made of, or a roll-up of another model's aggregates, needs its filters, and one that shares no source relation with the metric (a supplier's `lifetime_spend` beside a customer's) is another concept with the name, and is not compared. An aggregate of an aggregate, and a filter written into some of a formula's aggregates, are not compared, since the formulas alone do not show the grain or the rows. Both are warnings, since nothing approved the metric. A query that only reads the column a metric holds, for another question, needs none of its filters.
- **`konstruct explain`** lists the terms defined on a column, whether each holds the column or reads it, and where each comes from; **`konstruct metric`** lists each dbt metric once, as before.

## Vocabularies

A company that already keeps its vocabulary in SKOS or OWL can point Konstruct at it instead of writing it again:

```toml
[vocabularies]
paths = ["vocabulary/business.ttl"]   # Turtle, N-Triples or RDF/XML; needs konstruct[rdf]
```

Each named `skos:Concept` and `owl:Class` becomes a term: its name is its English `skos:prefLabel` or `rdfs:label` (any English variant, then an untagged label), its other labels are synonyms, its definition is its `skos:definition` or `rdfs:comment`, and its broader terms are the concepts it names with `skos:broader` or `rdfs:subClassOf`, or that name it with `skos:narrower`, in any of the files listed. An OWL class is an entity; an anonymous class, such as an `owl:unionOf`, is not a term. Where `definitions.yml` already has a term of that name or synonym, the vocabulary only fills in what it leaves out (synonyms, broader terms, a definition), so the project's own wording, owner, status and columns win, and a vocabulary label that is already another term's name is not added; the vocabulary's other terms are added as drafts, bound to no column until a `definitions.yml` term of the same name binds them. A term from a vocabulary is shown with its file and IRI. The build warns about a broader concept no file defines, two concepts with the same label, and a file with no named concepts. Nothing a vocabulary names is fetched, and an RDF/XML file that declares XML entities is not read.

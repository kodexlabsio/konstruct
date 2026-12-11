# Business definitions

Lineage says where a number comes from. A business definition says what the business means by it:
the wording, the owner, the grain, the filters every answer must apply and the columns that hold it.
Konstruct reads definitions from files in the repository and attaches each one to its columns, so
the meaning travels with the lineage and is reviewed in pull requests like code.

The words this page uses (term, definition, binding, entity, measure) are explained in
[Business meaning](meaning.md#the-ideas-this-section-uses).

## Write a definition

Add a `definitions.yml` beside the models:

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

Build, then look the term up by any of its names:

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

The example project has six terms in
[`examples/jaffle_shop/definitions.yml`](https://github.com/kodexlabsio/konstruct/tree/main/examples/jaffle_shop/definitions.yml).

### Fields of a term

| Field | Meaning |
|-------|---------|
| `name` | The term. Required |
| `definition` | What the term means, in words. Required |
| `kind` | `entity` (a business object), `measure` (a number computed about one) or `term` (neither). Inferred when left out (see [Naming entities and measures](ontology.md#naming-entities-and-measures)) |
| `synonyms` | Other names for the term. `define`, search and the viewer find the term by any of them |
| `owner` | Who answers for the term: a mapping with `name` and `role`, or a string such as `Priya Shah (Head of Finance)` |
| `status` | `draft` (the default), `agreed`, `approved` or `retired` |
| `approved` | The date the term was approved, such as `2026-10-30` |
| `grain` | What one row means, such as `one row per customer`. It links a measure to its entity |
| `columns` | The columns that hold the term, as `relation.column`. This is the term's binding |
| `filters` | Conditions any answer about the term must apply, written in SQL |
| `unit` | The unit of a measure, such as `currency` |
| `currency` | An ISO 4217 code such as `GBP`, for a currency amount |
| `related` | Names of related terms |
| `broader` | Names of the wider terms this one is a kind of. They form the concept hierarchy of the [ontology](ontology.md) |
| `exceptions` | What the definition deliberately leaves out or keeps |
| `sensitivity` | A word such as `personal`, for a term whose columns hold sensitive data (see [Sensitive data and erasure](sensitivity.md)) |

An unknown field is a build warning that suggests the field you probably meant.

### Where Konstruct finds the files

Konstruct reads every `definitions.yml` or `definitions.yaml` in the repository. To read only
some files, list them:

```toml
[definitions]
paths = ["definitions.yml"]
```

## What a definition does

### Agents start from the agreed wording

- The `define` MCP tool returns a term's approved definition, owner, required filters and columns,
  for a term or a column.
- The `query` MCP tool lists definitions first. An agent asked "what is our lifetime value?"
  starts from the wording the business approved.

### Changes show the terms they touch

- `impact` lists the business terms a change reaches. Changing `stg_payments.amount` names
  *Customer lifetime value* and *Order amount*.
- `describe` and `explain` show the terms defined on a column.
- `graph.html` searches terms by name and synonym and highlights their columns.

### Definitions cannot drift silently

The build warns, and fails under `--strict`, when:

- a bound column, or a column in a required filter, no longer exists (the warning names the likely
  rename);
- an approved term has no owner or no approval date;
- an agreed or approved term is bound to no column;
- two terms share a name or a synonym;
- a related or broader term is not defined;
- broader terms form a cycle.

`REPORT.md` lists every term with its status, owner and columns.

### Pull requests review them

- `konstruct diff` reports the terms added, removed and changed, field by field.
- It flags an approved term whose definition, grain, columns or filters changed while it stayed
  approved with the same date.

### They mark sensitive data

- A term with a `sensitivity` marks the columns it binds as holding that kind of data.
- Column lineage carries the mark to every column computed from them.
- `konstruct gate` fails a change that moves marked data into a model not marked to hold it, and
  `diff` reports a mark added or taken away.

See [Sensitive data and erasure](sensitivity.md).

### They feed the ontology

- A term of kind `entity` names a business object.
- A term of kind `measure`, or a term bound to a computed column, is a measure. `ontology.yml`
  gives each of its columns' formulas and how far they are verified.
- The build warns when a measure's columns compute it in different ways.

See [The ontology](ontology.md).

## Other sources of terms

`definitions.yml` is where a team writes its own definitions. Konstruct also reads terms from
the places a team may already keep them:

| Source | Read from | Section |
|--------|-----------|---------|
| Glossary files | A spreadsheet export, catalogue dump or list in JSON Lines, YAML or CSV | [Glossary files](#glossary-files) |
| Vocabularies | SKOS or OWL files in Turtle, N-Triples or RDF/XML | [Vocabularies](#vocabularies) |
| dbt's semantic layer | MetricFlow metrics and semantic models | [dbt's semantic layer](#dbts-semantic-layer) |
| Apache Ossie models | `*.ossie.yaml` semantic models | [Apache Ossie models](ossie.md) |
| Ontology packs | The tables of a common source system, such as Stripe | [Ontology packs](ontology.md#ontology-packs) |

### When two sources name the same term

A term in `definitions.yml` always wins:

| Source | When `definitions.yml` has a term of the same name or synonym |
|--------|-------------------------------------------------------------|
| Glossary file | The glossary term is left out, with a warning |
| Vocabulary | The vocabulary only fills in what `definitions.yml` leaves out: synonyms, broader terms, a definition |
| dbt metric | The dbt metric's term is left out, with a warning. The `definitions.yml` term keeps its own filters and none of the metric's |
| Ossie metric | The `definitions.yml` definition is kept |
| Ontology pack | The pack term is left out. It is also left out when a `definitions.yml` term is bound to one of its columns |

## Glossary files

A glossary is a file of business terms a team keeps outside `definitions.yml`: a spreadsheet
export, a data catalogue dump or a list of its own. Each entry becomes a term, the same kind of term
`definitions.yml` gives, so [search](search.md), `konstruct define`, `konstruct explain` and the
[ontology](ontology.md) see it. An entry can also say which terms it is built from.

### Name the files

Give a file a conventional name and Konstruct finds it, or list the files:

```toml
[glossary]
paths = ["glossary/terms.csv", "glossary/finance.jsonl"]   # files or directories
```

- Without `paths`, Konstruct reads every file named `glossary` with one of the extensions below,
  and every file whose name ends in `.glossary.` and one of them (`sales.glossary.csv`).
- A directory in `paths` is searched for the same names.
- `konstruct status` lists the files found.

| Extension | Format |
|-----------|--------|
| `.jsonl`, `.ndjson` | JSON Lines: one object a line |
| `.yml`, `.yaml` | A list of entries, or a mapping with the list under `terms`, `glossary` or `entries` |
| `.csv`, `.tsv` | A header of field names. The delimiter is whichever of comma, semicolon, tab or bar the header uses most. List items are separated by semicolons |

### Fields of an entry

| Field | Meaning |
|-------|---------|
| `name` (or `term`) | The term. Required |
| `description` | What the term means |
| `definition` | A longer or stricter wording |
| `formula` | How it is computed, as text. It is added to the definition as `Formula: ...` |
| `synonyms` (or `aliases`) | Other names, a list |
| `acronym` (or `acronyms`) | A short name. It is a synonym |
| `uses` | The names of the terms this one is built from, a list |

An entry needs a name and at least one of `description`, `definition` and `formula`. Other fields
are ignored. Names match without regard to case.

```json
{"name": "Net revenue", "description": "Revenue less refunds.", "formula": "gross - refunds", "synonyms": ["NR"], "uses": ["Gross revenue", "Refunds"]}
```

```yaml
terms:
  - name: Net revenue
    description: Revenue less refunds.
    uses: [Gross revenue, Refunds]
```

### Terms built from other terms

- Each name in `uses` becomes a `relates_to` edge with the role `uses` in `graph.json`, from the term
  to the one it names.
- The term node carries two attributes: `uses` (the names it uses directly) and `glossary` (the file
  it was read from).
- `uses` may also name a term of `definitions.yml`. A name matches as a term's node id does, so
  `Net-revenue` is `Net revenue`.
- These edges are separate from a term's `related` terms and from the concept hierarchy.
- `konstruct define` shows the terms a term uses (`built from`) and the terms those are built from
  in turn (`and so from`).
- The second list is worked out when you ask and is not stored, so `graph.json` grows only with the
  glossary itself. For a term that uses so many others that the answer would be very large, it is
  left out.

### Problems in a glossary

Nothing in a glossary stops a build. Each of these is a warning that names the file and line:

- a line, entry or record that cannot be read;
- an entry without a name or any text;
- a `uses` that names no term, a term that uses itself, or a cycle of `uses` (shown as
  `A -> B -> A`);
- a name already defined earlier in the glossary (the first is kept);
- a name or synonym `definitions.yml` already has (the `definitions.yml` term wins);
- a synonym another term already has (it is not used).

### Limits

| Limit | Value |
|-------|-------|
| File size | 50 MB |
| Entries in one file | 100,000 |
| An entry's text | 20,000 characters |
| A name or a synonym | 200 characters |
| A list | 200 items |
| Problems listed | 500, with a count of the rest |

- Longer text is cut.
- The text kept from all the files together is held to about twice what was read. A YAML alias
  that stands for a large value many times stops the file there, with a problem.
- A name quoted in a problem is cut at 60 characters.

## Vocabularies

A company that keeps its vocabulary in SKOS or OWL can point Konstruct at it:

```toml
[vocabularies]
paths = ["vocabulary/business.ttl"]   # Turtle, N-Triples or RDF/XML; needs konstruct[rdf]
```

Each named `skos:Concept` and `owl:Class` becomes a term:

| Part of the term | Read from |
|------------------|-----------|
| Name | The English `skos:prefLabel` or `rdfs:label` (any English variant, then an untagged label) |
| Synonyms | Its other labels |
| Definition | `skos:definition` or `rdfs:comment` |
| Broader terms | The concepts it names with `skos:broader` or `rdfs:subClassOf`, or that name it with `skos:narrower`, in any of the files listed |

- An OWL class is an entity. An anonymous class, such as an `owl:unionOf`, is not a term.
- Where `definitions.yml` has a term of that name or synonym, the vocabulary only fills in what it
  leaves out. The project's own wording, owner, status and columns win.
- A vocabulary label that is already another term's name is not added.
- The vocabulary's other terms are added as drafts, bound to no column until a `definitions.yml`
  term of the same name binds them.
- A term from a vocabulary is shown with its file and IRI.
- The build warns about a broader concept no file defines, two concepts with the same label, and a
  file with no named concepts.
- Nothing a vocabulary names is fetched, and an RDF/XML file that declares XML entities is not read.

## dbt's semantic layer

A dbt project that declares metrics in its semantic layer (MetricFlow `semantic_models:` and
`metrics:`) has already said what they mean. Konstruct reads them as business terms of that project,
beside those of `definitions.yml`, with no definitions file to write.

Each metric is a term. So is each measure that no metric shares a name with and that no simple
metric gives unfiltered under another name.

### Where they are read from

- A normal build reads them from `target/manifest.json`.
- A build of the project's files at a commit (as `konstruct diff`, `gate` and `timeline` make) reads
  them from the commit's YAML, in the shape the manifest gives them, with its exposures.
- That build leaves out what dbt disables: an entry's `config: {enabled: false}`, or
  `+enabled: false` in the commit's `dbt_project.yml` under `metrics:`, `semantic-models:` or
  `exposures:`, by project and folder. A template such as `{{ var('legacy', false) }}` is rendered
  with the commit's vars.

### What each metric gives

| Part | What Konstruct reads |
|------|----------------------|
| Name | The label is the term's name and the metric's name a synonym, so `konstruct define revenue` finds a metric labelled *Revenue*. Where two labels give one term (*Food Revenue* and *Food Revenue %*), the second is named by its metric's name, with its label a synonym |
| Description and type | As dbt declares them |
| Formula | Composed to the columns of the dbt model its semantic model reads (see [Formulas](#formulas)) |
| Filters | Each `filter` of the metric, and of a simple metric's measure input, rendered to the columns it names (see [Filters](#filters)) |
| Time dimension | The `agg_time_dimension` it is aggregated by, with that dimension's column and granularity, in `dbt_metric.time` (see [Time dimension](#time-dimension)) |
| Columns | The column it holds, and the columns it reads as inputs (see [Columns](#columns)) |
| Project and file | The dbt project that declares it (`dbt_project`, the project's directory) and the YAML file |

### How they differ from your own definitions

- They are declared by the project, not approved: they have no status, owner or approval date.
- `konstruct define` shows them as `declared in dbt semantic layer`, with their formula.
- `graph.json` marks each with `declared_in: dbt semantic layer` and what dbt declares of it
  (`dbt_metric`).
- A metric of an installed dbt package (one `dbt deps` brought in) is marked with its package
  (`dbt_metric.package`).
- Where two dbt projects of one repository declare a metric of one name, each is a term of its
  own, with its project in its id (`term.revenue.east`).
- A term of `definitions.yml`, a vocabulary or an Ossie model with the same name wins, and the build
  warns that the metric's term was left out.
- When that winning term is not a measure (it has no `kind: measure` and holds no column that
  computes it), the metric is not one either. `konstruct metric` and `konstruct compile-metric` say
  so by the metric's name or label. Give the term `kind: measure` and the column that holds it, or
  another name so that dbt's metric is listed again.

### What reads these terms

| Command | What it does with a dbt metric |
|---------|--------------------------------|
| `konstruct conflicts` | Compares the metric with the columns of its own project named like it that aggregate (see [Conflicts with dbt metrics](#conflicts-with-dbt-metrics)) |
| `konstruct gate` | Reports such a conflict when a change adds or alters either side |
| `konstruct check-sql` | Compares a query output named for the metric with its formula and filters (see [Checking SQL against dbt metrics](#checking-sql-against-dbt-metrics)) |
| `konstruct explain` | Lists the terms defined on a column, whether each holds the column or reads it, and where each comes from |
| `konstruct metric` | Lists each dbt metric once |

### Formulas

- A measure is its `agg` over its `expr`: `SUM(orders.amount)`.
- A ratio is its numerator over its denominator.
- A derived metric is its `expr` over its inputs. Each input carries its own filters and those the
  metric applies to it, written into its aggregates:
  `SUM(CASE WHEN orders.status = 'completed' THEN orders.amount END)`.
- A ratio divides as MetricFlow does: by `NULLIF(denominator, 0)`, so a group with a denominator of 0
  has no value.
- It divides as a double. In a dialect that divides integers to an integer (Postgres, Redshift,
  Trino) its numerator is cast: `CAST(... AS DOUBLE PRECISION) / NULLIF((...), 0)`.
- A derived metric's `expr` divides the same way, by `NULLIF` of each denominator.
- `konstruct check-sql` reads a query's `x / NULLIF(y, 0)` as `x / y`.

#### Metrics with no formula

These have no formula:

- a measure whose `expr` names a column its semantic model's model does not have (written for
  another model, or for a column since renamed). No query of it could run. The build warns,
  `konstruct define` shows the missing columns, and it is the `definition` finding a build ends
  with;
- a ratio or derived metric whose inputs come from more than one semantic model, when an input
  counts rows without a column (`agg: sum` of `expr: 1`, or `count` of `*`). A formula over columns
  cannot say whose rows it counts;
- a cumulative or conversion metric;
- a percentile;
- a semi-additive measure (one with a `non_additive_dimension`, such as a balance at the end of each
  period), and the metrics made of one;
- a ratio or derived metric with an input offset in time (last year's revenue);
- a metric made of itself through the metrics it reads (a build warning);
- a metric whose composed formula has more than 4,000 SQL nodes or nests more than 120 levels deep
  (a build warning). A derived metric that reads its input twice, nested, doubles at each level.

### Filters

- `{{ Dimension('order__status') }}`, `{{ TimeDimension(...) }}` and `{{ Entity(...) }}` are
  rendered to the column each names, through the semantic models' entities.
- `metric_time` is the measure's own `agg_time_dimension`, or else its semantic model's.
- A filter on a dimension of another semantic model (`{{ Dimension('customer__tier') }}`) also gives
  the join to it, through the entity both declare (`orders.customer_id = customers.customer_id`).
  Conflicts compare it with the joins of a model.
- A filter renders in a sandbox that has those functions, `Metric` and Jinja's own, and nothing
  else: no macro of the project or of a package, and none of dbt's context (`var`, `env_var`,
  `run_query`, `adapter`). A name it does not define fails it.
- A filter that fails, names anything else (such as another metric), or renders to more than 4,000
  characters is kept as dbt writes it, is not checked, and is a build warning.
- `konstruct compile-metric` refuses a metric with such a filter, since SQL would read the template
  as something else.

### Time dimension

- The time dimension is the measure's `agg_time_dimension`, or else its semantic model's default.
- For a ratio or a derived metric, it is the one its inputs share.
- The [business definitions brief](agents.md#the-business-definitions-brief) groups the metric's SQL
  by it.

### Columns

- A sum, average, minimum, maximum or median of a column is held by that column, for a simple metric
  or a measure: `revenue` holds `orders.amount`.
- Every other column its formula or filters read is an input (`role: input`). So a count holds no
  column.
- No other column of the model is bound, and no column elsewhere named like the metric.
- A semi-additive measure holds no column.
- The column of a semantic model's primary or unique entity is marked `semantic_key`: one row of its
  model per value, never NULL. `konstruct check-sql` reads it as a unique key.

### Conflicts with dbt metrics

A metric that holds a column is compared, as a definition of its own, with every column of another
relation of its own dbt project that is named like it and aggregates. The comparison uses the
metric's formula composed through that column, with the filters on the column's route and the
metric's own filters, written in its YAML file.

How a pair is classed:

| Pair | Kind |
|------|------|
| The metric sums a column that is already an aggregate | It only rolls that column up, so the column's own formula is compared |
| A column adds up the column a metric sums at another grain (a daily or monthly total) | A *grain* pair, listed with `--all`, unless a filter or join it does not share tells them apart |
| A constant factor (`SUM(amount) * 100`), or rows of another source added by a `UNION` | Another number at any grain: a *measure* pair |

These change no value, so they never tell a pair apart and are never named as its difference:

- a filter that only drops the rows where the column an aggregate reads is NULL
  (`grade_points IS NOT NULL` under `AVG(grade_points)`, or `quantity IS NOT NULL` under
  `SUM(price * quantity)`), since the aggregate skips those rows anyway. A `COALESCE` is different:
  it changes the value;
- a `HAVING`, which keeps or drops whole groups.

A metric against a model's column that likely computes it another way (`confident`) leads the
findings a build ends with. The finding is one sentence of what the SQL of each shows: the metric by
its name and file, then the column and why it is paired with the metric (named like it, or held by
a term of its name). It names the first of these that applies:

- an aggregation that differs: `the dbt metric 'Revenue' (models/metrics.yml) takes the SUM;
  monthly.revenue, named like it, takes the MAX`;
- an aggregate of another model's aggregate (an average of each course's average, against the
  metric's average of every enrolment);
- the rows each keeps: `... keeps every row; snap_mrr.total_mrr_usd, named like it, keeps only the
  rows where status = 'active'`;
- what one formula does that the other does not: `the metric also multiplies by orders.quantity`.

The finding says nothing of the numbers. `konstruct verify --conflicts` checks whether they differ
on the data, and the finding says so once it has. Any other metric pair is reported only once
`konstruct verify --conflicts` has shown the two disagree on the data (see
[Conflicts on the data](verify.md#conflicts-on-the-data)).

- The metric's columns are the ones its own project's models give, whatever another project's
  relations are called.
- A model that computes revenue without the metric's filter, or with another, is a conflict whose
  differences name both filters and their files (see [Finding conflicting definitions](conflicts.md)).

### Checking SQL against dbt metrics

`konstruct check-sql` compares a query output named for a metric, by its name or label, with the
metric's formula, and requires its filters. Both findings are warnings, since nothing approved the
metric.

| Finding | Example |
|---------|---------|
| `missing-filter` | `SUM(amount) AS revenue` without the metric's `status = 'completed'` |
| `formula-differs` | A formula that is not the same by the identity test. `AVG(x)` is `SUM(x) / COUNT(x)`, and `COUNT_IF(c)` is `SUM(CASE WHEN c THEN 1 ELSE 0 END)`, so neither differs |

Counts:

- A count of a column counts rows only where the column is known never to be NULL: a semantic
  model's primary or unique entity, a `not_null` test or an enforced primary key, or a column one of
  those copies.
- `COUNT(*)` against a metric's `COUNT(customer_id)` is a `formula-differs` note that they are the
  same unless `customer_id` is NULL.
- A count of distinct values against the metric's count of rows is a note that the two are the same
  where no two rows share a value.
- A count of rows against the metric's count of distinct values (each customer once) is a warning,
  since it counts a value again for each row that repeats it.

Conditions inside a `CASE`:

- A metric whose measure counts or adds up only some rows with a `CASE` (a `count` of
  `case when status = 'completed' then order_id end`) needs that condition as it needs a filter.
  `COUNT(order_id) AS completed_orders` without it is a `missing-filter`. The condition in the
  query's `WHERE` passes.
- A query that counts under a `CASE` of its own chose its rows itself. It is held to each part of
  the metric's condition on a column its own condition reads: `case when status = 'cancelled' ...`
  lacks `status = 'completed'`, and the fix writes that condition in place of its own.
- It is not held to a part on another column (`case when amount > 0 ...`). Such a query may keep the
  same rows, as a flag computed upstream from the metric's columns does.

Which queries are compared:

- Only queries that read a relation of the metric's own dbt project.
- Not the SQL of the model the metric's semantic model reads.
- A query of the rows the metric is made of, or a roll-up of another model's aggregates, needs its
  filters.
- A query that shares no source relation with the metric (a supplier's `lifetime_spend` beside a
  customer's) is another concept with the same name, and is not compared.
- An aggregate of an aggregate, and a filter written into only some of a formula's aggregates, are
  not compared, since the formulas alone do not show the grain or the rows.
- A query that only reads the column a metric holds, for another question, needs none of its
  filters.
